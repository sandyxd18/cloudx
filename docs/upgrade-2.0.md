# Upgrading from 1.0 to 2.0

This page takes a running 1.0 cloud to 2.0.0: what to look at first, the steps, and what is different afterwards. What is new is in [releases/v2.0.0.md](releases/v2.0.0.md).

Servers, their networks and load balancers go on during the upgrade. The APIs and the dashboard are away for about a minute on a single machine; with several controllers the others answer meanwhile. There is no way back but the backup of step 2.

## Before you start

1. **Go to the newest 1.0.x first.** 2.0 no longer has the repairs that some of those releases make to old data at their first start, such as the health checks of network load balancers (1.0.36). `dpkg -l cloudx-common` shows what you have. Let it run for a few minutes before you go on.
2. **Choose a time.** From the first controller to the last compute node, do not create or change load balancers, clusters, database instances or shares. Let builds, backups and migrations end first.
3. **Look at what will behave differently.** The next table has what can surprise a project on the day itself.

| Look at | Because | What to do |
|---|---|---|
| Volumes beside `max_volume_gb` (query below) | Root volumes and volumes in `error` count from 2.0 on. Above the limit nothing is taken away, but a new server or volume gets `413` | Raise the limit: `cloudx auth project quota set <project> max_volume_gb=500` |
| Port forwarding rules (query below) | 1.0 stored them and did nothing. Those of a floating IP without a server **start to work** | Delete the ones that nobody wants, before the upgrade |
| Scaling groups below their minimum | The minimum is kept now: an empty group with a minimum of 1 makes a server | Set the minimum to 0, or delete the group |
| Subnets in the address scope of an external network | They lose SNAT when networking-api starts ([networking-rbac-scopes-segments.md](networking-rbac-scopes-segments.md)) | Add the return routes first, or take the pool out of the scope |
| Reservations | A lease costs something from the upgrade on: its places without a server have the prices of `vcpu` and `ram` | Tell the projects, or give them a price of their own |
| Old events | They are kept for 90 days; the first cleaning runs a minute after the start | Set `event_retention_days` in `/etc/cloudx/event-api/event-api.conf` before you install |
| Heat templates | The order of the resources has no meaning now, and a function that CloudX does not know is refused | Add `depends_on` where a template does not show what needs what |

The queries, on the machine with PostgreSQL (`cloudx` is the name of the database):

```bash
sudo -u postgres psql cloudx <<'SQL'
\echo projects that use more than 80% of their volume limit
SELECT p.name, sum(v.size_gb) AS gb, coalesce(q.max_volume_gb, 100) AS max_volume_gb
  FROM block_store_volumes v JOIN auth_projects p ON p.id = v.project_id
  LEFT JOIN auth_project_quotas q ON q.project_id = p.id
 GROUP BY p.name, q.max_volume_gb HAVING sum(v.size_gb) > 0.8 * coalesce(q.max_volume_gb, 100);
\echo port forwarding rules
SELECT f.floating_ip_address, r.protocol, r.external_port, r.internal_ip_address, r.internal_port
  FROM networking_port_forwardings r JOIN networking_floating_ips f ON f.id = r.floatingip_id;
SQL
```

## The steps

1. **Download** the packages of the release on every node and check them ([deb-install.md](deb-install.md), "Downloading a release").

2. **Back up** the databases and the configuration, and copy both off the machine. They hold passwords and keys.

   ```bash
   sudo -u postgres pg_dumpall | gzip > cloudx-1.0.sql.gz
   sudo tar czf cloudx-etc.tgz /etc/cloudx
   ```

3. **The first controller.** Install the new version of exactly the packages that are there, bring the schema up to date, and start everything again:

   ```bash
   P=$(for f in *.deb; do n=${f%%_*}; dpkg-query -W -f='${db:Status-Status}' "$n" 2>/dev/null | grep -q '^installed' && echo "./$f"; done)
   sudo apt install -o Dpkg::Options::=--force-confold $P
   sudo cloudx-manage db sync
   sudo systemctl restart 'cloudx-*'
   ```

   Services that need the new schema stop and start again until `db sync` has run; that is expected. `db sync` runs once for the whole cloud.

