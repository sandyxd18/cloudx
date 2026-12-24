# Live migration and draining a compute node

Live migration moves a running server to another compute node without stopping it. `cloudx host drain` uses it to empty a node before maintenance. Cold migration (`POST /servers/{ref}/migrate`, which restarts the server on the target) still exists and is what `drain` uses for stopped servers.

> Status: the code is covered by unit tests with a fake libvirt and a fake RPC, and it was run on the 8-node lab (three controllers, three Ceph nodes, two compute nodes, CirrOS servers and a k3s cluster) on 2026-11-27. The multi-chassis port handover and TLS were added later and run on the 5-node lab on 2026-12-21. The results are in "What was run on a lab" at the end of this page. The lab has two compute nodes; a bigger cloud, other guests and a slower network can behave differently.

## What can be moved

| Disk of the server | Live migration |
|---|---|
| Root or data volume on Ceph RBD | Yes. Every compute node opens the image, with its own libvirt secret: the target tells the source its `ceph_secret_uuid` (the one `cloudx-setup-ceph-secret` wrote to its `compute-worker.conf`) and the source puts it into the XML it sends. |
| LVM volume on another node (the server reaches it over iSCSI) | Yes. The target logs in to the same volume and the source logs out afterwards. |
| LVM volume on the node the server runs on | Only with `cloudx server live-migrate`: the target then reads the volume over iSCSI from the source node. A plain `cloudx host drain` skips such a server and lists it, because the volume stays on the node that is being emptied. `cloudx host drain --move-volumes --target NODE` copies the volume to NODE first (see *Moving local volumes too*). |

Live migration itself copies no disk (there is no libvirt block migration). A volume that lives on the node you want to empty is copied to another storage node as a separate step before it: an online volume migration, one volume at a time.

Only `ACTIVE` servers can be moved live. Paused, suspended, stopped and other states are refused (`drain` cold-migrates `SHUTOFF` servers and skips the rest).

## Prerequisites

1. **ssh between the compute nodes** (not needed with TLS, see *Live migration over TLS*). The compute worker runs as root on every node and opens a libvirt connection `qemu+ssh://root@NODE/system` to the target. Nothing creates the keys for you: run the script from any machine that can ssh to all the compute nodes as a user with passwordless sudo (the lab notes use `ubuntu`). The `cloudx-cli` package installs it as `cloudx-setup-migration-ssh`; in a source checkout it is `scripts/setup-migration-ssh.sh` (same script, same options):

   ```bash
   cloudx-setup-migration-ssh --dry-run comp01 comp02    # print the plan, run no ssh
   cloudx-setup-migration-ssh comp01 comp02 comp03
   scripts/setup-migration-ssh.sh comp01 comp02 comp03   # the same, from a source checkout
   ```

   For each node the script creates `/root/.ssh/cloudx_migration` (ed25519, no passphrase) when it is missing, adds the public key of every node to `/root/.ssh/authorized_keys` of every other node (no duplicates), fills `/root/.ssh/known_hosts` with the host keys of the other nodes (`ssh-keyscan`), and writes a `Host` block per other node in `/root/.ssh/config` that uses `IdentityFile /root/.ssh/cloudx_migration`. It can be run again. Use the same node names that `live_migration_host` will hold (by default the compute node name, `compute_host`), and make sure every node can resolve them. Use `--user NAME` or the environment variable `SSH_USER` for a different ssh user.

2. **Network between the compute nodes.** TCP 22 (the libvirt connection; TCP 16514 instead with TLS) and TCP 49152-49215 (the memory of the guest, sent by QEMU) must be open from every compute node to every other one. Both go to the target's `live_migration_host`: the worker passes it to libvirt as the address of the memory stream (`tcp://HOST`), so set it to an address on the network you want that traffic on. Without TLS the memory travels unencrypted. Nothing else changes: iSCSI and Ceph work as before.

3. **A unique iSCSI initiator name per node.** The storage node keeps one access entry per initiator name, and during a live migration of a server with an LVM volume both compute nodes are logged in to that volume at once. Nodes cloned from one template share `/etc/iscsi/initiatorname.iscsi`; the target then refuses the migration (`... have the same iSCSI initiator name ...`) and nothing changes. Check with `sudo cat /etc/iscsi/initiatorname.iscsi` on each node, and give a node a new name when two match (log out of its iSCSI sessions first, or do it while no server with an LVM volume runs there):

   ```bash
   echo "InitiatorName=$(sudo iscsi-iname)" | sudo tee /etc/iscsi/initiatorname.iscsi
   sudo systemctl restart iscsid
   ```

   Servers on Ceph RBD only are not affected.

4. **Security consequence.** After step 1 every compute node can log in as root on every other compute node, with a key that has no passphrase. Anyone who gets root on one compute node gets root on all of them. The host keys that the script puts into `known_hosts` come from `ssh-keyscan`, which is trust on first use: it takes whatever answers on that name at that moment, so run the script only on a network you trust. Keep the compute nodes on a management network that only operators reach, and do not run the script if that trade is not acceptable. Removing the access later is a matter of deleting the `cloudx-migration@...` lines from `/root/.ssh/authorized_keys` and the `cloudx-migration` blocks from `/root/.ssh/config`.

