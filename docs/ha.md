# Instance HA (Masakari-like)

Automatically recovers protected VMs when a compute node dies. It covers the basic Masakari features (host monitor and host recovery), not 1:1.

## Architecture

- `ha-api` (controller, port 8020, one process with one monitor thread). Tables `ha_hosts`, `ha_protected`, `ha_recoveries`. No new worker.
- `cloudx-compute-worker` sends a heartbeat every 10 seconds to `POST /internal/heartbeat/{host}`, together with that node's `initiator_iqn`. A failed send is only logged.
- block-store has a new internal endpoint `POST /internal/fence`: it asks the block-store-worker that owns each LVM volume to run `unexport_volume` (revoking the iSCSI ACL), and any block-store-worker to run `fence_volume` for each Ceph volume (blocklisting the clients that have the image open, see "Servers on Ceph"). The result comes back per volume (`ok`, `no-watcher` or an error).
- compute: `PUT /os-services/{host}` and `POST /servers/{id}/evacuate` now accept the internal token as well as admin.

## Flow

1. The monitor checks every 10 seconds. A host that is `up` with a heartbeat older than 60 seconds becomes `suspect`.
2. If it is still silent after 30 more seconds, the host is considered dead. A heartbeat that comes back before then cancels everything (no fencing, no evacuate).
3. Only VMs in `ha_protected` are handled. With no protected VMs, the host is just marked `forced_down`.
4. Pre-check: a VM whose root or data volume is on the dead host, or whose location is unknown, is recorded as `skipped` and not evacuated.
5. Required order: `forced_down=true`, revoke the iSCSI ACL of every LVM volume and blocklist the clients of every Ceph volume of the VMs that passed, and only then `evacuate`. The node's `initiator_iqn` is needed only for a VM that has an LVM volume. If fencing fails there is no evacuate; the host stays `suspect` and is retried, at most 3 times, then it stops until an operator steps in.
6. Each VM is verified within 300 seconds: `ACTIVE`, or `SHUTOFF` for a VM that was stopped (evacuate keeps the status it had; a VM in `ERROR` comes back `ACTIVE`). The result is in `GET /recoveries` (`done`, `failed`, `skipped`). Up to 1.0.15 only `ACTIVE` counted, so a stopped VM was recorded `failed` after 300 seconds although it had moved, and the VMs after it on the same host waited those 300 seconds. Found by reading the code; run on the lab on 2026-11-28 (hand-patched files on the 1.0.15-1 packages): with a protected `SHUTOFF` server and a protected `ACTIVE` one on the node that was cut off from ha-api, both recoveries were `done` (the stopped one `SHUTOFF` on the other node, with the note that no Ceph client was found, as nothing had its image open), and the host was `fenced` about 70 seconds after the recovery started.
7. The host becomes `fenced`. A heartbeat that returns changes nothing.

## Recovering a node (manual)

1. Make sure the node is healthy; old VMs on that node may still be running and must be cleaned up (`virsh destroy` and `undefine`, iSCSI logout). A Ceph client that was blocklisted stays blocked for an hour (the Ceph default); a new qemu process connects with a new address and is not affected.
2. `PUT /os-services/{host}` with `{"forced_down": false}`.
3. `cloudx ha reset HOST`.

## Watchdog (self-fencing)

With no BMC in the lab, an isolated node shuts down its own protected VMs. The `cloudx-ha-watchdog` unit (root, on every compute node, separate from compute-worker) keeps the list of protected VMs from ha-api. When ha-api is unreachable for 45 seconds, it asks its peers (`GET /reach`):

- a peer can still reach ha-api, or no peer answers: this node is isolated, and the protected VMs are `virsh destroy`ed;
- no peer can reach ha-api either: ha-api or the controller is down, no action;
- no peers configured, or an empty list: no action;
- a protected VM that has a live-migration job running (`virsh domjobinfo` shows a migration) is left alone, because ha-api does not evacuate a `MIGRATING` server and destroying it would kill the guest in the middle of the move. The watchdog looks again every 5 seconds and destroys the VM on the first pass after the job has ended. A job that lasts longer than `ha_watchdog_migration_grace` (1800 seconds, the default `live_migration_timeout`) no longer protects the VM. Other jobs (a snapshot, for example) do not count.

Before `destroy`, the watchdog writes `/var/lib/cloudx/ha-watchdog/fenced`; while that file exists, compute-worker does not restart VMs that were shut down. The watchdog deletes the file after the operator returns the host to `up` (`forced_down=false`, then `cloudx ha reset HOST`). Any HTTP response from ha-api (including 5xx) counts as reachable. `ha_watchdog_dry_run = true` only writes to the log.