4. **The other controllers**, one after the other and without a pause: the same without `db sync`. A controller that still runs 1.0 does not find objects that a new one stored, and does not know the new schema.

   **Behind HAProxy** (steps 3 and 4), take a controller out before you install on it, and let it back in when all its services answer:

   ```bash
   sudo systemctl stop nginx        # HAProxy sends the requests to the others after 9 seconds
   sleep 10
   sockets=$(ls /run/cloudx/*.sock)  # before the restart: they are gone for a moment during it
   # ... install, "db sync" on the first one, systemctl restart 'cloudx-*' ...
   for s in $sockets; do
     until curl -fsS -m 5 -o /dev/null --unix-socket "$s" http://x/health; do sleep 2; done 2>/dev/null; echo "$s"
   done
   sudo systemctl start nginx
   ```

   The dashboard, the object store and the metadata API do not go through nginx. An HAProxy file that was made with 1.0 looks only at whether their port is open, and does not try a second controller when the first one cannot answer. Make the file again with `cloudx-manage ha render` and copy `conf.d/api.cfg` to the controllers before the upgrade, or add these lines to each `listen` block with `mode http`, then `sudo systemctl reload haproxy`:

   ```
       option httpchk GET /health
       http-check expect status 200
       option redispatch 1
       http-request disable-l7-retry unless METH_GET
       retry-on conn-failure empty-response 502
   ```

   In `haproxy.cfg`, give `listen postgres` what `listen rabbitmq` has: `tcp-ut 30s` at the end of its `bind` line, `option clitcpka` and `option srvtcpka`. HAProxy otherwise keeps the database sessions of a controller that lost power for 30 minutes, and PostgreSQL may have no connection left for the new ones ("too many clients already"). This one needs `sudo systemctl restart haproxy`; the sessions that are open during a reload keep the old settings.

5. **The compute and storage nodes**, one after the other: the same without `db sync`. Until then `cloudx hypervisor list` shows them as `unknown`; they are used as before. The servers on them keep running.

6. **Optional packages** that a part of 2.0 needs. `apt` brings the recommended ones unless you turned that off.

   | Where | Packages | For |
   |---|---|---|
   | Controllers | `xmlsec1` | sign-in with SAML |
   | Controllers | `libpangoft2-1.0-0 libharfbuzz-subset0 fonts-dejavu-core` | invoices as PDF; they are HTML without |
   | Compute nodes | `keepalived` | application load balancers on two nodes |
   | Nodes with containers | `cryptsetup-bin open-iscsi nfs-common busybox-static` | volumes and shares in containers |

7. **Check.**

   ```bash
   systemctl list-units --failed 'cloudx-*'            # nothing
   systemctl list-units 'cloudx-*' --state=activating  # nothing after a minute: a service that starts again and again is not "failed"
   cloudx hypervisor list                              # every compute node is active
   cloudx server list
   ```

   Then create a server, reach it, and delete it.

`cloudx-event-worker` stays behind as an empty package: event-api does its work. `sudo apt remove cloudx-event-worker` takes it away.

### If it goes wrong

2.0 cannot run on the schema of 1.0, nor the other way round, and `db sync` does not go back. To return, stop all `cloudx-*` units on all nodes, restore the dump of step 2 into empty databases, install the packages of the old version (`apt install --allow-downgrades`), and start. What was made after the dump is then unknown to CloudX, and changes since then to servers, volumes and networks are not taken back. This way was not tried: test the upgrade on a machine of its own first if the cloud matters.

## Afterwards

### Things to do

- **Anti-spoofing.** A new cloud drops packets with a sender address that is not the server's; an upgraded one only logs them (`audit`). [anti-spoofing.md](anti-spoofing.md) says how to find the servers that need an exception and turn it on.
- **Backups of volumes** no longer need the program `mc` on the storage nodes. The settings are the same.
- **Shares, load balancers and scaling groups** go on as they were. What is new is turned on for each: see "Load balancers from before 2.0" in [load-balancer.md](load-balancer.md), [file-store.md](file-store.md) and "From 1.0 to 2.0" in [orchestration-vpc-bgp.md](orchestration-vpc-bgp.md).
- **Clusters of Kubernetes** go on. Volumes for pods, and version upgrades, need a K3s image that was built with this release ([k8s-engine.md](k8s-engine.md)).
- **Containers and volumes.** A container takes only volumes that were made after the upgrade, because 1.0 did not record which ones a server had used ([container.md](container.md)).

### New limits

Each project gets these. One that has more keeps it and cannot add until its limit is raised with `cloudx auth project quota set <project> <limit>=<number>`.

