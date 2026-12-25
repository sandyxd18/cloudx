# Instance HA (Masakari-like)

Automatically recovers protected VMs when a compute node dies. It covers the basic Masakari features (host monitor, notifications and host recovery), not 1:1.

## Architecture

- `ha-api` (controller, port 8020, one process with one monitor thread). Tables `ha_hosts`, `ha_segments`, `ha_protected`, `ha_notifications`, `ha_recoveries`. No new worker.
- `cloudx-compute-worker` sends a heartbeat every 10 seconds to `POST /internal/heartbeat/{host}`, together with that node's `initiator_iqn`. A failed send is only logged.
- block-store has a new internal endpoint `POST /internal/fence`: it asks the block-store-worker that owns each LVM volume to run `unexport_volume` (revoking the iSCSI ACL), and any block-store-worker to run `fence_volume` for each Ceph volume (blocklisting the clients that have the image open, see "Servers on Ceph"). The result comes back per volume (`ok`, `no-watcher` or an error).
- compute: `PUT /os-services/{host}` and `POST /servers/{id}/evacuate` now accept the internal token as well as admin.

## Flow

1. The monitor checks every 10 seconds. A host that is `up` with a heartbeat older than 60 seconds becomes `suspect`.
   Where `cloudx-ha-watchdog` runs, a host is silent only when that is silent too: with a compute-worker that hangs or was stopped the VMs run on, and moving them would only interrupt them. Such a host is closed to new servers instead (see "A service of a node that does not work").
2. If it is still silent after 30 more seconds, the host is considered dead. A heartbeat that comes back before then cancels everything (no fencing, no evacuate).
   When no host at all is heard, it is ha-api that nobody reaches (its network, the load balancer, the database), and nothing is fenced: the servers still run. Hosts stay `suspect`, and once the first one is heard again the others have 20 to 30 seconds to report. It follows that a cloud with one compute node never fences it.
3. That is a *notification* (`GET /notifications`, admins): who says that which host is down, and what came of it. An admin or a tool of theirs (Pacemaker, a script of the BMC) can make one as well, and the recovery starts within 10 seconds instead of after 90: `cloudx ha notify HOST --source NAME`. A host that ha-api still hears afterwards keeps its servers, so power the node off, or stop its `cloudx-compute-worker` and `cloudx-ha-watchdog`, first. A second report of a host that is known to be down is `ignored`.
4. The host is marked `forced_down`, and the protected VMs on it are listed once in `GET /recoveries`. A VM whose root or data volume is on the dead host, or whose location is unknown, is `skipped` and not evacuated. The node's `initiator_iqn` is needed only for a VM that has an LVM volume.
5. Up to five VMs are moved at a time, while the other hosts are still watched. Required order for each of them: revoke the iSCSI ACL of its LVM volumes and blocklist the clients of its Ceph volumes, and only then `evacuate`. A VM whose disks cannot be cut off is not evacuated, and does not hold up the others.
6. What did not work is tried again after 10 seconds, then after 20, 40 and so on up to 5 minutes, for half an hour (`pending`, with the reason). After that the recovery is `failed`; `cloudx ha recovery retry ID` starts another half hour, for example after a node was added.
7. Each VM is verified within 300 seconds: `ACTIVE`, or `SHUTOFF` for a VM that was stopped (evacuate keeps the status it had; a VM in `ERROR` comes back `ACTIVE`). The result is `done`, `failed` or `skipped`.
8. When nothing is left to do the host becomes `fenced`, if disks were cut off from it, and a heartbeat that returns changes nothing. It becomes `down` if nothing was, for example because it had no protected VM: such a host is in service again by itself, with `forced_down` taken back, as soon as it is heard.
   A host that is heard again in the middle of its recovery keeps the VMs whose disks were not touched yet; the others go on moving.

Everything is in the database: when ha-api stops in the middle of a recovery, the instance that leads next goes on with it (the same one after a restart, or the second one). When compute-api or block-store does not answer, the recovery waits, and the notification says for what.

Events: `server.recover` and `server.recover_error` for the owner of the VM, `host.down` and `host.recovered` for admins ([telemetry-billing-events.md](telemetry-billing-events.md)). A VM that is deleted leaves the list of protected ones within 10 minutes.

## Segments and reserved nodes

A segment is a set of nodes that stand in for each other: those of a rack, or those that reach the same storage. A node is in one segment at most. The servers of a node that is in none may go to any node, as before.

```bash
cloudx ha segment create rack1 --method auto_priority
cloudx ha host set comp01 --segment rack1
cloudx ha host set comp09 --segment rack1 --reserved
cloudx ha segment list
```

| `--method` | Where the servers of a lost node go |
|---|---|
| `auto` (default) | The other nodes of the segment that are up |
| `reserved_host` | Its reserved nodes |
| `auto_priority` | The other nodes; a reserved one is added for a server that none of them could take |
| `rh_priority` | A reserved node; the others are added for a server that it could not take |

- A *reserved* node is empty and gets no new servers (compute-api has it as `disabled`). When a recovery takes it, it becomes an ordinary node, and the event `host.reserved_used` says how many are left. One is taken at a time, the next one when a server found no room. It is not reserved again by itself.
- *Damage limit*: when more than half of the nodes of a segment are silent at once, nothing is moved, because that is more likely their network. The nodes are shown as `held`, and admins get `host.recovery_held`. This is for segments with three nodes or more; nodes that were lost before, or are in maintenance, do not count. `--max-down PERCENT` changes the limit, and `cloudx ha notify HOST` moves the servers of one node all the same.
- *Protection of all*: `--protect-all` protects every server on the nodes of the segment, next to those of `cloudx ha protect`. A server that cannot be moved (a volume on its own node) is `skipped`, as always. `cloudx ha protected` lists only the servers that were named one by one.