Configuration in `/etc/cloudx/ha-watchdog/ha-watchdog.conf` (`[DEFAULT]`): `ha_watchdog_host` (node name), `ha_watchdog_peers` (peer URLs, comma-separated), `ha_watchdog_timeout`, `ha_watchdog_migration_grace` (1800), `ha_watchdog_dry_run`, `ha_watchdog_port` (8021). A node that runs the watchdog must also have `ha_api_url` in the same conf, comma-separated when there are several ha-api instances (`ha_api_url = http://a:8020,http://b:8020`). This override beats the service catalog, so the fencing decision does not depend on a catalog lookup. Without the override, the watchdog saves the last ha-api URL that resolved to `/var/lib/cloudx/ha-watchdog/ha_api_url` and uses it when the catalog is unreachable; only a watchdog that starts cold while auth is unreachable and has never saved a URL counts that failed lookup as "ha-api silent". The catalog also keeps only the first URL of a comma-separated list, so failover between instances needs this override. Migration `cloudx-db-migrate ha` (`ha_0002`). ha-api puts "no watchdog seen" in the recovery note when the host sent no watchdog signal in the last 120 seconds.

For comparison: Masakari detects failures through Pacemaker/Corosync and uses STONITH (IPMI) as external fencing (docs.openstack.org/masakari-monitors, hostmonitor). This watchdog is not a 1:1 replacement: it depends on the node being healthy enough to shut down its own VMs.

## Using it

- CLI: `cloudx ha hosts | protect SERVER | unprotect SERVER | protected | recoveries | reset HOST`.
- Dashboard: High availability.
- A VM can only be protected when none of its volumes is on its own node and every volume's location is known (422 otherwise). A Ceph RBD volume counts as known: it is on no compute node. Up to 1.0.15 a server with a Ceph volume was refused with `422 server volumes could not be located`.
- A server that is `MIGRATING` is never evacuated automatically: it is recorded as `skipped` (`live migration in progress; check the target before evacuating`) and an operator decides (`docs/live-migration.md`). The watchdog leaves a domain alone while it has a migration job running (see above). Up to 1.0.15 it did not, and on the lab it destroyed the source domain in the middle of a migration: no copy of the guest ran, and the server stayed `MIGRATING` (message `... it is unclear where the guest runs`) until an operator settled it with the steps in `docs/live-migration.md`. Lab, 2026-11-27 (1.0.15-1 packages with the changed watchdog file, a protected server with a Ceph root volume migrating from the node that was cut off from ha-api, the migration held at 1 MiB/s): from 45 s to 105 s the watchdog logged `not destroying [...] yet: a live migration is running` every 10 s and destroyed nothing; ha-api marked the host `suspect`, recorded the recovery as `skipped` and `fenced` the host at 107 s, as designed. When the speed limit was lifted the migration completed, the server was `ACTIVE` on the target with its guest running, and the watchdog's next pass found the source domain gone (`rc=1`) and wrote the fence flag; the flag was removed after `forced_down` false and `cloudx ha reset`. Before the change the same scenario ended with no running guest.

## Servers on Ceph