| Limit | Default | Limit | Default |
|---|---:|---|---:|
| `max_buckets` | 100 | `max_containers` | 20 |
| `max_object_gb` | 500 | `max_container_vcpus` | 20 |
| `max_queues` | 100 | `max_container_ram_mb` | 20480 |
| `max_message_mb` | 1024 | `max_leases` | 10 |
| `max_load_balancers` | 10 | `max_lease_instances` | 20 |
| `max_shares` | 10 | `max_clusters` | 5 |
| `max_share_gb` | 500 | `max_databases` | 10 |
| `max_share_snapshots` | 20 | `max_scaling_groups` | 10 |

### What users see

- **Metrics and alarms** start again with new samples. Alarms are `insufficient_data` for a few minutes, then work. Old samples become hourly values.
- **A server that is powered off from inside** stays off, also when it is protected. `cloudx server start` starts it.
- **`max_volume_gb`** counts root volumes, see above.
- **Deleting a bucket** with something in it needs `--force`. 1.0 deleted it without asking.
- **A stack update that fails** is taken back by itself; `--no-rollback` keeps what it did.
- **A port that you made yourself** stays when its server is deleted, and counts in `max_ports` until you delete it.
- **Consistency groups** are volume groups now (`cloudx volume-group`), with their members and snapshots.

### What scripts and other programs see

| Change | |
|---|---|
| `403` for project members | `GET /os-services`, `/os-aggregates`, migration candidates, `/ovn/show`, the hosts of ha-api, and what placement says about providers, inventories, allocations and compute nodes. Availability zones have no host names. The actions of ha-api and placement can be opened in `/etc/cloudx/policy.yaml` ([policy.md](policy.md)) |
| `404` instead of `403` | Secrets, containers and orders of another project |
| `409` | Deleting a bucket that is not empty without `force=true`; giving a floating IP with port forwarding rules to a server |
| `413` | A server whose root volume does not fit in `max_volume_gb` |
| `422` | A `limit` above 1000 when listing objects |
| Events | `payload` is an object, no longer a string with JSON in it; `event_types` of a subscription is a list |
| Alarms | `breach_count` is gone |
| Bucket types | The secret key is masked |
| Scaling groups | `scale-out` and `scale-in` answer before the server is there |
| Invoices | The numbers of the lines are strings in every answer; one line per resource and rate instead of one per hour |

## What was tried

On 2026-12-31, twice, on one machine with everything on it, filled with 1.0.48: servers on LVM with snapshots and an encrypted volume, networks with a router and floating IPs, load balancers of both kinds, a container, buckets, queues, secrets, a stack, a scaling group, alarms, invoices, a reservation and events of four users. Of the shares, clusters and database backups there were only the records.

| | Measured |
|---|---|
| Installing the packages | 44 to 50 seconds |
| `db sync` | 4 to 5 seconds, 77 migrations |
| APIs answer again | about a minute after the start |
| Servers | the same QEMU processes, no gap in a ping to a floating IP |
| Application load balancer | no failed request in the second run; 20 seconds in the first, which led to a fix |

All rows and all answers of the APIs were compared before and after: nothing was lost, and what differs is in the tables above. Afterwards servers were made, started and restarted, volumes restored from a snapshot and from a backup of 1.0, the encrypted volume was moved to another server, and every page of the dashboard was opened as a member and as an admin.

The same day a cloud with three controllers and two compute nodes was upgraded node by node, with a Kubernetes cluster, a PostgreSQL instance, a share that an NFS client wrote to, load balancers of both kinds and servers running on it. It came from a development version of 2.0, so the packages, the restarts and the order were tried there, and the step from 1.0 only on the single machine.

| | Measured |
|---|---|
| The whole upgrade | 19 minutes: 2 to 3 for each controller, 1 to 2 for each compute node |
| Servers | the same QEMU processes; 6178 pings to a floating IP, none lost |
| Load balancers | 14144 requests, none failed; longest pause 0.4 seconds |
| Kubernetes API of the cluster | 2455 requests, none failed |
| The share | 3975 writes, no error |
| APIs, through HAProxy | 4 to 12 of about 2350 requests failed for each API, nearly all while the first controller was upgraded with the HAProxy file of before and with nginx running. With the lines above: no more `502`, 15 requests that took 10 to 23 seconds. With nginx stopped too: one. From the release candidate to 2.0.0, with all of this: none of about 600 for each API |
| Dashboard | away for 41 seconds with the first controller; not with the other two. With the lines above about 12 seconds, for the users of the controller that is upgraded; they stay signed in |

**Not tried:** a cloud with several controllers that comes from 1.0, and a VPN tunnel during the upgrade.