5. **A version that knows the call.** Upgrade all compute nodes first, then compute-api. Follow that order: a node that has not been upgraded does not know the new calls (see the last rows of the troubleshooting table for what that looks like).

## Configuration

All settings are optional and go in `/etc/cloudx/compute-worker/compute-worker.conf`, section `[DEFAULT]` (see `etc/cloudx/cloudx.conf.sample`). The same names in upper case work as environment variables.

| Key | Default | Meaning |
|---|---|---|
| `live_migration_host` | the node name (`compute_host`) | The name or address the other nodes use to reach this node. It is what is put into the URI below, so it must match the `Host` names the script wrote, and it is also where the memory stream goes (ports 49152-49215). An IPv6 address is written without brackets (`fd00:10::12`); the worker adds them in both URIs. |
| `live_migration_uri` | `qemu+ssh://root@{host}/system`, or `qemu+tls://{host}/system` when `live_migration_tls` is on | Template of the libvirt connection to the target. `{host}` is replaced by the `live_migration_host` of the target. |
| `live_migration_tls` | `false` | Encrypt the libvirt connection and QEMU's memory stream with the node certificates (see *Live migration over TLS*). Every compute node needs the same value: a move between a node with TLS and one without is refused. |
| `live_migration_multi_chassis` | `true` | Bind the ports of the guest on both nodes during the move, so the network pause is short (see *The network pause*). `false` brings back the old handover. |
| `live_migration_timeout` | `1800` | Seconds in total before the migration is aborted and rolled back. |
| `live_migration_max_downtime_ms` | `300` | The longest pause, in milliseconds, libvirt may take for the last step. |
| `live_migration_bandwidth_mbps` | `0` | Cap on the memory transfer in megabits per second. `0` means no cap. |
| `live_migration_auto_converge` | `false` | Slow the vCPUs of a guest that dirties memory faster than it can be sent, so the migration can finish. |

A key that is present but empty (`live_migration_timeout =`) means its default.

## Moving one server

```bash
cloudx server live-migrate web-1                  # the scheduler picks the target
cloudx server live-migrate web-1 --host comp02    # a given target
cloudx server show web-1                          # MIGRATING while it runs, ACTIVE when done
```

The call answers at once (`202`) with the source and target. The server stays `MIGRATING` and keeps its old `host` until the guest runs on the target, then `host` changes and the status goes back to `ACTIVE`. The policy action is `compute:server:live_migrate`, `role:admin` by default ([policy.md](policy.md)).

The request is refused with `409` (and nothing changes) when:

- the server is not `ACTIVE`, or it is locked (a lock holds for admins too: unlock it first);
- the server has no host, no root volume or no libvirt domain;
- a volume of the server is not `in-use` or has no path;
- the target is the server's own host, is disabled, is forced down, or is not a known compute node;
- no host can take the server (`No valid host was found`).

The placement claim of the server moves to the target when the migration starts and comes back to the source if it fails.

While a server is `MIGRATING`, start, stop, reboot, pause, resume, suspend, rebuild, rescue, unrescue, set-password, delete and detaching a port are refused with `409` (`server is MIGRATING (a migration is in progress); retry when it has finished`). Wait for the migration to end. The same holds during a cold migration.

### The network pause

The guest is paused for a short moment while the last memory is copied (`live_migration_max_downtime_ms`). Its ports must then be bound on the new node.

With `live_migration_multi_chassis` on (the default), the source asks networking-api to bind every port of the server on both nodes before the memory is copied: OVN sets `requested-chassis="SOURCE,TARGET"` and `activation-strategy=rarp` on the logical switch port. The target's `ovn-controller` installs the flows in advance and lets traffic through as soon as the guest sends its RARP announcement from the new node. The worker binds the taps on the target before the move, so nothing waits for the worker after it. When the move ends, both options are removed again (also after a rollback), so the port is bound to the node the guest runs on and nothing pins it there. When networking-api or the chassis name cannot be reached, the move goes ahead with the old handover and the action's message says `multi-chassis handover not used (...); the ports moved the old way`.

With the old handover (`live_migration_multi_chassis = false`, or the fallback above), the worker removes the taps on the source after the move and then binds the ports on the target, which takes longer.

Measured on the lab on 2026-12-21 (OVN 24.03, CirrOS `tiny` servers, a ping every 50 ms from a controller to the floating IP and from another server on the same network to the fixed IP):

| Handover | Lost pings | Longest gap |
|---|---|---|
| Multi-chassis (6 moves) | 2-3 | 100-200 ms |
| Multi-chassis with TLS (3 moves) | 3-6 | 200-360 ms |
| Old handover (3 moves) | 10-12 | 550-660 ms |

A larger guest, a busy one or a slower network makes the pause longer; plan for up to a second. Established TCP connections survive a pause of that length. Zero packet loss is not guaranteed.

## Draining a node

```bash
cloudx host drain comp01 --dry-run     # print the plan, change nothing
cloudx host drain comp01               # disable the node and move its servers away; ALBs leave it too
cloudx host enable comp01              # after the maintenance
```