A server whose volumes are Ceph RBD images (alone, or next to LVM volumes on other nodes) can be protected. Ceph has no ACL to revoke, so before `evacuate` the fence blocklists the clients that have each image open: `rbd status` gives the watchers (the address of the guest's Ceph client on the dead node, with its nonce), and `ceph osd blocklist add ADDRESS` cuts each of them off. Only that guest's client is cut off: other guests on the node keep their I/O, and the node can use Ceph again after it is reset. The watchers are the clients, because an image can have no lock whose owner could be named: up to 1.0.15 a data volume made by `create` had the `layering` feature only (a root volume made from an image has the default features, which include `exclusive-lock`).

- The cephx user of the block-store worker (`CEPH_USER`) needs permission to blocklist: `mon 'profile rbd'` includes it. With a narrower `mon` cap the fence fails with `EACCES`, the recovery is recorded as `failed` and the server is not evacuated.
- An image nobody has open at that moment is reported `no-watcher`. It does not stop the evacuation (that is what a powered-off node looks like), and the recovery's message says `no Ceph client found on VOLUME; only the watchdog stops an old guest`.
- The exclusive lock closes the hole of a node that is cut off from Ceph as well as from ha-api. Such a node loses its watch after about 30 seconds, before ha-api fences (60 + 30 seconds), so the fence finds no watcher (`no-watcher`). If the image has the `exclusive-lock` feature and the old guest holds the lock (it has written to the image), the client of the evacuated guest breaks the lock of that owner, which has no watch, and has the owner blocklisted; the old guest cannot write when its node reconnects. New data volumes get `layering,exclusive-lock` from this change. A data volume made before it has `layering` only: enable the feature with `rbd feature enable POOL/IMAGE exclusive-lock` (on the lab this worked on an image attached to a running server, and the guest kept running). The protection does not cover an image without the feature, or a guest that has not written since it started (it holds no lock). Turn `ha-watchdog` on for any node that runs protected servers on Ceph.
- Lab, 2026-11-27 (8-node lab, hand-patched files of this change on the 1.0.15-1 packages, no watchdog): a server with a Ceph root volume (`ceph-rbd`) on `comp02` was accepted by `ha protect`; a server of this lab with an LVM volume on its own node was still refused. With only `comp02` cut off from ha-api (`iptables` `DROP` of port 8020; the guest kept running and kept its Ceph connection), ha-api marked the host `suspect` at about 80 s and moved the server to `comp01` (`ACTIVE`) by 105 s; the recovery was `done` and the host `fenced` at 122 s. The old guest's Ceph client (`172.20.0.178:0/3364032307`, the watcher of the image) was on the Ceph blocklist, with one hour to live, and the new guest's client (`comp01`) was not. A second run cut `comp01` off from both ha-api and the three Ceph nodes: the watcher was gone 37 s after the cut, the fence reported `no-watcher`, the server was still moved (`done`, message `no Ceph client found on VOLUME; only the watchdog stops an old guest`), and the old guest kept running on `comp01` until it was destroyed by hand; that is the hole above.
- `client.cloudx` (`mon 'profile rbd'`) can `ceph osd blocklist add`, but not `ceph osd blocklist rm` (`EACCES`): an entry lives for its hour; an operator with an admin key can remove it.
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

Optional, and only when the NFS server is a machine that runs `cloudx-block-store-worker` (a storage node, as in the lab). Before the evacuation, that worker cuts the failed node off the server, in this order:

1. The node's IPv4 address goes into an nftables set (`inet cloudx_ha_fence`, `blocked`) whose rule drops `tcp dport 2049` from it. The node keeps its mount, but every request stalls, as on a hard mount with the link down, and it cannot take a lock back.
2. Only then are the node's NFSv4 clients expired (`expire` written to `/proc/fs/nfsd/clients/<id>/ctl`, kernel 5.3 or later), which releases the image locks at once instead of after the lease of about 90 seconds. Expiring first would release the lock of a node that is alive and writing; that is why the order is fixed, and why a failed block means nothing is expired.

`cloudx ha reset HOST` removes the address from the set before it marks the host `up`. When that fails, the answer is 502 and the host stays `fenced`; run the reset again. Reset a host only after its old guests are gone (the node was rebooted, or `ha-watchdog` or its worker destroyed them).

Settings (keys of `/etc/cloudx/cloudx.conf`; restart the service after changing them):

| Where | Key | Meaning |
|---|---|---|
| The NFS server's `block-store-worker` | `storage_nfs_fence = true` | This worker may cut nodes off; it needs root and `nft` (nftables) |
| `block-store-api` | `storage_nfs_fence_host = HOST` | The block-store host of that worker (its `block_store_host`, by default the machine's host name), the one the fence request is sent to |
| A compute node (optional) | `compute_nfs_address = IP` | The address the NFS server sees for this node. Default: the local address of the route to ha-api |

With any of these missing, nothing changes: the NFS volumes answer `no-fence`, as before. A node's address comes from its heartbeat (`cloudx ha hosts` shows it); a node that never reported one is not fenced at the NFS server. The migration `ha_0003` adds the column, so run `cloudx-db-migrate ha` after the upgrade.

Limits. The block cuts off every guest of the node from that server, not only the protected ones. The set lives in the kernel of the NFS server: after a reboot of the server it is gone until the next fence, and the grace period of a restarted knfsd lets old clients reclaim their locks. An NFS server that CloudX does not run (a NAS) cannot be fenced this way. A fence error for an NFS volume stops the evacuation, as for LVM and Ceph, and ha-api then lifts the block again (best effort), so that a node that answers again is not left cut off. The reset needs block-store to be reachable for a host that has an address, because it cannot know otherwise whether the host is blocked. IPv4 only: a node that mounts over IPv6 is not matched.

Lab, 2026-11-30, with the commands of the two steps run by hand on `ceph01` (the code of this section was then tested with unit tests only): a guest with an NFS root on `comp02` writing every 2 seconds; the node was blocked and its client expired, and a second qemu on `comp01` could open the image 2.9 seconds after the start of the fence (before: `Failed to get "write" lock`). The block was then lifted while the second qemu held the lock: for 120 seconds the file's size, modification time and checksum did not change, the old guest's write counter stayed at the value of the cut, and the node logged `NFS: lost 1 locks`. One run, with a 2-second writer. The full run with the code (power-off, cut off from ha-api only, cut off from both, reset, worker down) has not been done.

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