*Maintenance* is for a single node: `cloudx ha host set HOST --maintenance`. It can be silent for as long as it likes, and takes no servers from recoveries. `cloudx host drain` sets it when the node is empty, and `cloudx host enable` ends it. A node that still has servers can be put into maintenance by hand; they are not moved if it dies.

## Recovering a node (manual)

1. Make sure the node is healthy; old VMs on that node may still be running and must be cleaned up (`virsh destroy` and `undefine`, iSCSI logout). A Ceph client that was blocklisted stays blocked for a year; a new qemu process connects with a new address and is not affected.
2. `cloudx ha reset HOST`. It lifts the block at the NFS server, takes `forced_down` back and marks the host `up`; when one of these fails the host stays `fenced`, and the command can be run again. Up to 1.0.x `PUT /os-services/{host}` with `{"forced_down": false}` was a step of its own, before the reset. It is refused while the recovery is under way.

## Watchdog (self-fencing)

With no BMC in the lab, an isolated node shuts down its own protected VMs. The `cloudx-ha-watchdog` unit (root, on every compute node, separate from compute-worker) works from the install on, without a setting. An upgrade leaves it off where it was disabled; `systemctl enable --now cloudx-ha-watchdog` turns it on. It keeps the list of protected VMs from ha-api. When ha-api is unreachable for 45 seconds, it asks its peers (`GET /reach`):

- a peer can still reach ha-api, or no peer answers: this node is isolated, and the protected VMs are `virsh destroy`ed;
- no peer can reach ha-api either: ha-api or the controller is down, no action;
- no peers known, or an empty list of VMs: no action. A peer that ha-api names counts only when it answered in the last minute that ha-api was heard. So where port 8021 is closed between the nodes the watchdog never destroys anything, also when all controllers are down;
- a protected VM that has a live-migration job running (`virsh domjobinfo` shows a migration) is left alone, because ha-api does not evacuate a `MIGRATING` server and destroying it would kill the guest in the middle of the move. The watchdog looks again every 5 seconds and destroys the VM on the first pass after the job has ended. A job that lasts longer than `ha_watchdog_migration_grace` (1800 seconds, the default `live_migration_timeout`) no longer protects the VM. Other jobs (a snapshot, for example) do not count.

Before `destroy`, the watchdog writes `/var/lib/cloudx/ha-watchdog/fenced`; while that file exists, compute-worker does not restart VMs that were shut down. The watchdog deletes the file after the operator returns the host to `up` (`cloudx ha reset HOST`). Any HTTP response from ha-api (including 5xx) counts as reachable. `ha_watchdog_dry_run = true` only writes to the log.

Configuration in `/etc/cloudx/ha-watchdog/ha-watchdog.conf` (`[DEFAULT]`): `ha_watchdog_host` (node name; by default the one of compute-worker on the same node, whose conf the watchdog reads before its own), `ha_watchdog_peers` (peer URLs, comma-separated; by default up to five of the others that ha-api hears), `ha_watchdog_timeout`, `ha_watchdog_migration_grace` (1800), `ha_watchdog_dry_run`, `ha_watchdog_port` (8021, open between the compute nodes), `ha_watchdog_units` (see below). With several ha-api instances that are not behind one address, set `ha_api_url` in the same conf, comma-separated (`ha_api_url = http://a:8020,http://b:8020`). This override beats the service catalog, so the fencing decision does not depend on a catalog lookup. Without the override, the watchdog saves the last ha-api URL that resolved to `/var/lib/cloudx/ha-watchdog/ha_api_url` and uses it when the catalog is unreachable; only a watchdog that starts cold while auth is unreachable and has never saved a URL counts that failed lookup as "ha-api silent". The catalog also keeps only the first URL of a comma-separated list, so failover between instances needs this override. Migration `cloudx-db-migrate ha` (`ha_0002`). ha-api puts "no watchdog seen" in the recovery note when the host sent no watchdog signal in the last 120 seconds.

### A service of a node that does not work

The watchdog also looks at `cloudx-compute-worker`, `libvirtd`, `ovs-vswitchd` and `ovn-controller` every 10 seconds (`ha_watchdog_units`, comma-separated; empty turns this off). `libvirtd` is asked for its version, so one that hangs is found too.

- A service that has failed is restarted, up to three times. systemd restarts a CloudX service itself, so this is for the others.
- One that is still down after 30 seconds, or that somebody stopped, is reported to ha-api. The node then gets no new servers: its compute service is `disabled` with a reason that begins with `ha:` (the Hypervisors page), `cloudx ha hosts` names the service in `faults`, and admins get the event `host.degraded`. A silent compute-worker counts as well.
- When everything works again the node is enabled, with `host.healthy`. A node that an admin has disabled stays disabled. During maintenance nothing of this happens.

Its VMs are not touched, because nothing says that they do not work.

### A VM that stops by itself

compute-worker starts a VM again when it is off although it should run: its qemu was killed, or the guest crashed. The owner gets `server.auto_restart` with the reason that the hypervisor gives. A VM that stops for the fourth time within 10 minutes is not started again; it goes to `ERROR` with that reason, and `cloudx server start` starts it. This is for every VM, protected or not; `auto_recovery_enabled = false` in the compute-worker's conf turns it off.