`drain` works as follows:

1. It disables the node (`disabled_reason` is `drain`), so the scheduler places nothing new on it. With `--dry-run` nothing is disabled.
2. It lists the servers on the node (it reads every page of the server list, 1000 servers per request) and moves them **one at a time**:
   - `ACTIVE` server: live migration, then it waits until the server is `ACTIVE` on another host. The server is skipped, with the reason, when one of its volumes is a local LV on the node being drained (that disk cannot be live-migrated away);
   - `SHUTOFF` server: cold migration. The server is defined on the new node but not started, so it stays off until someone starts it (before 2026-12-06 the build booted the guest there and powered it off about a minute later; evacuating a `SHUTOFF` server did the same);
   - any other status: skipped, with the reason.
3. It prints a table of what happened to each server and exits non-zero when any server was skipped or failed.

While it waits, a failed status read is retried: only after 3 failed reads in a row does the server count as `unknown`, and then the drain **stops** without starting the next migration (the first one may still be running) and says so; check the server with `cloudx server show` and run `drain` again. A read that compute-api answers with an error, such as 404 (the server was deleted meanwhile) or 401 (the token expired during a long drain), counts as a failed read too, so three of them in a row also stop the drain. A migrate request that gets no answer (a read timeout) stops the drain the same way, because the migration may have started. One case is not caught: when the connection drops after the request was sent, the CLI cannot tell that apart from a refused request, so it lists that server as failed and goes on with the next one; check it with `cloudx server show` before you rely on the result. Every exit after the node was disabled, also a failure to list the servers, prints the `cloudx host enable NODE` hint.

`--timeout SECONDS` (default 2400) is how long it waits for **each** migration before counting it as failed; it is not a limit for the whole run. The node is disabled first and **stays disabled**, also after failures. Run `cloudx host enable NODE` to put it back in service. Running `drain` again only handles the servers that are still on the node.

`--dry-run` prints the same plan and changes nothing. Its exit code predicts the real run: it is non-zero when at least one server would be skipped.

### Moving local volumes too

```bash
cloudx host drain comp01 --move-volumes --target comp02 --dry-run   # volumes, sizes and what would stay
cloudx host drain comp01 --move-volumes --target comp02
cloudx host drain comp01 --move-volumes --dry-run   # no --target: the enabled LVM node with the most free space
```

> Lab-tested 2026-12-04 with two LVM storage nodes and CirrOS guests: a root disk and data volumes (up to 20 GB) moved while
> the guest wrote to them, with identical checksums; drain there and back; stop, start and reboot afterwards; a compute worker
> restarted during a copy; a server deleted during a copy; a snapshot refused during a copy. Not tested: a worker restart at
> the moment of the switch, and two iSCSI sessions of one target on one node (needs a third storage node).

**A stopped server with its volumes.** `cloudx server migrate SERVER --host comp02 --move-volumes` (admin; `POST /servers/{id}/migrate {"host": "comp02", "move_volumes": true}`) cold-migrates a `SHUTOFF` server and copies its LVM volumes that are on its node (root and data) to `comp02`. Before anything changes, block-store says for each volume whether it can move: the answer lists `moving_volumes` and `staying_volumes` with the reason (multi-attach, replication, snapshots, a node that is not an LVM storage node). A block-store that does not answer gives 503 and nothing changes; a running server, no `--host` or the server's own node give 409 or 400. The source worker drops the domain, releases the volumes and asks block-store to copy each one to `comp02` (the detached path: the target node pulls it over iSCSI); the build on `comp02` waits while any of its volumes is `migrating` (at least 1 hour, more for large volumes: 120 s per GB plus 10 minutes), then maps each from its record and leaves the server `SHUTOFF`. A copy that fails leaves that volume on the old node with the reason in its `error_message`, and the server reaches it over iSCSI. The server is `MIGRATING` throughout. Upgrade `cloudx-compute-worker` on the target first: an older build does not wait for data volumes.

Without `--target` the drain picks the node itself, before it disables anything: among the compute nodes that are enabled and not forced down, the LVM storage nodes other than the drained one, the one with the most free space in its volume group. It prints its pick (`target: comp02 (78 GB free), ...`). When no node qualifies, or block-store does not say how much space is free, it changes nothing and asks for `--target`. A `--target` that is not an LVM storage node is refused the same way.

The free space comes from `GET /scheduler-stats/get_pools` on block-store (admin only, as in Cinder): each storage node's worker reports the size and the free space of its volume group (`vgs`), and block-store adds what it placed there (`allocated_capacity_gb`). A node that does not answer is listed with `error` and no capacity.

`comp02` must be a compute node and an LVM storage node (`BLOCK_STORE_LVM_HOSTS`), and the usual live migration prerequisites apply in both directions between the nodes. With the two flags the drain differs in these ways:

