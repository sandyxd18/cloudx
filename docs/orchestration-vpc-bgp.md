# Multi-Node Compute, Auto-Scaling and VPC Peering/BGP

This document describes the architecture, API endpoints, and operation of these features: the **Multi-Node Scheduler (Placement extension)**, **Auto-Scaling Group Orchestration (Heat/Senlin-like)**, and **VPC Peering & BGP Dynamic Routing (Networking extension)**.

---

## 📋 Service Overview

| Service | Port | Database | Description |
|---------|------|----------|-----------|
| `placement-api` | 8006 | `cloudx` | Dynamic node heartbeat, multi-node compute node discovery, scheduling candidate resolution (`select_destination`). |
| `orchestration-api` | 8013 | `cloudx_orchestration` | Engine that manages Auto-Scaling Groups (ASG): automatic metric evaluation, scale-out and scale-in. |
| `orchestration-worker` | N/A | `cloudx_orchestration` | Background worker that evaluates telemetry metric thresholds against ASG policies every 30 seconds. |
| `networking-api` | 8001 | `cloudx` | Inter-router VPC peering through OVN logical patch ports & BGP dynamic routing neighbour management. |

---

## 1. Multi-Node Scheduler (`placement-api` - Port 8006)

Lets a CloudX cluster manage many compute nodes (hypervisors), monitor node health through heartbeats, and choose the optimal compute destination when creating a VM or during live migration.