A VM that is shut down from inside (`poweroff`) stays off: it is `SHUTOFF`, with the event `server.guest_shutdown`, until somebody starts it. Up to 1.0.x it was started again. This needs libvirt to have seen the shutdown. When libvirtd was restarted or the node rebooted in between, the reason is lost, and the VM is started again. The VMs that go down because their node is shut down (`libvirt-guests`) are started again after the boot.

For comparison: Masakari detects failures through Pacemaker/Corosync and uses STONITH (IPMI) as external fencing (docs.openstack.org/masakari-monitors, hostmonitor). This watchdog is not a 1:1 replacement: it depends on the node being healthy enough to shut down its own VMs.

## Using it

- CLI: `cloudx ha hosts | protect SERVER | unprotect SERVER | protected | recoveries | reset HOST | notifications | notify HOST | recovery retry ID | segment ... | host set HOST`.
- Policy: 15 actions `ha:*` ([policy.md](policy.md)); by default members protect their own servers and see the recoveries of those, and the rest, the list of the hosts too, is for admins.
- Dashboard: High availability.
- A VM can only be protected when none of its volumes is on its own node and every volume's location is known (422 otherwise). A Ceph RBD volume counts as known: it is on no compute node. Up to 1.0.15 a server with a Ceph volume was refused with `422 server volumes could not be located`.
- A server that is `MIGRATING` is never evacuated automatically: it is recorded as `skipped` (`live migration in progress; check the target before evacuating`) and an operator decides (`docs/live-migration.md`). The watchdog leaves a domain alone while it has a migration job running (see above). Up to 1.0.15 it did not, and on the lab it destroyed the source domain in the middle of a migration: no copy of the guest ran, and the server stayed `MIGRATING` (message `... it is unclear where the guest runs`) until an operator settled it with the steps in `docs/live-migration.md`. Lab, 2026-11-27 (1.0.15-1 packages with the changed watchdog file, a protected server with a Ceph root volume migrating from the node that was cut off from ha-api, the migration held at 1 MiB/s): from 45 s to 105 s the watchdog logged `not destroying [...] yet: a live migration is running` every 10 s and destroyed nothing; ha-api marked the host `suspect`, recorded the recovery as `skipped` and `fenced` the host at 107 s, as designed. When the speed limit was lifted the migration completed, the server was `ACTIVE` on the target with its guest running, and the watchdog's next pass found the source domain gone (`rc=1`) and wrote the fence flag; the flag was removed after `forced_down` false and `cloudx ha reset`. Before the change the same scenario ended with no running guest.

## Servers on Ceph