- An `ACTIVE` server of the node with local LVM volumes (the root disk included) has them copied to `comp02` while it runs, one at a time (`cloudx volume migrate VOL --backend lvm --node comp02` is the same step for one volume), and is then live-migrated to `comp02`.
- Every running server of the node goes to `comp02`, also one without local volumes. A `SHUTOFF` server with LVM volumes on the node (not multi-attach or replicated) is cold-migrated to `comp02` with them (`cloudx server migrate SERVER --host comp02 --move-volumes`, see below); they count against the target's free space, and the wait allows `--volume-timeout`. Other `SHUTOFF` servers are cold-migrated as before, to a node the scheduler picks. A volume that block-store refuses or whose copy fails stays on the node: the server is still moved, reaches it over iSCSI, and the drain names the volume and the reason.
- A running server on **another** node that uses a volume of the drained node has that volume copied to `comp02` too (`volumes moved`).
- A volume that does not move (the API refuses it, or the copy fails) leaves its server where it is. Volumes already copied stay on `comp02`; the server keeps running and reaches them over iSCSI, and running the drain again continues from there.
- **Detached LVM volumes** of the node (`available`, not multi-attach or replicated) are copied to the target too, after the servers (entries named `volume NAME` in the plan); they count against the target's free space like the others. A volume with snapshots is refused by block-store and reported as failed.
- **Not moved:** volumes of servers that are neither `ACTIVE` nor `SHUTOFF`, volumes of a node used by a stopped server on another node, attached encrypted multi-attach and replicated volumes, detached volumes with snapshots, NFS volumes, detached volumes that are not `available`. The drain lists what is still on the node and exits non-zero. A node with such volumes is not empty. An attached volume with snapshots moves, but its old volume and the snapshots stay on the node (`old-...`, listed too): emptying the node would lose them.
- `--volume-timeout SECONDS` (default 21600) is how long it waits for each copy (for a stopped server, for the whole migration). A copy still running after that is `unknown` and the drain stops.
- Each volume is copied whole over the network (a thin LV arrives as a thick one), so it needs its full size free on the target. The drain reads the target's free space once, before it starts, and goes through the servers in plan order: a server whose volumes no longer fit in what is left is skipped with the sizes in the reason (`does not fit: ... take 40 GB, 30 GB left of the 70 GB free on comp02`). When the free space cannot be read for a given `--target`, the drain says so and copies without the check; a full volume group then fails the copy cleanly. Volumes created on the target by others during the drain are not counted. The target's placement capacity (CPU, RAM) is not checked: a refused live migration after a successful copy leaves the server running where it was, with its disk on the target.
- New volumes can still be created on the drained node's volume group while the drain runs; disabling a compute node does not take it out of `BLOCK_STORE_LVM_HOSTS`.

A managed Kubernetes cluster that is deleted while one of its node VMs is `MIGRATING` waits for it: compute-api answers 409 for that VM, `cloudx-k8s-engine-worker` deletes the other VMs and tries the busy one again on its next pass, and removes the cluster once all are gone.

## Live migration over TLS

With `live_migration_tls = true` the worker opens the libvirt connection over libvirt's TLS listener (`qemu+tls://HOST/system`, TCP 16514) and asks libvirt to send the memory over TLS too: QEMU encrypts the stream on 49152-49215, and each side checks the other's certificate. Both ends use a certificate of the internal CA ([internal-tls.md](internal-tls.md)) made for this purpose. The ssh trust of prerequisite 1 is not needed then. TLS is off by default.

1. On the machine that holds the CA ([internal-tls.md](internal-tls.md), section 2), issue one certificate per compute node. Give the name or address the other nodes use for it (`live_migration_host`): libvirt and QEMU check the target's certificate against that name.

   ```bash
   cloudx-manage tls issue --dir ./cloudx-ca --name comp01 --ip 172.20.0.177 --libvirt
   ```

   This writes `comp01.libvirt.crt` and `comp01.libvirt.key`: a certificate for server and client use, with `OU=libvirt` in its subject.

2. Copy them to the node as `/etc/cloudx/tls/libvirt.crt` and `/etc/cloudx/tls/libvirt.key` (owner root, mode 0600 for the key), next to `/etc/cloudx/tls/ca.crt`.