### Main API Endpoints
- `POST /resource_providers/{rp_uuid}/heartbeat` — Compute node heartbeat pings.
- `GET /compute_nodes` — List of all compute nodes with their status, CPU and memory (see [placement.md](placement.md#which-nodes-are-there)).
- `GET /allocation_candidates` — Search for compute nodes that satisfy a VM flavor's criteria.
- `POST /scheduler/select_destination` — Algorithm that selects the best compute node based on load and resource availability.

### CLI Usage
```bash
cloudx placement provider-list
cloudx placement usage
```

---

## 2. Auto-Scaling Group Orchestration (`orchestration-api` - Port 8013)

A scaling group keeps a number of equal VMs, `desired_instances`, between its minimum and its maximum. Users, alarms and the CPU target change only that number; `orchestration-api` then makes or deletes VMs until it is right.

### How it works

- **The number.** `scale` sets it, `scale-out` and `scale-in` make it one more or one less, and so do an alarm ([telemetry-billing-events.md](telemetry-billing-events.md#alarms)) and the CPU target. The cooldowns hold for alarms and the CPU target, the limits for everybody. The answer comes at once, the VMs follow one after the other. `server_count` says how many there are, without those that are leaving.
- **The CPU target.** The CPU of a VM is its average over the last five minutes, and counts from the time that the VM is ready (`grace_seconds` after it was made, or `ONLINE` in the pool with the `load-balancer` health check). The group gets as many VMs as that load needs to come down to `target_cpu_percent`, several at once when it is high. It gets smaller by one VM at a time, when the others would stay below 90 % of the target and the CPU of every VM is known.
- **Schedules** give the group other limits, or another number of VMs, at certain times. `cron` has five fields (minute, hour, day of the month, month, day of the week), with lists, ranges, steps and names such as `mon-fri`; `timezone` is `UTC` or a name such as `Asia/Jakarta`. The limits stay until something changes them, so a pair of schedules raises and lowers them. A time that was missed because no controller worked is made up for once. A schedule that does not fit the limits of the group any more changes nothing and says so in `problem`. A group has at most 20.
- **Webhooks** are addresses for programs without an account, a monitoring system or a deployment for example. A `POST` to one adds or removes a number or a percentage of VMs, and nothing else. The limits and the cooldown hold: 409 says why the group does not change now. The address is shown once and only a hash of it is kept; delete the webhook when it became known. It takes 10 calls a minute (429 after that), and a group has at most 20. The address begins with the public address of `orchestration` in the service catalog, which the caller must be able to reach; it can appear in the access log of a proxy before `orchestration-api`.
- **Percentages** are of the VMs that the group has: at least one VM, rounded up when it grows and down when it shrinks.
- **What does not work** is in the field `problem` of the group: a full quota, no node with room, a locked or protected VM. A VM that could not be made is tried again after 30 s, 1 min and so on up to 15 min, and at once after a change of the group. The first failure is also the event `scaling_group.error`.
- **The upkeep.** `orchestration-worker` looks at every group every 30 seconds: it finishes what a restart interrupted, and notices VMs that are gone (`lost` in the history) or broken (`error`). The workers may run on every controller; one of them at a time works on a group. When a controller dies while it changes a group, another one goes on within two minutes.
- **Broken VMs are replaced** in a group with `replace_broken`, which new groups have. The disk of a broken VM goes with it, so data that matters belongs on a volume, a share or in a database outside the group.

  | A VM is broken when | It is replaced after |
  |---|---|
  | it is gone, deleted by somebody else for example | at once |
  | it is in `ERROR` | 1 minute |
  | its node does not answer, or is forced down | 10 minutes; instance HA moves protected VMs to another node in that time |
  | it fails the health check of the pool, with `health_check` `load-balancer` | 2 minutes, and not before `grace_seconds` (300) after it was made |

  One VM at a time is replaced, or a tenth of the group. When more than half of the VMs look broken (and more than one), none is replaced and `problem` says so, because the reason is probably elsewhere. A new VM that never worked is made again after longer and longer pauses. A VM that a user stopped, paused or suspended is not broken. Whether a node answers comes from `ha-api`, which hears `cloudx-compute-worker` and the HA watchdog of each node. Stop both for more than 10 minutes and the node looks dead; without `ha-api` only a node that was forced down does.

  Without `replace_broken`, a broken VM stays and says what is wrong; one that somebody deleted makes the wanted number one smaller, not below the minimum.
- **The refresh** replaces the VMs that were not made from the newest template, a tenth of the group at a time or `at_once`. A new VM has to be ready before an old one goes: `ONLINE` in the pool with the `load-balancer` health check, else `grace_seconds` old. For that the group has more VMs than wanted for a while, up to its maximum; at the maximum an old VM goes first. When a new VM is refused or does not work, the refresh stops (`failed`) and the old VMs that are left stay. When its node died, it is made again and the refresh goes on. Locked and protected VMs are passed over.
- **Single VMs.** The group never deletes a *protected* VM. *Detach* takes a VM out of the group and its pool and leaves it running; the group is one smaller, or makes another one. *Attach* brings in a VM of the project that is there already; it is protected unless you say otherwise.
- **The template.** Image, flavor, networks, security groups, key pair, user data and root volume are the template of the group. Changing one of them makes a new version for new VMs; the VMs that are there stay as they are. Each VM says which version it was made from. Versions in use and the newest 20 are kept.
- **The key pair** belongs to a user, so the group keeps a copy of its public key: the group goes on when the key pair or the user is deleted.
- **Where the VMs go.** With `zones` a new VM goes to the zone with the fewest VMs of the group, and to the next one when that is full. Inside a zone it goes to another node than the others while one has room. When one has to go, broken ones go first, then the newest one of the fullest zone and node. A locked VM is left alone.
- **Load balancer.** With `load_balancer_pool_id` every VM goes into the pool, on `load_balancer_port` or the usual port of the pool. Before a VM is deleted it gets no new connections for `drain_seconds` (30).
- **Deleting a group** deletes its VMs too; `keep_servers=true` leaves them. A group whose VMs cannot all go now is `deleting` until they are gone.

### Main API Endpoints

`{id}` is the id or the name of the group.

| Route | |
|---|---|
| `GET /scaling-groups`, `POST /scaling-groups` | `POST` needs `name`, `image_id`, `flavor_id` and `network_id` (each an id or a name). Also: `min_instances` (1), `max_instances` (10), `desired_instances` (the minimum), `target_cpu_percent` (70; `null` for none), `cooldown_seconds` (300), `scale_in_cooldown_seconds` (600), `zones`, `load_balancer_pool_id`, `load_balancer_port`, `drain_seconds` (30), `replace_broken` (`true`), `health_check` (`server` or `load-balancer`), `grace_seconds` (300), `extra_network_ids`, `security_groups`, `key_name`, `user_data`, `volume_size`, `volume_type`, `description` |
| `GET`, `PATCH`, `DELETE /scaling-groups/{id}` | `PATCH` changes what is given, except the pool. A new minimum or maximum moves the wanted number along |
| `POST /scaling-groups/{id}/scale` | `{"desired_instances": 5}` |
| `POST /scaling-groups/{id}/scale-out`, `/scale-in` | One VM more or less |
| `POST /scaling-groups/{id}/refresh` | `{"at_once": 2}` or `{}`. `refresh` in the group says how it goes, `outdated_count` how many VMs are left. `DELETE` stops it |
| `GET /scaling-groups/{id}/instances` | `creating`, `joining` (not in the pool yet), `active`, `error` (`problem` says why), `draining`, `deleting` or `detaching`, with zone and template version |
| `PUT /scaling-groups/{id}/instances/{server}` | `{"protected": true}` |
| `POST /scaling-groups/{id}/attach` | `{"server": "db1", "protected": true}` |
| `POST /scaling-groups/{id}/detach` | `{"server": "web-asg-3f9c1a07", "replace": false}` |
| `GET`, `POST /scaling-groups/{id}/schedules`, `GET`, `DELETE .../schedules/{schedule}` | `{"cron": "0 8 * * 1-5", "timezone": "Asia/Jakarta", "min_instances": 4}`; also `max_instances` and `desired_instances` |
| `GET`, `POST /scaling-groups/{id}/webhooks`, `DELETE .../webhooks/{webhook}` | `{"change": "add", "amount": 50, "unit": "percent", "name": "ci"}`; `remove`, and `servers` (the default). Only the answer to the `POST` has the `url` |
| `POST /scaling-webhooks/{secret}` | The address of a webhook: 202, or 409, 429 and 404. No login, and no body |
| `GET /scaling-groups/{id}/templates` | The versions of the template, the newest first |
| `GET /scaling-groups/{id}/history` | What was added, removed, replaced, renewed and lost, the newest first (`limit`, 200) |

`max_scaling_groups` (10) is a quota of the project, and of the domain. The VMs of a group count as servers. The actions are `scaling-group:*`, see [policy.md](policy.md).

### CLI Usage
```bash
cloudx scaling-group create web --image ubuntu --flavor small --network app --min-instances 2 --max-instances 8 --target-cpu 70 \
    --key laptop --security-group web --user-data init.yaml --zone rack1 --zone rack2 --pool <pool_id> --port 8080
cloudx scaling-group list
cloudx scaling-group scale web 5
cloudx scaling-group scale-out web
cloudx scaling-group update web --image ubuntu-new          # new VMs get it
cloudx scaling-group refresh web --at-once 2                 # the old ones too; --cancel stops it
cloudx scaling-group update web --health load-balancer --grace 120
cloudx scaling-group protect web web-asg-3f9c1a07            # --off ends it
cloudx scaling-group detach web web-asg-3f9c1a07 --replace
cloudx scaling-group attach web old-server
cloudx scaling-group schedule add web --cron "0 8 * * 1-5" --timezone Asia/Jakarta --min 4
cloudx scaling-group schedule add web --cron "0 18 * * 1-5" --timezone Asia/Jakarta --min 1
cloudx scaling-group webhook create web --change +50% --name ci      # shows the address, once
cloudx scaling-group update web --clear user-data --max-instances 10
cloudx scaling-group show web                                # `problem` says what does not work
cloudx scaling-group instance-list web
cloudx scaling-group template-list web
cloudx scaling-group history web
cloudx scaling-group delete web --keep-servers
```

### From 1.0 to 2.0

- The group is kept at its minimum by itself: after the upgrade an empty group with a minimum of 1 makes a VM.
- An old group gets version 1 of a template from its image, flavor and network, and the number of VMs that it has as its wanted number.
- An old group does not replace broken VMs; `cloudx scaling-group update web --replace-broken` turns that on.
- The CPU target looks at the average of five minutes instead of the newest value, can add several VMs at once, and removes one when the others can carry the load, instead of below half of the target. A new VM counts when it is ready, so a group of one VM does not react in its first `grace_seconds`.
- `scale-out` and `scale-in` answer with the group before the VM is there; they used to wait for it.

---

## Stacks (`cloudx stack`)

A stack is a template in the style of Heat (HOT): resources, the references between them, parameters and outputs. `cloudx stack create NAME -t FILE -p KEY=VALUE`; nested stacks (`OS::Heat::Stack`) go three levels deep. A template has at most 512 KiB.

**An update** compares the new template with what the stack made:

| Resource | Changes in place | Everything else |
|---|---|---|
| `OS::Nova::Server` | `user_data`, `flavor` | replaced, except a new `name`, which is refused |
| `OS::Cinder::Volume` | `size`, upwards | refused: a new volume would not have the data |
| `OS::Neutron::Router` | `routes` | replaced |
| `OS::Neutron::SecurityGroup` | `rules` | replaced |
| `OS::Neutron::FloatingIPAssociation` | all | |
| `OS::Neutron::Port` | `name`, `dns_name`, `security_groups`, `allowed_address_pairs`, `qos_policy` | replaced |
| `OS::Barbican::Secret` | | replaced |
| `OS::Barbican::Order` | | refused: the key would go |
| `Cloudx::AutoScalingGroup` | `size`; `name`, `image`, `flavor` and `network` for the servers that come later | replaced |
| `Cloudx::ScalingGroup` | everything except `pool` and `port` | refused: its servers would go |
| nested stack | its template and parameters | |
| `OS::Octavia::LoadBalancer`, `Listener`, `Pool`, `PoolMember`, `HealthMonitor` | what the service can change, not the protocol, port or address | replaced |
| `OS::Designate::Zone`, `RecordSet` | `email`, `ttl`, `description`; `records` | a zone is refused, a record set replaced |
| `OS::Zaqar::Queue` | everything except `name` | refused: its messages would go |
| `OS::Swift::Container` | `visibility` | refused: its objects would go |
| `OS::Manila::Share` | `size`, upwards | refused: its files would go |
| `OS::Zun::Container` | `name`, `cpu`, `memory`, `restart_policy` | replaced |
| `OS::Blazar::Lease` | `name`, `amount`, `end_date`, `on_end` | replaced |
| networks, subnets, router interfaces, floating IPs, `OS::Nova::KeyPair`, `OS::Nova::ServerGroup`, `OS::Cinder::VolumeAttachment`, `OS::Heat::RandomString`, `OS::Heat::WaitConditionHandle`, `OS::Heat::WaitCondition` | | replaced |

- What uses a replaced resource changes with it. When that would replace a server, the update is refused, because the data on its disk would go.
- A refused update answers 400 and changes nothing. To replace a volume, or to rename a server, give the resource another name in the template: the old one is then deleted because you removed it.
- `cloudx stack update NAME -t FILE --dry-run` shows what would happen to every resource and why; so does Preview in the dashboard.
- An update that fails is taken back (`UPDATE_ROLLBACK_COMPLETE`): the stack has its old template and resources again. A volume that has grown stays big, so its `size` in the template needs the new value before the next update. `UPDATE_ROLLBACK_FAILED` means that something could not be taken back.
- With `--no-rollback` it stops where it fails (`UPDATE_FAILED`). What it made stays with the stack: the next update goes on from it, or removes it when you go back to the old template, and deleting the stack deletes it.
- Servers and volumes that you removed from the template are deleted at the very end, when nothing can fail any more. Exception: something new has the same name.

**`cloudx stack check NAME`** compares every resource with what the stack gave it: `IN_SYNC`, `MODIFIED` with the differences, `DELETED`, or `UNKNOWN` when a service does not answer. The next update, also with the same template, makes a deleted resource again. A modified one stays as it is.

**Resources of other services**, with the properties that they need:

| Resource | Needs | Also |
|---|---|---|
| `OS::Octavia::LoadBalancer` | `vip_network` | `vip_subnet`, `lb_type` (`ALB` when left out, or `NLB`), `topology`, `floating_network` |
| `OS::Octavia::Listener` | `loadbalancer`, `protocol`, `protocol_port` | timeouts, `connection_limit`, `allowed_cidrs`, `certificate_id` and the other TLS settings |
| `OS::Octavia::Pool` | `listener`, `protocol_port` | `lb_algorithm`, `session_persistence` |
| `OS::Octavia::PoolMember` | `pool`, `address` | `protocol_port`, `weight`, `backup`, `monitor_address`, `monitor_port` |
| `OS::Octavia::HealthMonitor` | `pool`, `type` | `delay`, `timeout`, `max_retries`, `url_path`, `http_method`, `expected_codes` |
| `OS::Designate::Zone` | `name` | `email`, `ttl`, `description`, `scope` |
| `OS::Designate::RecordSet` | `zone`, `name`, `type`, `records` | `ttl`, `description` |
| `OS::Zaqar::Queue` | | the settings of a queue |
| `OS::Swift::Container` | | `visibility`, `bucket_type` |
| `OS::Manila::Share` | `share_network`, `size` | `snapshot` |
| `OS::Zun::Container` | `name`, `image`, `network` | `subnet`, `command` (a list), `environment`, `cpu`, `memory` (MB), `security_groups`, `restart_policy`, `registry` (a registry login), `mounts` (a list of `volume` or `share`, `path` and `read_only`); the attributes are `ip` and `host` |
| `OS::Blazar::Lease` | `flavor`, `end_date` | `name`, `amount`, `start_date` (now when left out), `on_end`; the attributes are `status` and `held`. A server takes a place with `lease_id: {get_resource: ...}` |
| `Cloudx::ScalingGroup` | `image`, `flavor`, `network` | `min_size` (1), `max_size` (10), `size`, `target_cpu` (none when left out), `cooldown`, `scale_in_cooldown`, `pool`, `port`, `drain_seconds`, `zones`, `extra_networks`, `security_groups`, `key_name`, `user_data`, `volume_size`, `volume_type`, `replace_broken`, `health_check`, `grace_seconds`, `description` |
| `Cloudx::ScalingGroupSchedule` | `group`, `cron` | `timezone`, `min_size`, `max_size`, `size` |
| `OS::Nova::KeyPair` | `public_key` | |
| `OS::Nova::ServerGroup` | | `policy` |
| `OS::Cinder::VolumeAttachment` | `volume_id`, `instance_uuid` | |
| `OS::Heat::RandomString` | | `length` (32), `sequence`, `salt`; the attribute is `value` |
| `OS::Neutron::Port` | `network` | `name`, `fixed_ips` (a list of `subnet` and `ip_address`), `security_groups`, `dns_name`, `allowed_address_pairs`, `port_security_enabled`, `qos_policy`; the attributes are `ip_address`, `ipv6_address`, `mac_address` and `subnet_id`. A server takes it with `networks: [{port: {get_resource: ...}}]` |
| `OS::Barbican::Secret` | `payload` | `name`, `secret_type` (`opaque`), `payload_content_type`, `payload_content_encoding`, `algorithm`, `bit_length`, `mode`, `expiration`, `metadata` |
| `OS::Barbican::Order` | | `type` (`key` when left out, or `asymmetric`), `name`, `algorithm`, `bit_length`, `mode`; the attributes are `secret_ref`, or `private_key_ref`, `public_key_ref` and `container_ref` |
| `OS::Heat::WaitConditionHandle` | | the attributes are `url` and `curl_cli` |
| `OS::Heat::WaitCondition` | `handle` | `timeout` (seconds: 3600 when left out, 43200 at most), `count` (1); the attribute is `data` |

- A property that such a resource does not have is refused, and one that you take out goes back to the default of the service. `topology` stays.
- Useful attributes: `vip_address` and `vip_port_id` of a load balancer (the port for a `FloatingIPAssociation`), `export_location` of a share, `endpoint_url` of a container, `name_servers` of a zone.
- `Cloudx::ScalingGroup` is a scaling group as above: it follows its load, and `cloudx scaling-group` works with it. The stack waits until its servers are there, and fails with the `problem` of the group when they do not come. `size` is the number to begin with; an update sets it again only when the template has another one, so the load of the group is no difference in `stack check`. Another image or flavor holds for new servers; `cloudx scaling-group refresh` renews the others. `Cloudx::AutoScalingGroup` is a fixed number of servers that the stack makes itself.
- A container that still has objects is not deleted, and the deletion of its stack fails with that reason.
- The value of a `RandomString` is stored as plain text in the database, and outputs that use it show it.
- The `payload` of an `OS::Barbican::Secret` comes from a parameter with `hidden: true` or from another resource, for example a `RandomString`. A text in the template itself is refused. The stack does not store the payload with the resource and shows `******`; the hidden parameter it came from is stored as plain text, like every parameter. When that matters, use `OS::Barbican::Order`: the key manager then makes the key itself, and only its reference is in the stack.

**Resources are made at the same time**, up to five of one stack, each as soon as what it needs is there. A deletion does the same the other way round. The resources of a nested stack come one after another, and so do volume attachments, router interfaces, record sets and the parts of load balancers.

- A resource waits for what it refers to with `get_resource`, `get_attr` or `depends_on`. It also waits for a resource whose `name` it uses, and whatever uses a network waits for the subnets of that network and for their router interfaces.
- When a resource depends on another in a way that the template does not show, say so with `depends_on`. Before 2.0 such a template worked when the resources were in the right order; now the order in the file has no meaning.
- When one fails, nothing new begins. What has begun is waited for, and then all of it is rolled back.

**Waiting for a server.** A server is complete for the stack when it runs, which is before its setup is done. With a wait condition the server says so itself:

```yaml
resources:
  ready: {type: OS::Heat::WaitConditionHandle}
  web:
    type: OS::Nova::Server
    properties:
      image: ubuntu
      flavor: small
      network: app-net
      user_data:
        str_replace:
          params: {$notify: {get_attr: [ready, curl_cli]}}
          template: |
            #!/bin/sh
            apt-get install -y nginx && $notify --data '{"status": "SUCCESS"}' \
              || $notify --data '{"status": "FAILURE", "reason": "nginx was not installed"}'
  wait:
    type: OS::Heat::WaitCondition
    depends_on: web
    properties: {handle: {get_resource: ready}, timeout: 900}
```

- A signal is `POST` to the address of the handle, with `{"status": "SUCCESS" or "FAILURE", "reason": text, "data": anything, "id": text}`. All of it can be left out; no body means `SUCCESS`. A `FAILURE` fails the stack at once.
- With `count: 3` the condition waits for three signals. One with an `id` that came before replaces that one. A handle takes 100 signals, each with at most 4096 characters of `data`. The attribute `data` of the condition is a JSON text with the data by `id`.
- The address needs no login. Whoever has it can signal this one handle and nothing else, but it is in the user data of the server, in the attributes of the stack and in the access logs of a proxy, so do not take `data` for something secret or proven.
- The server has to reach orchestration-api at its public address: with a route to that network, and with a certificate that it trusts when the address is `https`.
- An update that changes the server does not wait again. Give the handle and the condition other names in the template when it has to.

**Template functions:** `get_param` (also `[name, key, ...]`), `get_resource`, `get_attr`, `str_replace`, `list_join`, `if`. `conditions` with `equals`, `not`, `and`, `or`; `condition` on a resource or output leaves it out. Other functions of HOT are refused. Every template has `OS::stack_name`, `OS::stack_id` and `OS::project_id`.

**Parameters** have a type (`string`, `number`, `boolean`, `json`, `comma_delimited_list`) and `constraints` (`length`, `range`, `allowed_values`, `allowed_pattern`). One with `hidden: true` is shown as `******`; sent back like that in an update, it keeps its value. It is stored as plain text in the database, and the resources that get it may show it.

**A creation that fails** is rolled back (`ROLLBACK_COMPLETE`), the resource that failed included. `ROLLBACK_FAILED` means that something could not be deleted; `cloudx stack resources` shows what, and deleting the stack tries again. With `--no-rollback` everything stays (`CREATE_FAILED`) until you delete the stack.

**A run** (create, update, delete, suspend, resume) works in the name of the user who started it, inside one orchestration-api.

- When that process is restarted, it hands its runs over; when it dies, another instance notices after 2.5 minutes. The other instance goes on: what is complete stays, what was half made is deleted and made again. After three attempts the stack is `*_FAILED`.
- For that, orchestration-api has a trust of the user for as long as the run lasts, 24 hours at most (`cloudx`-internal, see [identity.md](identity.md#trusts-to-a-service)). When the user is disabled or loses the role, the run ends as `*_FAILED`.
- `cloudx stack cancel NAME` ends a creation, which is then rolled back, or an update, which is taken back unless it was started with `--no-rollback`.

---

## 3. VPC Peering & BGP Dynamic Routing (`networking-api` - Port 8001)

Extends the OVN/OVS networking capabilities to connect two separate VPCs/routers without NAT, and to coordinate dynamic route advertisement through the BGP protocol.

**Behavior & Limitations**:
- Same-project only (enforced via project scoping / ownership checks).
- Static routing via OVN logical router patch ports and static routes (`lr-route-add`).
- BGP peers run a real BIRD session; see [bgp-dynamic-routing.md](bgp-dynamic-routing.md). VPC peering itself uses static routes only.
- Transit CIDRs: automatically allocated /30 subnets from `100.100.0.0/16` (legacy rows default to `100.100.0.0/30`).
- Overlapping router subnets are refused with HTTP 409.

### VPC Peering Endpoints
- `POST /routers/{requester_id}/peering` — Create a VPC peering between two tenant routers (`accepter_router_id`).
- `GET /vpc-peerings` & `GET /vpc-peerings/{id}` — List and show VPC peering connections.
- `DELETE /vpc-peerings/{id}` — Delete a VPC peering and tear down the OVN patch ports.

### BGP Dynamic Routing Endpoints
- `POST /bgp-peers` & `GET /bgp-peers` — Configure a BGP peer (Local AS, Remote AS, Peer IP, Advertised Prefixes).
- `GET /bgp-peers/{id}` & `DELETE /bgp-peers/{id}` — Show and delete a BGP peer.
- `POST /bgp-peers/{id}/sync-config` — Return the rendered BIRD configuration (password masked).

### CLI Usage
```bash
# VPC Peering
cloudx vpc-peering list
cloudx vpc-peering create my-peering --requester <router1_id> --accepter <router2_id>
cloudx vpc-peering show <peering_id>
cloudx vpc-peering delete <peering_id>

# BGP Peers
cloudx bgp-peer list
cloudx bgp-peer create my-bgp --router <router_id> --peer-ip 192.168.255.1 --local-as 64513 --remote-as 64512 --advertised-prefix 10.0.0.0/16
cloudx bgp-peer sync-config <bgp_peer_id>
```
