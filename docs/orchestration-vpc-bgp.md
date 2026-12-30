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
- `GET /compute_nodes` — List of all connected hypervisors / compute nodes with their CPU, memory, and disk capacity.
- `GET /allocation_candidates` — Search for compute nodes that satisfy a VM flavor's criteria.
- `POST /scheduler/select_destination` — Algorithm that selects the best compute node based on load and resource availability.

### CLI Usage
```bash
cloudx placement provider-list
cloudx placement usage
```

---

## 2. Auto-Scaling Group Orchestration (`orchestration-api` - Port 8013)

A VM cluster orchestrator that automatically adds (*scale-out*) or removes (*scale-in*) VM instances based on the average telemetry load (for example: target CPU > 70%).

### Main API Endpoints
- `GET /scaling-groups` & `POST /scaling-groups` — Create and list Auto-Scaling Groups.
- `GET /scaling-groups/{id}` & `PATCH /scaling-groups/{id}` — Details & capacity updates (min_instances, max_instances, target_cpu_percent, cooldown_seconds). `target_cpu_percent: null` turns the CPU target off: only alarms ([telemetry-billing-events.md](telemetry-billing-events.md#alarms)) and the two routes below change the group then.
- `DELETE /scaling-groups/{id}` — Deletes the group and its VMs; `?keep_servers=true` leaves the VMs. A group whose VMs cannot all go now is `deleting` until they are gone.
- `POST /scaling-groups/{id}/scale-out` — Manually trigger a scale-out (add 1 VM instance).
- `POST /scaling-groups/{id}/scale-in` — Manually trigger a scale-in (terminate 1 VM instance).
- `GET /scaling-groups/{id}/instances` — The VMs of the ASG: `creating`, `joining` (not in its pool yet), `active`, `error` or `deleting`.
- `GET /scaling-groups/{id}/history` — Audit trail of automatic/manual scaling activity. `lost`: a VM that was deleted outside the group.

The group is kept at `min_instances` by itself, also a group from before 2.0: after the upgrade an empty group with a minimum of 1 makes a server.
Image, flavor, network and pool are looked up when a group is created, by id or name.

### CLI Usage
```bash
cloudx scaling-group list
cloudx scaling-group create my-asg --image <image_id> --flavor <flavor_id> --network <net_id> --min-instances 1 --max-instances 5 --target-cpu 70
cloudx scaling-group scale-out <asg_id>
cloudx scaling-group scale-in <asg_id>
cloudx scaling-group instance-list <asg_id>
cloudx scaling-group history <asg_id>
```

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
| `Cloudx::AutoScalingGroup` | `size`; `name`, `image`, `flavor` and `network` for the servers that come later | replaced |
| nested stack | its template and parameters | |
| `OS::Octavia::LoadBalancer`, `Listener`, `Pool`, `PoolMember`, `HealthMonitor` | what the service can change, not the protocol, port or address | replaced |
| `OS::Designate::Zone`, `RecordSet` | `email`, `ttl`, `description`; `records` | a zone is refused, a record set replaced |
| `OS::Zaqar::Queue` | everything except `name` | refused: its messages would go |
| `OS::Swift::Container` | `visibility` | refused: its objects would go |
| `OS::Manila::Share` | `size`, upwards | refused: its files would go |
| `OS::Zun::Container` | `name`, `cpu`, `memory`, `restart_policy` | replaced |
| `OS::Blazar::Lease` | `name`, `amount`, `end_date`, `on_end` | replaced |
| networks, subnets, router interfaces, floating IPs, `OS::Nova::KeyPair`, `OS::Nova::ServerGroup`, `OS::Cinder::VolumeAttachment`, `OS::Heat::RandomString` | | replaced |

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
| `OS::Nova::KeyPair` | `public_key` | |
| `OS::Nova::ServerGroup` | | `policy` |
| `OS::Cinder::VolumeAttachment` | `volume_id`, `instance_uuid` | |
| `OS::Heat::RandomString` | | `length` (32), `sequence`, `salt`; the attribute is `value` |

- A property that such a resource does not have is refused, and one that you take out goes back to the default of the service. `topology` stays.
- Useful attributes: `vip_address` and `vip_port_id` of a load balancer (the port for a `FloatingIPAssociation`), `export_location` of a share, `endpoint_url` of a container, `name_servers` of a zone.
- A container that still has objects is not deleted, and the deletion of its stack fails with that reason.
- The value of a `RandomString` is stored as plain text in the database, and outputs that use it show it. There is no resource for a secret of the key manager for the same reason: its text would be in the template.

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
