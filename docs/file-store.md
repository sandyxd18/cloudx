# File Store (Manila-like, NFS)

NFS shares that VMs mount over the tenant network. It covers Manila's core features, not 1:1 (see the limits).

## Components

| Unit | Node | Purpose |
|---|---|---|
| `cloudx-file-store-api` | controller | API (port 8017): share networks, shares, access rules |
| `cloudx-file-store-worker` | storage (`file_store_host`) | one disk (thin LVM + ext4) per share, one NFS-Ganesha per share network in the netns `qfs-<id>` |

A share network is an OVN port on the tenant subnet. Its address becomes the mount target. On a [routed network](networking-rbac-scopes-segments.md#routed-provider-networks-subnets-bound-to-segments) the port takes its address from the segment that the file store node (`FILE_STORE_HOST`) reaches; a `subnet_id` of another segment, or a node that reaches none, is refused with networking-api's reason (409). VM traffic is not NATed, so per-VM ACLs apply. Ganesha is NFSv4 only, without rpcbind, on port 2049.

## Configuration (`/etc/cloudx/cloudx.conf`)

`file_store_api_url`, `file_store_host` (the same as the worker node's `node_name`), `file_store_mount_root`. On the worker node, `/etc/cloudx/file-store-worker/file-store-worker.conf` holds `file_store_api_url` pointing at the controller and `file_store_host`. The installer installs `nfs-ganesha` only on that node.

## Usage

Every command takes names or ids.

```
cloudx file-store network create sn --network <network>
cloudx file-store share create data --size 5 --network sn
cloudx file-store access add data 10.0.0.5 --level rw
cloudx file-store share extend data 10
# on the VM:
mount -t nfs4 -o vers=4.1 <ip>:/<share-id> /mnt
```

Without an access rule, nobody can mount. Addresses/CIDRs wider than /8 are rejected (`0.0.0.0/0` is not possible). Root is always squashed. A share has at most 100 rules.

### Who reaches the address

The port of a share network has a security group of its own, `fs-<port id>`. It lets in TCP 2049 from the addresses in the access rules of its shares, and nothing else. CloudX keeps it: it shows in the list of security groups, and changing it answers 409. A VM therefore needs an access rule and nothing more. The security group of the VM itself still has to let its traffic out (the `default` group does).

A share network from before 2.0 had its port in the `default` group. The first round of the worker after the upgrade gives the port the new group in place of `default`; other groups that somebody added to the port stay.

### Snapshots

```
cloudx file-store snapshot create data monday
cloudx file-store share create copy --snapshot monday --network sn    # a new share with those files
cloudx file-store share revert data monday                            # the share itself, as it was
cloudx file-store snapshot delete monday
```

- A snapshot is taken while the share is in use. It holds the files as they were on the server at that moment; what a client has written but not yet sent is not in it, so run `sync` on the client first when that matters.
- `revert` throws away everything written since the snapshot, and gives the share the size it had then. The clients wait for some seconds (their packets are held back meanwhile) and go on without mounting again; so do their other mounts from the same share network. A program that has a file open that is not in the snapshot gets `Stale file handle` for that file. The snapshot stays and can be used again.
- A share from a snapshot is a full copy. It is as large as the snapshot or larger, on a share network of the same node, and it needs nothing of the snapshot once it is `available`. The copy reads the blocks in use, so it takes as long as copying the files; other shares are not held up.
- A share with snapshots cannot be deleted; delete them first.
- The first write to a block after a snapshot makes a copy of the block, so writing over old files is slower until that has happened. New files are not affected.

### Smaller

`cloudx file-store share shrink data 2` checks the file system, makes it smaller, and cuts the disk. The clients wait meanwhile: seconds for a small share, longer for one with many files. When the files do not fit, the share stays as it was and says so in `status_reason`.

### Quotas

| Key | Default | Counts |
|---|---|---|
| `max_shares` | 10 | shares |
| `max_share_gb` | 500 | the size of the shares and of their snapshots; a snapshot counts as large as its share was |
| `max_share_snapshots` | 20 | snapshots |

`cloudx auth project quota set <project> max_share_gb=1000`; a domain can have the same limits. A project that is over a limit keeps what it has and cannot add.

## Disks

Each share has a thin pool of its own in the volume group (`fsp-<share>`), as large as the share and all its snapshots together. So a snapshot can never run out of room, and neither can the share because of one. The room is taken when the snapshot is made: without enough of it in the volume group, the snapshot is an `error` and the share goes on.

A pool cannot be made smaller. What a smaller share or a deleted snapshot frees is used by the next snapshots of that share, and goes back to the volume group when the share is deleted.

A share made before 2.0 is not in a pool. It works as it did, and is moved into one with its first snapshot, while it is in use. Its old disk stays as the base of the new one (`fsx-<share>`), so such a share takes its size once more.

The disks are mounted on the node with `nosuid,nodev,noexec`.

## When something fails

- Every share, snapshot and share network has a `status_reason`. What is in `error` is tried again every round (5 seconds) and becomes `available` or `active` by itself once it works. A snapshot is the exception: it is not made later, because it would be of another moment. Delete it and make a new one.
- A share is `available` once Ganesha exports it, not when its disk is made.
- A change that cannot be made is given up, and the share stays `available` as it was, with the reason in `status_reason`: no room to grow, files that do not fit, a revert that failed. The size goes back to what it is.
- A share whose disk is not on the node is an `error`. It is never replaced by an empty one.
- A file system with errors that `e2fsck -p` does not repair is not served. An operator repairs it with `e2fsck` on `/dev/<volume group>/fs-<share-id>`; the next round goes on.
- Each share keeps the export number it got (`export_id`), and a number is not used again on that share network. NFS clients identify a mounted share by it.
- When the disks of the node cannot be listed, or the volume group is not there, the worker changes nothing in that round. The reason is in `journalctl -u cloudx-file-store-worker`; what Ganesha said is in `/var/lib/cloudx/fs-state/<share-network-id>/ganesha.log` (started again at 20 MB, with one older file).
- When networking-api does not take a change of the access rules, Ganesha still applies the rule, and the share network says that the rules are not all in force until it does.

Events: `share.create`, `share.update`, `share.error`, `share.delete` ([telemetry-billing-events.md](telemetry-billing-events.md)). Policy: 21 actions `file-store:*` ([policy.md](policy.md#file-store)).

## Proven in the lab

With a client that writes several times a second, one file open all the time (2026-12-25): the upgrade from 1.0.38, two snapshots, a copy, growing from 1 to 3 GB, shrinking to 1 GB and going back to a snapshot gave no error; the longest pause was 3.2 seconds with 100 MB of files. A client without an access rule does not reach port 2049; the rule alone is enough to mount. NFS-Ganesha killed: back within a round.

Ganesha listens on the port IP inside the netns without rpcbind; a VM on a compute node mounts and writes with its real IP; a VM without a rule is rejected; deleting the rule empties Clients; extending from 1 to 2 GB while mounted works; deleting the share and the share network cleans up the LV, mount, netns, OVS port and OVN port.

## Limits

No SMB/CIFS, replication, NFSv3 or Kerberos. One worker node. Snapshots are not billed; only the size of the shares is. The share root is mode 0777 (access is controlled by the IP ACL and Root_Squash). Restarting the worker does not cut NFS (`KillMode=process`), but restarting Ganesha triggers a 10-second grace period. Details: `docs/releases/v0.8.5.md`.