3. On each compute node:

   ```bash
   sudo cloudx-manage tls libvirt enable
   ```

   It copies the files to where libvirtd and QEMU read them (`/etc/pki/CA/cacert.pem`, `/etc/pki/libvirt/`, `/etc/pki/qemu/`; QEMU's keys are `root:kvm` 0640). A file that was there before is kept as `NAME.cloudx-orig`. It adds two settings blocks between `# cloudx-tls begin` and `# cloudx-tls end`: `tls_allowed_dn_list` in `/etc/libvirt/libvirtd.conf` and `migrate_tls_x509_cert_dir` with `migrate_tls_x509_verify = 1` in `/etc/libvirt/qemu.conf`. Then it enables `libvirtd-tls.socket` and restarts libvirtd (running guests keep running). If nothing listens on 16514 afterwards, all of it is undone and the command fails. Running it again changes nothing, unless a file differs.

4. Check from each node that the others answer:

   ```bash
   sudo cloudx-manage tls check --host comp02 --port 16514 --kind libvirt --ca /etc/pki/CA/cacert.pem
   sudo virsh -c qemu+tls://comp02/system hostname
   ```

5. Set `live_migration_tls = true` in `/etc/cloudx/compute-worker/compute-worker.conf` on every compute node and restart `cloudx-compute-worker`. Until all nodes have the same value, a move between two nodes that differ is refused, and nothing changes: `live migration failed: comp01 migrates over TLS and comp02 without it; set live_migration_tls the same on both nodes`. Make the switch when no move is planned.

libvirtd lets in only clients with a certificate of that CA whose subject matches `O=CloudX,OU=libvirt,CN=*`. A node certificate made without `--libvirt` (the one nginx uses) is refused. libvirt compares the subject fields in the order the certificate has them; `virt-pki-query-dn /etc/pki/libvirt/clientcert.pem` prints them.

To renew, issue new certificates, copy them as in step 2 and run `tls libvirt enable` again. To turn TLS off, set `live_migration_tls = false` (or remove it) on every node, restart the workers, then run `sudo cloudx-manage tls libvirt disable` on each node: it removes the files it wrote (putting back the `.cloudx-orig` ones), the settings blocks and the folders it made, disables `libvirtd-tls.socket` and restarts libvirtd.

## Limits and failure handling

**A migration that fails before it completes.** When the preparation on the target, the disk mapping or the libvirt migration fails (or `live_migration_timeout` passes and the job is aborted), the worker first checks the source: it rolls the target back only when the domain still runs on the source and no migration call is left running. The rollback removes the taps it made on the target, logs out of iSCSI sessions it opened, removes the instance directory and stops a domain that libvirt may have created there. The server goes back to `ACTIVE` on the source host without an error state, and the placement claim goes back to the source. The reason is recorded in the instance actions of the server:

```bash
cloudx server show web-1                      # status ACTIVE, host unchanged
```

The reason is the message of the `live_migrate` entry of `GET /servers/{ref}/os-instance-actions` (there is no CLI command for it). Failures are also logged by `cloudx-compute-worker` on the source node.

**libvirt reported an error, but the guest had already moved.** libvirt can fail the call after the target has taken over the guest (the connection drops in the last step). When the domain is then gone from the source, the worker does not roll back: it finishes the migration as a success and the message starts with `migrated, but cleanup failed: libvirt reported an error after the guest had moved`.

**It is unclear where the guest runs.** When the migration call is still running 30 seconds after `abortJob`, the source domain cannot be looked up, it is there but not running (paused, for example), or it is gone from the source although libvirt was never asked to migrate it (it vanished before the migration call), rolling back could destroy the only running copy and reporting success would be a guess. The worker then changes nothing: no rollback, no report to compute-api (so the placement claim stays on the target), and the server stays `MIGRATING` with an `error_message` that starts with `live migration to NODE failed (...) and it is unclear where the guest runs`, logged at ERROR on the source. Lifecycle actions are refused while it is `MIGRATING`. Work out where the guest runs and settle it with the steps below.

**A migration that completed but was not cleaned up.** When the guest already runs on the target, but removing the old taps, the final port binding on the target, the iSCSI logout or the cleanup of the source directory failed, the action is reported as **success** with a message that starts with `migrated, but cleanup failed:` followed by the failed steps. The server is `ACTIVE` on the target. If the failed step was the final binding of the ports, the network of the guest may be down until an operator binds the ports on the target: on the target node check with `ovs-vsctl` that each tap of the guest (`virsh -c qemu:///system domiflist DOMAIN`) has `external_ids:iface-id` set (`ovs-vsctl get Interface TAP external_ids`), and read the worker log for the reason. If the worker's status update itself could not be sent, the message says `the status update failed`; compute-api then sets the host and `ACTIVE` itself from the report, as long as the server is still `MIGRATING`.

**The worker of the source node restarts during a migration.** libvirtd keeps running the migration job while the worker is gone. When the worker starts, for every `MIGRATING` server whose `host` is that node, that has an open `live_migrate` action and whose domain is `RUNNING` there (`recover_migrating_servers`, `services/compute_worker/app/main.py`):

- a migration job that is still running is aborted, and the worker waits up to 30 seconds for it to end;
- if the domain then runs there with no job, the server goes back to `ACTIVE` and the action is closed as an error (`the compute worker restarted during the live migration; the migration was aborted`), which puts the placement claim back on the source, and the multi-chassis options of its ports are removed;
- if the job does not stop, or the domain has left the node meanwhile, the server stays `MIGRATING` and the worker logs a warning that names it.

A server whose domain is not running on its `host` is left alone, and so is a `MIGRATING` server whose newest open move action (`migrate`, `evacuate` or `live_migrate`) is not a `live_migrate`: that is a cold migration (its `host` is already the target), which its build settles. A new `live_migrate`, `migrate` or `evacuate` request also closes any `live_migrate` action of the server that was left open (its report was lost); that action's message then starts with `superseded by a later ... request`. The target may keep the unbound taps and iSCSI sessions that the preparation made; they do no harm, and the next migration to that node replaces them (`ip link` / `iscsiadm -m session` show them).

### Settling a server that stays `MIGRATING`

**Before any step below, run on both nodes:**

```bash
sudo virsh -c qemu:///system domjobinfo DOMAIN     # "Job type: None" means no migration job is running
sudo virsh -c qemu:///system list                  # which node runs the guest
```

`DOMAIN` is `libvirt_domain_name` in `cloudx server show web-1`. While `domjobinfo` shows a job on either node, wait or abort it there (`sudo virsh -c qemu:///system domjobabort DOMAIN`) and look again. Never remove taps or sessions while a job runs.

The steps that settle the record use compute-api's internal finish call, the one the worker makes. Run it on the controller with the internal token (`internal_token` in the `[DEFAULT]` section of the CloudX configuration; do not paste it into notes or tickets). It changes only a server that is still `MIGRATING`. On the controllers of an HA install the port is held by HAProxy on the virtual IP, so use `http://VIP:8003` instead of `127.0.0.1:8003`:

```bash
curl -sS -X POST http://127.0.0.1:8003/internal/servers/SERVER_ID/actions/finish \
  -H "X-Internal-Token: $TOKEN" -H 'Content-Type: application/json' \
  -d '{"result": "error", "action": "live_migrate", "message": "settled by an operator: the guest runs on the source"}'
```

*The domain runs on the source (and nowhere else).* The migration did not happen. Send the call above with `"result": "error"`: the server becomes `ACTIVE` on its host and the placement claim goes back to the source. Restarting the worker on the source (`sudo systemctl restart cloudx-compute-worker`) does the same.

If compute-api logged that the claim could not be put back (`... its placement claim could not be put back on ...`), restore it by hand: the placement API has `POST /allocations` (admin), which replaces all allocations of a consumer. The body is the server id as `consumer_uuid`, its `project_id`, and `{"<source resource provider uuid>": {"resources": {"VCPU": N, "MEMORY_MB": M}}}`, where N and M are the vCPUs and the RAM in MB of the server's flavor (`cloudx server show web-1` names the flavor, `cloudx flavor show FLAVOR` gives `vcpus` and `ram_mb`). `cloudx placement provider-list` shows the provider uuids. Without it the capacity accounting for that server is wrong (the target is charged and the source is not) until the server is moved, resized or deleted.

*The domain is on the source but shut off, and nowhere else.* This is what is left when something destroyed the guest in the middle of the migration; on the lab, with 1.0.15, it was the `ha-watchdog` of an isolated source node (later versions leave a migrating domain alone). No copy of the guest runs. Send the call above with `"result": "error"`: the server becomes `ACTIVE` on its host and the compute worker's auto-recovery starts the shut-off domain within about a minute (it logs `[auto-recovery] ... attempting auto-restart`). Check afterwards that the disk of the guest is intact.

*The domain runs on the target.* The guest runs there, but its network may not be bound and the server record still says source. The placement claim is already on the target, which is right.

1. On the **source** node, and only there, remove the old taps, which still carry the `iface-id` of the port (two nodes with the same `iface-id` make `ovn-controller` fight over the port). **Run this only after `virsh domjobinfo DOMAIN` shows no job on both nodes and `virsh list` on the target shows the domain running**: on the target these commands would cut the network of the running guest. Take the tap names from the target's `virsh domiflist DOMAIN` (the names are the same on both nodes) or from `ovs-vsctl list-ports br-int` with the `tap-mini-` prefix:

   ```bash
   sudo ovs-vsctl --if-exists del-port TAP
   sudo ip link delete TAP
   ```

2. On the **target** node, for each tap of the domain (`sudo virsh -c qemu:///system domiflist DOMAIN`), set the four values that the worker sets when it binds a port. `LOGICAL_PORT` is `logical_port_name` of the port and `MAC` its `mac_address` (`cloudx port show PORT_ID`; the ports of the server are `port_id` and `extra_port_ids` in `cloudx server show web-1`), and `SERVER_ID` is the server id:

   ```bash
   sudo ovs-vsctl set Interface TAP external_ids:iface-id=LOGICAL_PORT
   sudo ovs-vsctl set Interface TAP external_ids:attached-mac=MAC
   sudo ovs-vsctl set Interface TAP external_ids:vm-id=SERVER_ID
   sudo ovs-vsctl set Interface TAP external_ids:iface-status=active
   ```

   (`network_manager.set_tap_binding`; if a tap is missing from `br-int`, add it first with `sudo ovs-vsctl --may-exist add-port br-int TAP`.)

3. Fix the server record with the finish call above, but `"result": "success"` and `"target_host": "TARGET"` in the body (TARGET is the compute node name of the target): the server becomes `ACTIVE` on the target and the claim stays there. Never send `"error"` for a guest that runs on the target: the server would become `ACTIVE` with the source as its host, and the target's reconciler would then destroy the moved guest.

4. Optional, on the **source** node only (the target uses the same path for the guest): the source still holds the instance directory of the server (`/var/lib/cloudx/compute/instances/SERVER_ID/`) and, for an LVM volume that the source reached over iSCSI, an iSCSI session. Remove them by hand once you are sure the guest runs on the target.

*In every case above*, the ports may still be bound on both nodes, because the worker leaves the multi-chassis options in place when it is unclear where the guest runs. Remove them once the server is settled. On a controller, for each port of the server (`LSP` is its `logical_port_name`):

```bash
sudo ovn-nbctl --if-exists remove Logical_Switch_Port LSP options requested-chassis
sudo ovn-nbctl --if-exists remove Logical_Switch_Port LSP options activation-strategy
```

On an HA install, add `--db=` with the addresses of `ovn_nb_db` in the networking configuration.

*The source node is dead.* Force it down (`PUT /os-services/NODE` with `{"forced_down": true}`) and evacuate the server (`POST /servers/{ref}/evacuate`, admin or the internal token): evacuate accepts a `MIGRATING` server once its source is forced down, and builds it again from its volumes on another node. **First check on the target of the live migration that the guest does not run there** (`virsh list`): if it does, the guest survived the move, and an evacuation would start a second copy on the same disks. Settle it with the steps for "the domain runs on the target" instead (skip step 1 and 4, the source is gone).

### Other limits

- No libvirt block migration (disks are copied as a separate step, see *Moving local volumes too*). Without `live_migration_tls` the memory stream on 49152-49215 is not encrypted (the ssh connection is). And `ha-api` never evacuates a `MIGRATING` server on its own (it records it as skipped, with the reason); that case is for an operator.
- `host drain` migrates one server at a time; a node with many large servers takes long.
- The worker's report names the `live_migrate` action it belongs to. compute-api records that action as soon as the server is `MIGRATING`, before it picks a target. A late report of an earlier migration of the same server, which arrives after a newer request has set the server `MIGRATING`, does not change the status or the placement claim of the newer migration. A request that is refused after that point (no valid host, a volume that is not `in-use`, ...) keeps its `live_migrate` action, closed as an error with the reason. The operator finish call above, which gives no action id, closes the newest open `live_migrate` action as before.
- Without `--move-volumes`, servers with a local LV on the drained node are left behind.
- A server on a routed network moves only to nodes that reach the segments of its ports ([routed provider networks](networking-rbac-scopes-segments.md#routed-provider-networks-subnets-bound-to-segments)). compute-api asks networking-api on every move; when it gets no answer, the move is refused (503). `host drain --move-volumes` asks before it copies anything and skips a server that could not follow its volumes to the target.

## Troubleshooting

```bash
sudo journalctl -u cloudx-compute-worker -n 200 --no-pager     # on the source and on the target
# can the source reach the target the way the worker does? (run on the source node)
sudo ssh -i /root/.ssh/cloudx_migration root@comp02 virsh -c qemu:///system list
sudo virsh -c qemu+ssh://root@comp02/system list               # the URI the worker uses
```

| Symptom | Likely cause |
|---|---|
| `live migration failed: ... Host key verification failed` or `Permission denied (publickey)` | The ssh trust is missing or the node name differs from the one in `known_hosts` and `config`. Run `cloudx-setup-migration-ssh` (or `scripts/setup-migration-ssh.sh` from a source checkout) again with the names used in `live_migration_host`. If the host key of a node changed (a reinstalled node), the script does not replace it, because it skips peers that are already in `known_hosts`: on each affected node run `sudo ssh-keygen -R NODE -f /root/.ssh/known_hosts` first, then the script. |
| `live migration failed: ... Connection refused` or a timeout on port 49152-49215 | The memory ports are blocked between the nodes. |
| `live migration failed: comp01 migrates over TLS and comp02 without it ...` | `live_migration_tls` differs between the two nodes. Give every node the same value and restart the workers. |
| `... Unable to read TLS confirmation: Input/output error` | The target's libvirtd refused the client certificate: it is from another CA, or it was made without `--libvirt`. The journal of libvirtd on the target says `Client's Distinguished Name is not on the list`. Compare `virt-pki-query-dn /etc/pki/libvirt/clientcert.pem` with `tls_allowed_dn_list`. |
| `... Connection refused` on port 16514 | `tls libvirt enable` was not run on the target, or the port is blocked. |
| The action's message has `multi-chassis handover not used (...)` | networking-api did not answer, or the node's Open vSwitch has no `external_ids:system-id`. The move worked with the old handover and a longer network pause. |
| The migration fails at once with an unknown method error | The target node still runs an older worker. Upgrade the compute nodes before compute-api; with an older worker on the source node the server can stay `MIGRATING` (restart that worker, see above). |
| `server ... cannot be live-migrated (needs ACTIVE)` | The server is not `ACTIVE`, or another migration is running. |
| `live migration failed: Secret not found: no secret with matching uuid ...` | The target's worker is older than the source's and does not send its `ceph_secret_uuid`, so the XML names the source's libvirt secret. Upgrade the target first. Until then give both nodes the same UUID: define the secret on the target with the source's UUID (`virsh secret-define`, same usage name `client.cloudx secret`), run `cloudx-setup-ceph-secret` there (it keeps the UUID and sets the key) and restart `cloudx-compute-worker`. |
| `... have the same iSCSI initiator name ...` | Two compute nodes share `/etc/iscsi/initiatorname.iscsi` (cloned from one template). Give one a new name (prerequisite 3). |
| `server is MIGRATING (a migration is in progress) ...` on start, stop, delete and so on | A migration runs. Wait for it to end; if it never does, see *Settling a server that stays `MIGRATING`*. |
| `drain` exits non-zero but every row says `skipped` | These servers have a local LV on the node (see *Moving local volumes too*), or are `PAUSED`, `SUSPENDED` and so on. Fix them one by one or accept that they stay. |

## What was run on a lab

Run on 2026-11-27 on the 8-node lab (three controllers, three Ceph nodes, compute nodes `comp01` and `comp02`; CirrOS `tiny` servers; the probe was a ping every 0.2 s plus an open ssh session from the host that carries the provider network). The packages were the builds of the branches that were merged afterwards, not the release files.

| What | Result |
|---|---|
| Root disk on Ceph RBD, `comp01` to `comp02` | Network pause 0.61 s (two pings lost), the ssh session and the guest uptime kept. |
| Root disk on LVM, LV local on the target | Pause 0.83 s. |
| Root disk on LVM, LV on the source (the target logs in over iSCSI) | Pause 0.63 s. |
| Server with an LVM and a Ceph data volume | The MD5 of a file written before the move was the same after it. |
| `cloudx host drain comp02`, two servers | 14 s; the node stays disabled until `cloudx host enable`. With four Ceph-root servers 28 s, and nothing was left on the source (no domain, tap or instance directory). |
| `cloudx host drain comp01` with eight servers, two of them `SHUTOFF`, one with a local LV | 2 min 44 s. The `SHUTOFF` servers were cold-migrated, the server with the local LV was listed as skipped and the command exited 1. `--dry-run` printed the same plan and changed nothing. |
| Migrate to the node the server is on | `409`. |
| QEMU ports 49152-49215 blocked on the target | Rolled back in about 9 s, the server `ACTIVE` on the source, no ping lost, the reason in `os-instance-actions`. |
| Source worker restarted in the middle of a migration (bandwidth capped at 10 Mbit/s) | The job was aborted and the server was `ACTIVE` on the source again about 6 s later. |
| Guest that rewrites about 70 MB/s of memory, bandwidth capped at 100 Mbit/s | With `live_migration_auto_converge = false` it stopped at `live_migration_timeout` (90 s in the test) and rolled back; with `true` it finished in about 50 s with a pause of 0.59 s. |
| `live_migration_host` set to an IPv6 address | Worked in both directions; the packet counters showed the memory stream on IPv6 only. |
| A k3s cluster (one master, two workers) | Master moved in 10 s with 1 of 144 API probes failed; both workers moved with none failed out of 140; all nodes `Ready`, the pods with no restart. `cloudx cluster delete` right after a migration removed the VMs in about 13 s. |

Run on 2026-12-21 on the 5-node lab (three controllers, `comp01` and `comp02`; OVN 24.03.8, libvirt 10.0, QEMU 8.2) with three CirrOS servers whose root disks were on LVM, Ceph RBD and NFS. The probe was a ping every 50 ms from a controller to each floating IP and from a fourth server to each fixed IP; the OVN Southbound binding of the port was read every 0.5 s.

| What | Result |
|---|---|
| Multi-chassis handover, 6 moves in both directions | 2-3 pings lost per move, longest gap 100-200 ms. The binding showed the source, then both nodes, then the target; no options were left on the port. |
| Old handover (`live_migration_multi_chassis = false`), 3 moves | 10-12 pings lost, longest gap 550-660 ms. |
| Target refuses the memory ports, multi-chassis on | Rolled back, no ping lost, the port bound on the source only and its options removed. |
| TLS on both nodes, 3 moves | All worked; 3-6 pings lost, longest gap 200-360 ms. The memory stream began with a TLS handshake, and QEMU's plain `QEVM` header did not appear in it (it did in a capture without TLS). |
| TLS on one node only, both directions | Refused with the message above; the server stayed `ACTIVE` on its node. |
| A certificate of the same CA without `OU=libvirt` | Refused by libvirtd. |
| `tls libvirt disable` | `libvirtd.conf` and `qemu.conf` byte for byte as before, 16514 closed, the folders it made removed; the guests ran on through the libvirtd restarts. |

A drain started from the dashboard (Hypervisors page, 2026-12-01) was run on a node with two servers: the server on Ceph was live-migrated to the other node and shown as `migrated`, the one with a local LVM volume was shown as `skipped` with its reason, the node stayed disabled, and the dialog's summary matched the real state. What the lab did not cover: more than two compute nodes and a locked server in a drain (traffic to a floating IP during a move was measured on 2026-12-21, above). The guest memory in the test was small; a large, busy guest needs `live_migration_timeout` and the bandwidth settings tuned for it.

## Dashboard

- The instance page has **Actions > Live migrate…** (running servers): the target node is chosen from the enabled nodes, or left to the scheduler.
- The **Hypervisors** page shows whether each node is enabled for scheduling, has **Disable** / **Enable**, and **Drain…**. The drain dialog does not move volumes (use the CLI for that). It shows
  the plan first (the same rules as `cloudx host drain`: running servers move live, stopped ones cold, a server with a local LVM volume on the
  node or in another state is skipped), disables the node, and moves the servers one at a time while the dialog stays open. The node stays
  disabled afterwards. Unlike the CLI, closing the dialog while it runs stops after the move in progress; run the drain again to continue.