A server whose volumes are Ceph RBD images (alone, or next to LVM volumes on other nodes) can be protected. Ceph has no ACL to revoke, so before `evacuate` the fence blocklists the clients that have each image open: `rbd status` gives the watchers (the address of the guest's Ceph client on the dead node, with its nonce), and `ceph osd blocklist add ADDRESS` cuts each of them off. Only that guest's client is cut off: other guests on the node keep their I/O, and the node can use Ceph again after it is reset. The watchers are the clients, because an image can have no lock whose owner could be named: up to 1.0.15 a data volume made by `create` had the `layering` feature only (a root volume made from an image has the default features, which include `exclusive-lock`).

- The clients are blocked for a year, and the owner of the image's exclusive lock is one of them, also when it has no watch any more; the lock is then taken away. Up to 1.0.38 a block lasted an hour, and so did the one that the new guest's client puts in place when it breaks the lock itself. A node that was cut off from Ceph for longer than that, with no watchdog, did not know that it had been blocked: when it came back, its old guest wrote to the disk of the new one. Lab, 2026-12-25 (qemu 8.2, Ceph 19.2, a test image): seen with the block of an hour, and not any more with this one.
- The cephx user of the block-store worker (`CEPH_USER`) needs permission to blocklist: `mon 'profile rbd'` includes it. With a narrower `mon` cap the fence fails with `EACCES`, the recovery is recorded as `failed` and the server is not evacuated.
- An image nobody has open at that moment is reported `no-watcher`. It does not stop the evacuation (that is what a powered-off node looks like), and the recovery's message says `no Ceph client found on VOLUME; only the watchdog stops an old guest`.
- The exclusive lock closes the hole of a node that is cut off from Ceph as well as from ha-api. Such a node loses its watch after about 30 seconds, before ha-api fences (60 + 30 seconds), so the fence finds no watcher. If the image has the `exclusive-lock` feature and the old guest holds the lock (it has written to the image), the fence blocks the owner of that lock; the old guest cannot write when its node reconnects. (Up to 1.0.38 the fence said `no-watcher` here, and it was the client of the evacuated guest that broke the lock and blocked its owner, for an hour.) New data volumes get `layering,exclusive-lock` from this change. A data volume made before it has `layering` only: enable the feature with `rbd feature enable POOL/IMAGE exclusive-lock` (on the lab this worked on an image attached to a running server, and the guest kept running). The protection does not cover an image without the feature, or a guest that has not written since it started (it holds no lock). Turn `ha-watchdog` on for any node that runs protected servers on Ceph.
- Lab, 2026-11-27 (8-node lab, hand-patched files of this change on the 1.0.15-1 packages, no watchdog): a server with a Ceph root volume (`ceph-rbd`) on `comp02` was accepted by `ha protect`; a server of this lab with an LVM volume on its own node was still refused. With only `comp02` cut off from ha-api (`iptables` `DROP` of port 8020; the guest kept running and kept its Ceph connection), ha-api marked the host `suspect` at about 80 s and moved the server to `comp01` (`ACTIVE`) by 105 s; the recovery was `done` and the host `fenced` at 122 s. The old guest's Ceph client (`172.20.0.178:0/3364032307`, the watcher of the image) was on the Ceph blocklist, with one hour to live, and the new guest's client (`comp01`) was not. A second run cut `comp01` off from both ha-api and the three Ceph nodes: the watcher was gone 37 s after the cut, the fence reported `no-watcher`, the server was still moved (`done`, message `no Ceph client found on VOLUME; only the watchdog stops an old guest`), and the old guest kept running on `comp01` until it was destroyed by hand; that is the hole above.
- `client.cloudx` (`mon 'profile rbd'`) can `ceph osd blocklist add`, but not `ceph osd blocklist rm` (`EACCES`): an operator with an admin key can remove an entry. Do that only when the old guest is gone.
- Lab, 2026-11-28 (the same lab, hand-patched files): a protected server with a Ceph root volume (features `layering,exclusive-lock,object-map,fast-diff,deep-flatten`) whose guest wrote to its disk every 3 seconds, on `comp01`, was cut off from ha-api and from the three Ceph nodes. The watcher was gone after about 30 s, the fence found no watcher and the server was moved to `comp02` (`ACTIVE`) with the host `fenced` at about 107 s. The lock moved to the new guest's client (`172.20.0.178:0/933326650`), and the old guest's client (`172.20.0.177:0/1039731058`, the lock owner before the cut) was on the Ceph blocklist, put there by Ceph when the new client broke the lock, not by ha-api's fence. A new data volume made with this change had `layering,exclusive-lock` and attached normally. Not tried: a data volume with the lock under a guest that writes to it, and a guest that had not written.
- Lab, 2026-11-29 (the same lab, hand-patched files of the release `main`): `ceph.fence` run with a cephx user that has `mon 'allow r'` only (not `profile rbd`) against the real cluster, with a watcher address made up for the test, raised `ceph failed (exit 13): Error EACCES: access denied` and left no blocklist entry. In ha-api that error is what records the recovery as `failed` and keeps the server on its host.
- Lab, 2026-11-29: a protected server with three volumes, a Ceph root volume, a Ceph data volume made with the `exclusive-lock` feature (`layering,exclusive-lock`) and an LVM data volume on the other compute node, was on `comp01`; only `comp01` was cut off from ha-api. After about 105 seconds the host was `fenced` and the server was `ACTIVE` on `comp02`, recovery `done` with no `no-watcher` note. The fence blocklisted both Ceph clients of the old guest (root image and data image, each logged `Blocklisted ... Fenced Ceph volume ...: ok`) and, in the same recovery, `comp02`'s worker unexported the LVM volume. Before the cut both images were locked by clients of `comp01`; afterwards both were locked by clients of `comp02`. What was not checked: that a write of the guest to the data disk was in progress, and that a write of the old guest after the fence failed (its clients were blocklisted, which is what makes it fail).
- Not run on a lab: a server with a Ceph data volume made before the `exclusive-lock` change and a node cut off from Ceph as well, and a guest that formats and writes its data disk during the cut.

## Servers on NFS

A server whose volumes are on the NFS backend of block-store (qcow2 files on an export every node mounts) can be protected, alone or next to Ceph and LVM volumes.

- CloudX does not manage the NFS server, so by default there is nothing to revoke per node. `POST /internal/fence` answers `no-fence` for an NFS volume, the evacuation goes on, and the recovery's message says `no NFS fence for VOLUME; only the image lock and the watchdog stop an old guest`. When the NFS server is a CloudX storage node, the node can be cut off there as well: see "Fence at the NFS server" below.
- Three things stop an old guest from writing to the file the new guest uses. First, qemu locks a qcow2 for write; on NFSv4 the server holds that lock for as long as the client's lease lasts (90 seconds for the Linux server). Second, the new qemu cannot take the lock while the old node holds it. Third, `ha-watchdog`, as for every volume type.
- Because of the lock, the first start of the evacuated guest can meet a file that is still locked (libvirt: `Is another process using the image`). `cloudx-compute-worker` on the new node then starts the domain again every 5 seconds, for `COMPUTE_START_LOCK_WAIT` seconds (default 150, in the systemd drop-in or `compute-worker.conf` of the node), and fails the build with the libvirt error when the window is used up. ha-api waits up to 300 seconds for the server to turn `ACTIVE`, so the window fits inside that. Only a lock error is retried; any other start error fails at once.
- The iSCSI initiator name is needed only for servers that have an LVM volume.
- Needs on the NFS side: the export must allow root on the nodes (`no_root_squash`), because libvirt changes the owner of the file to `64055:kvm`, and every node that runs `cloudx-block-store-worker` or `cloudx-compute-worker` mounts it at `STORAGE_NFS_DIR` (default `/var/lib/cloudx/volumes`). Use a hard mount (the default) with NFSv4.
- Not covered: a node that is cut off from the NFS server as well as from ha-api. Its lease runs out and the lock is released, so the lock no longer protects the file. In the lab the old guest did not write again (see the lab results below), but that is how this kernel and qemu behaved, not something CloudX enforces. `ha-watchdog` is the guard for this case. The fence at the NFS server below closes it, when it is set up.

### Fence at the NFS server

Optional, and only when the NFS server is a machine that runs `cloudx-block-store-worker` with every driver the deployment uses, because that worker also takes jobs from the shared block-store queue (a worker on a machine without the Ceph or LVM drivers would fail the jobs it picks up). In the lab it is a controller. Before the evacuation, that worker cuts the failed node off the server, in this order:

1. The node's IPv4 address goes into an nftables set (`inet cloudx_ha_fence`, `blocked`) whose rule drops `tcp dport 2049` from it. The node keeps its mount, but every request stalls, as on a hard mount with the link down, and it cannot take a lock back.
2. Only then are the node's NFSv4 clients expired (`expire` written to `/proc/fs/nfsd/clients/<id>/ctl`, kernel 5.3 or later), which releases the image locks at once instead of after the lease of about 90 seconds. Expiring first would release the lock of a node that is alive and writing; that is why the order is fixed, and why a failed block means nothing is expired.

`cloudx ha reset HOST` removes the address from the set before it marks the host `up`. When that fails, the answer is 502 and the host stays `fenced`; run the reset again. Reset a host only after its old guests are gone (the node was rebooted, or `ha-watchdog` or its worker destroyed them).

Settings (keys of `/etc/cloudx/cloudx.conf`; restart the service after changing them):

| Where | Key | Meaning |
|---|---|---|
| The NFS server's `block-store-worker` | `storage_nfs_fence = true` | This worker may cut nodes off; it needs root and `nft` (nftables) |
| `block-store-api` | `storage_nfs_fence_host = HOST` | The block-store host of that worker (its `block_store_host`, by default the machine's host name), the one the fence request is sent to |
| A compute node (optional) | `compute_nfs_address = IP` | The address the NFS server sees for this node. Default: the local address of the route to ha-api |

With any of these missing, nothing changes: the NFS volumes answer `no-fence`, as before. A node's address comes from its heartbeat (`cloudx ha hosts` shows it); a node that never reported one is not fenced at the NFS server. The migrations `ha_0003` (the address) and `ha_0004` (which hosts are blocked) add the columns, so run `cloudx-db-migrate ha` after the upgrade.

Limits. The block cuts off every guest of the node from that server, not only the protected ones. The set lives in the kernel of the NFS server and is gone after a reboot of the server. ha-api puts it back: for as long as a host is `fenced` and was blocked at the NFS server (`ha_hosts.nfs_blocked`, set by the recovery), the monitor asks block-store every 30 seconds (`POST /internal/refence`) to block its address again and to expire any client it set up in the meantime. A host that was fenced without an NFS block (no NFS volume among its protected servers, no address, no NFS fence worker) is never blocked this way. Between the moment knfsd answers again and the first successful call, which needs the worker on the NFS server to be up too, the node can reach the server: a gap of some tens of seconds after a reboot (measured below). `ha reset` clears the mark after it has lifted the block, and a failed reset keeps both. The grace period of a restarted knfsd also lets old clients reclaim their locks. An NFS server that CloudX does not run (a NAS) cannot be fenced this way. A fence error for an NFS volume stops the evacuation, as for LVM and Ceph, and ha-api then lifts the block again (best effort), so that a node that answers again is not left cut off. The reset needs block-store to be reachable for a host that has an address, because it cannot know otherwise whether the host is blocked. IPv4 only: a node that mounts over IPv6 is not matched.

Lab, 2026-11-30 (the 8-VM lab; the NFS server moved to `ctl03`, a controller that runs `cloudx-block-store-worker`, with `storage_nfs_fence = true` there and `storage_nfs_fence_host = ctl03` on the controllers; CloudX 1.0.16-1 with the files of this change copied in; the same CirrOS guest with the 2-second writer). One run each.

- The heartbeat carried the right address (`comp01` 172.20.0.177, `comp02` 172.20.0.178, from the route to ha-api, no setting).
- Two commands by hand first (block, then `expire`): a second qemu could open the image 2.9 seconds after the start; with the block lifted while it held the lock, the file did not change for 120 seconds.
- Node powered off: `suspect` after 79 seconds, the fence and the evacuation at about 96 seconds, the server `ACTIVE` on the other node at 100 seconds. The address was in the nftables set.
- Node alive, cut off from ha-api only, guest writing: the old guest's write counter (`virsh domblkstat`) rose by about 12 requests per second until the fence, 91 seconds after the cut, then stopped at 659, and libvirt on that node stopped answering (the domain showed `in shutdown`, stuck in I/O on the blocked hard mount, as in the lab of 2026-11-29). The new guest started 4 seconds after the fence with no lock retry (before: five retries and 31 seconds). `cloudx ha reset` lifted the block; the old domain was gone within seconds and `qemu-img check -U` of the image found no errors. In another run the evacuation was done 105 seconds after the cut.
- `ha reset` with the NFS server's worker stopped: 502 after 10 seconds and the host stayed `fenced`; with the worker back it answered 200 and the set was empty.
- The worker stopped and the node cut off from ha-api: three fence attempts failed 30 seconds apart (`fencing attempt N failed: ... Read timed out`), the server stayed `ACTIVE` on its node, and the host stayed `suspect` with `fails` 3, where the monitor stops. With the worker back and `ha reset`, the next attempt fenced the node and the server was evacuated 97 seconds after the reset.
- A node that reboots while it is blocked cannot mount the export: the boot-time mount timed out after 90 seconds and was not tried again. When that node received an evacuated server, the build failed with `root volume path does not exist` (server `ERROR`). The worker now handles this case: when the root volume file is missing, lies under `STORAGE_NFS_DIR` and that directory is not a mount point, it runs `mount STORAGE_NFS_DIR` once (from `/etc/fstab`, at most `COMPUTE_NFS_MOUNT_TIMEOUT` seconds, 30 by default) and carries on; if the share still is not there, the error says `the NFS share ... is not mounted on this node`. It does not remount a share that is mounted but stale, and a node that only receives LVM or Ceph servers is not affected. Lab, 2026-11-30: with the share unmounted on `comp02`, a cold migration of the NFS server `nfs-vm` there turned `ACTIVE` after about 10 seconds and the share was mounted again; one run, the case of a node that missed its boot-time mount was reproduced by unmounting, not by rebooting it while blocked.
- A node cut off from ha-api and the NFS server at the same time (`comp02`, both links dropped with `iptables`, compute-worker running, CloudX packages built from `main` plus the mount retry): the fence came 91 seconds after the cut, the server was `ACTIVE` on `comp01` at 114 seconds, the write counter of the old guest stopped at the cut (the NFS link was down too), and after the link came back the node stayed blocked at the NFS server (`nfs: server 172.20.0.173 not responding` on the node) and the file did not change for about 90 seconds. From about the time the new guest was up, the qemu monitor of the old domain no longer answered (`End of file from qemu monitor`), so its counter could not be read after that. One run; an earlier run in which the worker had been stopped first is not counted, because the host was fenced before the link was cut.
- The NFS server rebooted while a node was blocked (`comp02` cut off from ha-api only, compute-worker stopped so that the old guest stays alive; `ctl03`, the NFS server, rebooted 133 seconds after the cut): the fence came about 90 seconds after the cut, the write counter of the old guest stayed at 659 from then on, and after the reboot the set `inet cloudx_ha_fence` no longer existed (no nft table at all). The server was reachable again after about 75 seconds and the node logged `NFS: 172.20.0.173: lost 1 locks`. For the 150 seconds watched after that, the counter of the old guest did not move (domain `running`, no I/O error reported) and the file changed once, at the moment the server came back (probably the new guest, whose I/O was frozen by the reboot too; not checked). So the old guest did not write again in this run, but nothing in CloudX holds it back after the reboot: the block is gone and the host stays `fenced` in ha-api. One run, 2-second writer.
- The same case with the block put back by ha-api (the files of this change on `ctl01` to `ctl03`, `ha_0004` migrated; `ctl03` rebooted 154 seconds into the run): knfsd answered again about 45 seconds after the reboot command, and the node had already set up a new NFSv4 client at the server by then (1 client of its address) while the set did not exist. One failed attempt was logged by ha-api (`Read timed out`, the worker on `ctl03` was not up yet), and the next round put the address back, within about 20 seconds of the first sample that showed the server up; the same call expired the node's new client (0 clients of its address from then on). The old guest's write counter stayed at 686 through the reboot and the 150 seconds after, and the file changed only once, when the server came back. After `ha reset` the address was not blocked again, 50 seconds later included. One run.
- Both runs, as every run of the fence at the NFS server, need `forced_down` to be cleared before the node can take servers again: `ha reset` alone leaves it set and an evacuation then fails with `No valid host was found`. Order: `PUT /os-services/HOST` with `forced_down` false, then `cloudx ha reset HOST`.

Lab, 2026-11-29 (the 8-VM lab, `nfs-kernel-server` on `ceph01` exporting to `172.20.0.0/24`, mounted on the three controllers and both compute nodes, NFSv4.2 hard mounts, kernel 6.8; CloudX 1.0.15 with the files of this change copied in). The test guest is CirrOS with an NFS root that appends a line to a file on its root disk every 2 seconds (the first runs wrote to `/tmp`, a tmpfs, so they showed boot activity only and are not counted below). `ha-watchdog` was off unless a result says otherwise.

- Backend: create, boot from an NFS root, attach and detach, snapshot, restore from a snapshot, clone, delete all work. Extend is refused while the volume is attached, as for the other backends. Two bugs showed up and are fixed here: a volume type could not be created with `--backend nfs`, and a snapshot looked for `NAME.qcow2.qcow2`.
- The lock holds: a second qemu on another node on a file in use fails with `Failed to get "write" lock`, and the evacuation of a server whose old node was alive failed the same way before the retry existed.
- Node powered off: the host turned `suspect` after about 80 seconds and the file could be opened by another node after 63 and 92 seconds in two runs, so the lease is the delay and 150 seconds covers it. The second run evacuated the server to the other node and it turned `ACTIVE`.
- Node alive, cut off from ha-api only (the guest keeps running on it): the server was evacuated at about 95 seconds, the new node met the locked file, and the retry started the domain on the sixth try, 31 seconds later. The old node's worker saw that the API puts the server on another host, destroyed its own copy of the domain, which released the lock, and the new domain started. This depends on that worker reaching compute-api; the server was `ACTIVE` on the new node and the old node had no domain left. Without the retry the server stayed in `ERROR` on the new node with no domain, and `evacuate` again was refused (`host must be forced down first`); `rebuild` would have overwritten the disk. With `ha-watchdog` on, the watchdog destroyed the guest 45 seconds after the cut, the lock was free, and the new guest started about 85 seconds after the cut with no retry.
- Node alive, cut off from the NFS server only, for 93 seconds: the lock was released although the node was up, and another qemu could take it and keep it against a third open. After the link came back the kernel logged `NFS: lost 1 locks`. The old domain stayed `running`, but its disk I/O was frozen: the write counter stopped at the moment of the cut and the file's modification time did not move for the 130 seconds watched.
- Node alive, cut off from ha-api and the NFS server (the case the lock does not cover), `ha-watchdog` and the node's worker stopped so that the old guest stays alive: the server was evacuated at about 100 seconds and the new guest ran. When the link came back, the old guest's write counter (`virsh domblkstat`) stayed at the value it had at the cut for the 160 seconds watched, and the file did not change. One run, with a 2-second writer; the old guest is frozen, not stopped.
- The same case with `ha-watchdog` on: it declared the node isolated after 45 seconds, but `virsh destroy` returned an error because libvirtd could not `SIGKILL` the qemu process (`Device or resource busy`): a process stuck in I/O on a hard NFS mount does not die until the mount answers again. The server was evacuated all the same once the lock expired, and the old process was gone after the link returned. While it was stuck it could not write.

## Configuration

- Controller: `ha_api_url` in `cloudx.conf`. Unit `cloudx-ha-api`, migration `cloudx-db-migrate ha`.
- Every compute node: `ha_api_url = http://<controller>:8020` in `cloudx.conf`.
- NFS fence (optional): `storage_nfs_fence`, `storage_nfs_fence_host`, `compute_nfs_address`, see "Fence at the NFS server".

## Lab results

Two CirrOS VMs (one with its root on the storage node, one on the compute node), both protected.

- Positive: `cloudx-compute-worker` and libvirtd on the compute node were stopped. About 100 seconds later the host was `fenced`, VM `ha1` moved to the storage node and was `ACTIVE`, and the recovery was `done`. The iSCSI sessions on the target were zero and the target was torn down. The old qemu stayed alive on the dead node with its iSCSI session already cut; it can no longer write.
- Negative: the storage node was shut down. The VM whose root was on the storage node was recorded as `skipped` (`volume on failed host`) and not evacuated. The other VM was evacuated.
- Blip: the worker was stopped for 20 seconds and then started. No action; the host went back to `up`.
- Found during testing: `PUT /os-services` and `evacuate` originally accepted only an admin JWT, so ha-api was rejected (401). Fixed with `AdminOrInternal`.

Run again on 2026-11-27 with the 1.0.15 packages (ha-api on the three controllers, `comp01` and `comp02`, one protected CirrOS server `ha-t2` with an LVM root volume on the other compute node). The watchdog unit is disabled after an install and its conf is empty, so it was configured (`ha_watchdog_host`, `ha_watchdog_peers` pointing at the other node, no `ha_api_url` override) and started on both nodes. The ha-api path was cut with `iptables -I OUTPUT -p tcp --dport 8020 -j DROP`; use `DROP`, because a refused connection counts as reachable.

- Both nodes cut off for 56 seconds: at 45 s each watchdog logged `hold` (no peer reached ha-api either) and again at 55 s. No domain was destroyed, no fence flag was written, both hosts stayed `up`, no recovery was started.
- Only the node of the protected server cut off: at 45 s the watchdog logged `kill`, destroyed the domain and wrote the fence flag. ha-api marked the host `suspect` at 82 s, `recovering` at 105 s and `fenced` at 116 s; the recovery started 55 s after the destroy, was `done`, and the server was `ACTIVE` on the other node. A server that was not protected, on the same node, was not touched.
- A protected server migrating away from the node that was cut off (migration held at 1 MiB/s with `virsh migrate-setspeed`, so it was still running): at 45 s the watchdog destroyed the domain on the source and the migration failed (`domain is not running`); the domain on the target was removed. ha-api marked the host `suspect` at 64 s, recorded the recovery as `skipped` (`live migration in progress; check the target before evacuating`) at about 91 s and `fenced` the host at 104 s. The server stayed `MIGRATING` on the source with no running guest anywhere. After the rule was removed, the host reset and the server settled with the internal finish call (`result` `error`), it was `ACTIVE`, and the compute worker's auto-recovery started the shut-off domain about a minute later.
- When the guest had already moved before the cut (the migration took a few seconds), nothing was lost: the watchdog of the old node still used its cached list, tried to destroy the domain that is no longer there (`rc=1`) and wrote the fence flag; ha-api did not evacuate anything because no protected server was left on that host.
- Recovery by hand (rule removed, `forced_down` false, `cloudx ha reset comp01`): the host was `up` again, the watchdog removed the fence flag, and compute-worker destroyed the stale domain on the old node (`host in API is comp02`).

Run again on 2026-11-30 with the 1.0.16 packages (the two compute nodes of the 8-node lab, ha-api on the three controllers), for the two fixes of that release:

- A protected CirrOS server with a Ceph root volume, stopped (`SHUTOFF`) on `comp01`, and `comp01` powered off (`qm stop`): the host went `suspect` at 76 s, `recovering` at 107 s, the server was on `comp02` and `SHUTOFF` at 184 s and the recovery was `done`. Before the fix the recovery was recorded as `failed` after 300 seconds.
- A protected server with a Ceph root migrating from `comp01` to `comp02` (migration held at 1 MiB/s with `virsh migrate-setspeed`, checked running for 18 seconds before the cut), `comp01` cut off from ha-api (`iptables -I OUTPUT -p tcp --dport 8020 -j DROP`): at 45, 55 and 65 s the watchdog logged `not destroying [...] yet: a live migration is running` and did not destroy the domain. The migration finished by itself 77 s after the cut (the workers talk over RabbitMQ, which was not cut) and the server was `ACTIVE` on `comp02`. At 75 s of silence (80 s after the cut) the watchdog used its cached list, tried to destroy a domain that was no longer on the node (`rc=1`), and nothing was lost. The host was `fenced` by ha-api afterwards and was returned with `forced_down` false and `cloudx ha reset comp01`.
- A first attempt of the migration case did not count: the migration failed 10 seconds after it started (`ssh: Could not resolve hostname comp01`, cloud-init had rewritten `/etc/hosts` of the lab nodes after a power cycle and dropped the lines for the other node), so no job was running when the watchdog looked and it destroyed the domain, as it should. A live migration needs the compute nodes to resolve each other's names.

Run on 2026-12-25 (Ceph volumes, three ha-api instances, no watchdog):

- Both compute nodes cut off from ha-api for 150 seconds: both `suspect`, nothing fenced, both `up` again within 20 seconds after the first heartbeat.
- `comp01` with two protected servers: its worker stopped and its guests cut off from Ceph. The recovery began after 97 seconds, and the ha-api that led was stopped 4 seconds into it, with one server moved. Another instance took the lead and went on; the host was `fenced` after 115 seconds with both servers `ACTIVE` on `comp02`. After their connection to Ceph was back, the old guests' writes were refused (`Cannot send after transport endpoint shutdown`).

Run on 2026-12-25 with notifications and recoveries side by side (the 8-node lab, servers with a Ceph root volume, `cloudx-compute-worker` on `comp01` stopped and its guests running on, no watchdog):

- `cloudx ha notify comp01` with three protected servers: all three `ACTIVE` on `comp02` after 21 seconds. Without a notification the recovery started 91 seconds after the worker had stopped.
- The same report while the worker ran: nothing was moved or cut off, and the host was `up` again after 10 seconds.
- `comp02` disabled, so that no node could take the servers: both were `pending` with `No valid host was found`; 11 seconds after `comp02` was enabled both were `ACTIVE` there.
- The leading ha-api killed (`SIGKILL`) 1.2 seconds after it had started a recovery: another instance took the lead 9 seconds later and went on; both servers were `ACTIVE` on `comp02` 17 seconds after the start, each with one domain there, and the old guests wrote no more.
- `cloudx ha reset comp01` alone returned the host, and servers could be migrated back right after its worker had started: the worker now removes guests that run elsewhere before it takes work. Before that change such a build failed with `domain already exists`.

Segments, the same day and lab (it has two compute nodes, so the larger segment had three simulated ones that never report, and the reserved mark of `comp02`, which was not empty, was set in the database):

- 4 of 5 nodes of a segment silent, one of them `comp01` with two protected servers: nothing was moved or cut off, all four were `held`, and each had one `host.recovery_held` event. `cloudx ha notify comp01` then moved both servers in 10 seconds.
- `--method reserved_host` with `comp02` reserved: the recovery took it into service, both servers were `ACTIVE` there after 17 seconds, and `host.reserved_used` said that none was left.

The monitors, the same day (`cloudx-ha-watchdog` started on both compute nodes, with only `ha_watchdog_host` in its conf; each found the other through ha-api):

- `cloudx-compute-worker` on `comp01` stopped for two minutes: the host stayed `up`, nothing was moved, and 45 seconds after the stop its compute service was `disabled` with `ha: cloudx-compute-worker does not run`. Within 14 seconds of the start it was enabled again.
- `ovn-controller` killed with systemd's own restart turned off: the watchdog had it running again a second later.
- The qemu of a server killed four times: started again after 7, 31 and 32 seconds, with a `server.auto_restart` event each time, and `ERROR` with the reason after the fourth. `cloudx server start` brought it back.
- `comp01` cut off from ha-api only (`iptables`, port 8020), with two protected servers: its watchdog asked the one on `comp02`, which still reached ha-api, and destroyed both guests at 45 seconds. They were `ACTIVE` on `comp02` 99 seconds after the cut.

Without any setting for the watchdog, the same day:

- Each watchdog named its node like compute-worker does and found the other one. With port 8021 closed on `comp02` for a minute, the one on `comp01` no longer counted it.
- `poweroff` in a guest: `SHUTOFF` 16 seconds later, and still so after a reboot of the node. The guest beside it, which `libvirt-guests` had shut down for that reboot, was started 30 seconds after compute-worker was back.
- `comp01` cut off from ha-api: its protected guest was destroyed after 45 seconds and `ACTIVE` on `comp02` 99 seconds after the cut.

## Two ha-api instances

A second instance may run on another node (the same `cloudx-ha-api` unit). All endpoints are active on both; only one instance runs the monitor loop, the holder of a `pg_try_advisory_lock` on the shared PostgreSQL. The lock is released automatically when the process or its connection dies, and the other instance takes it within about 10 seconds. A new leader gives every host a fresh `last_seen` (a 60-second grace period before it is judged).

Install on the second node:
1. `/etc/cloudx/ha-api/ha-api.conf` (`[DEFAULT]`) with `database_url` pointing at the controller's PostgreSQL, and `compute_api_url`, `block_store_api_url`, `auth_api_url` pointing at the controller.
2. On the controller: a `pg_hba.conf` line for that node's IP only (`/32`, `scram-sha-256`), and open 5432 only from that node.
3. On all compute nodes: `ha_api_url = http://controller:8020,http://node2:8020`. compute-worker sends its heartbeat to the first instance that answers; the watchdog treats ha-api as reachable if either one answers.

Limits: PostgreSQL, compute-api, block-store-api and auth stay on the controller. If the controller dies, the second instance is alive but cannot evacuate. The dashboard only knows one ha-api URL.

Lab results (two instances: the controller and a compute node): exactly one leader; the controller's ha-api was stopped and the compute node took the lock within 2 seconds; with the old leader down, compute-worker and libvirtd on the compute node were stopped and the second instance evacuated the protected VM to the storage node (recovery `done`); the old ha-api was started again, became a follower, and there was no double evacuation. With the controller's ha-api down, heartbeats and protection still worked through the second instance.

## Cleanup after evacuate

When the old node recovers, compute-worker deletes domains that the API says have moved host, then logs out the iSCSI sessions of those domains' disks. Orphan sessions with no domain are not cleaned up.

## Limits

See the release notes (`docs/releases/v0.8.5.md`).
