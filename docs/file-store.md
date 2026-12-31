# File Store (Manila-like, NFS and SMB)

NFS and SMB shares that VMs mount over the tenant network. It covers Manila's core features, not 1:1 (see the limits).

## Components

| Unit | Node | Purpose |
|---|---|---|
| `cloudx-file-store-api` | controller | API (port 8017): share networks, shares, access rules |
| `cloudx-file-store-worker` | every file store node, one or more | one disk (ext4 on thin LVM or in Ceph) per share, one server per share network in the netns `qfs-<id>`: NFS-Ganesha for NFS, Samba for SMB |

A share network is an OVN port on the tenant subnet. Its address becomes the mount target. On a [routed network](networking-rbac-scopes-segments.md#routed-provider-networks-subnets-bound-to-segments) the port takes its address from the segment that its file store node reaches, and it is placed on a node that reaches one; a `subnet_id` of another segment, or when no node reaches the network, is refused with networking-api's reason (409). VM traffic is not NATed, so per-VM ACLs apply. Ganesha is NFSv4 only, without rpcbind, on port 2049; Samba is SMB 3 only, on port 445.

## Configuration

On each file store node, `/etc/cloudx/file-store-worker/file-store-worker.conf`:

| Key | Default | Meaning |
|---|---|---|
| `file_store_host` | - | the name of this node, the same as its `node_name` |
| `file_store_types` | `lvm` | what it can hold: `lvm`, `ceph`, or `lvm,ceph` |
| `file_store_mount_root` | `/var/lib/cloudx/fs` | where it mounts the disks |
| `file_store_ceph_pool` | `ceph_pool`, else `volumes` | the pool of the images |
| `ceph_user`, `ceph_conf`, `ceph_keyring` | -, `/etc/ceph/ceph.conf`, - | as for the block store; the lab uses `ceph_user = cloudx` |

The node needs `nfs-ganesha` and `nfs-ganesha-vfs`, with `sudo systemctl disable --now nfs-ganesha`. With `lvm` it needs the volume group; with `ceph`, the package `ceph-common`, `/etc/ceph/ceph.conf` and a keyring. The Ceph user needs `profile rbd` for the monitors and for the pool, which the `client.cloudx` of the [Ceph tutorial](tutorials/ceph.md) has.

For SMB the node also needs the package `samba`, with its own services off, because they would take port 445 on every address:

```
sudo apt-get install --no-install-recommends samba
sudo systemctl mask --now smbd nmbd winbind samba-ad-dc
sudo systemctl restart cloudx-file-store-worker
```

A worker that finds `smbd` says that its node can do SMB, and `cloudx file-store node list` shows it. Share networks for SMB only go to such nodes, so for `ceph` install it on at least two.

On the controllers, in `/etc/cloudx/cloudx.conf`:

| Key | Default | Meaning |
|---|---|---|
| `file_store_default_type` | `lvm` | the type of a share network that names none |
| `file_store_host` | - | the node of new share networks until the first worker has reported; not needed otherwise |

## Types and nodes

| Type | Disks | When its node is down |
|---|---|---|
| `lvm` | in the volume group of one node | its shares are in `error` until that node is back |
| `ceph` | images in Ceph | its shares go on on another node |

```
cloudx file-store type list
cloudx file-store network create sn --network <network> --type ceph
cloudx file-store node list                      # admin
cloudx file-store network move sn --host comp02  # admin, type ceph
cloudx file-store node disable comp01            # admin: nothing new comes here
```

A share network has one type and one node, and all its shares are there. A new one goes to a node that is up, enabled and not being drained: for `lvm` the one with the most room, for `ceph` the one with the fewest share networks.

### When a node is down (`ceph`)

Workers say every 5 seconds that they are alive. When one was silent for 60 seconds, its share networks of `ceph` go to other nodes with the same address and the same MAC. Before the new node opens a disk, it has Ceph cut off whoever has it open (`ceph osd blocklist`, for a year), so two nodes never write to one disk, also when the old one is alive and only cannot reach the controllers. What is cut off is that one opening of the disk, not the node: do not remove these entries by hand while the old node may still have the disk open. A node that comes back finds that the share network is not its own, and closes what it still has.

The clients wait and go on without mounting again. Locks on files stay: NFS-Ganesha writes down its clients on an image of its own (`fsr-<share network>`) that moves along, and it has the same name for its clients on every node. In the lab it took 83 seconds from the power-off until the next write, and 57 seconds when the node itself was back after a quick reboot.

Nothing moves when nobody was heard, for one because the controllers were away: another node has to be heard for a full minute without a break before one that is silent counts as dead.

What a program was told is written stays written. A file that was created, renamed or deleted in the last 5 seconds before the crash, without a write that was synced after it, can be as it was before: ext4 writes that down every 5 seconds. That is the same for `lvm` after a crash of its node.

### Before maintenance

`cloudx file-store network move` moves one share network, and `cloudx host drain` moves all of `ceph` off a node that is a compute node too. The old node closes the disks first, so nothing is cut off. When it does not do that within a minute, for example because a long copy goes on, the new node takes over as after a crash. The clients wait for 10 to 30 seconds. `cloudx host drain` does not wait for them: turn the node off when `cloudx file-store node list` shows no share networks on it.

Share networks of `lvm` cannot move. Their shares wait while the node restarts. In the lab (2026-12-25) a reboot of the node held a client up for 49 seconds, and a `cloudx host drain` with `ceph` for 18; neither gave an error.

## Usage

Every command takes names or ids. The dashboard has the same under Storage, File Store, with the mount commands of each share ready to copy.

```
cloudx file-store network create sn --network <network>
cloudx file-store share create data --size 5 --network sn
cloudx file-store access add data 10.0.0.5 --level rw
cloudx file-store share extend data 10
# on the VM:
mount -t nfs4 -o vers=4.1 <ip>:/<share-id> /mnt
```

Without an access rule, nobody can mount. Addresses/CIDRs wider than /8 are rejected (`0.0.0.0/0` is not possible). Root is always squashed. A share has at most 100 rules.

When several rules fit an address, the narrowest one counts: with `10.0.0.0/24` for `rw` and `10.0.0.5` for `ro`, 10.0.0.5 only reads.

### SMB

For Windows, and for Linux where a password is wanted besides the address:

```
cloudx file-store network create office --network <network> --protocol smb   # shows the name and the password, once
cloudx file-store share create data --size 5 --network office
cloudx file-store access add data 10.0.0.5 --level rw
cloudx file-store network password office                                    # a new password
```

On the VM, with the package `cifs-utils` on Linux:

```
sudo mount -t cifs -o vers=3.1.1,username=<name> //<ip>/<share-id> /mnt
net use Z: \\<ip>\<share-id> /user:<name> *
```

- The protocol belongs to the share network and all its shares have it. It cannot be changed later.
- The name and the password are for all shares of the share network. CloudX keeps only the hash that Samba needs, so a lost password cannot be shown again; make a new one. That cuts off every client that is connected with the old one.
- A client needs both: the password, and an access rule for its address. An address with a `ro` rule mounts the share under the name `<share-id>-ro`, and is refused under the plain name; one with `rw` can use both names. `cloudx file-store share show` gives both.
- Everything is encrypted, also when the client does not ask for it. Clients older than SMB 3 (Windows 7, for one) cannot connect.
- All files belong to nobody, whoever wrote them: there are no users and no rights per file. Linux shows the owner and the mode that the mount options `uid`, `gid`, `file_mode` and `dir_mode` give.
- A share network takes 256 clients at the same time.

Snapshots, sizes, types and moves are the same as for NFS, with one difference. Samba does not remember its clients when it starts again, for one after a move, after its node went down or after going back to a snapshot. The clients connect again by themselves and open their files again, but another client can take a lock in between, and a program can get an error once. In the lab (type `ceph`, Linux client with the mount option `hard`), a power-off of the node took 105 seconds until the next write and gave no error; a planned move took 8 seconds, and one write got `Resource temporarily unavailable`. What a program wrote and did not sync may be missing after a power-off.

### Who reaches the address

The port of a share network has a security group of its own, `fs-<port id>`. It lets in TCP 2049 (NFS) or 445 (SMB) from the addresses in the access rules of its shares, and nothing else. CloudX keeps it: it shows in the list of security groups, and changing it answers 409. A VM therefore needs an access rule and nothing more. The security group of the VM itself still has to let its traffic out (the `default` group does).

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
- A share from a snapshot is a full copy. It is as large as the snapshot or larger, on a share network of the same type and for `lvm` also of the same node, and it needs nothing of the snapshot once it is `available`. The copy reads the blocks in use, so it takes as long as copying the files; other shares are not held up.
- A share with snapshots cannot be deleted; delete them first.
- The first write to a block after a snapshot makes a copy of the block, so writing over old files is slower until that has happened. New files are not affected.

### Smaller

`cloudx file-store share shrink data 2` checks the file system, makes it smaller, and cuts the disk. The clients wait meanwhile: seconds for a small share, longer for one with many files. A file that is open stays open, but a lock on it is lost: the program that held it gets `Input/output error` for that file and has to open it again. Growing, copying and snapshots keep locks. When the files do not fit, the share stays as it was and says so in `status_reason`.

### Quotas

| Key | Default | Counts |
|---|---|---|
| `max_shares` | 10 | shares |
| `max_share_gb` | 500 | the size of the shares and of their snapshots; a snapshot counts as large as its share was |
| `max_share_snapshots` | 20 | snapshots |

`cloudx auth project quota set <project> max_share_gb=1000`; a domain can have the same limits. A project that is over a limit keeps what it has and cannot add.

## Disks

### lvm

Each share has a thin pool of its own in the volume group (`fsp-<share>`), as large as the share and all its snapshots together. So a snapshot can never run out of room, and neither can the share because of one. The room is taken when the snapshot is made: without enough of it in the volume group, the snapshot is an `error` and the share goes on.

A pool cannot be made smaller. What a smaller share or a deleted snapshot frees is used by the next snapshots of that share, and goes back to the volume group when the share is deleted.

A share made before 2.0 is not in a pool. It works as it did, and is moved into one with its first snapshot, while it is in use. Its old disk stays as the base of the new one (`fsx-<share>`), so such a share takes its size once more.

### ceph

Each share is an RBD image `fs-<share>`, and its snapshots are snapshots of that image. Images take the room that is written, so nothing is set aside for snapshots, and a cluster that is full stops the writes of all its shares. Going back to a snapshot reads and writes the whole image, so it takes longer the larger the share is.

Each image is mapped by a Ceph client of its own (`noshare`), so cutting one off cuts nothing else off.

The disks of both types are mounted on the node with `nosuid,nodev,noexec`.

## When something fails

- Every share, snapshot and share network has a `status_reason`. What is in `error` is tried again every round (5 seconds) and becomes `available` or `active` by itself once it works. A snapshot is the exception: it is not made later, because it would be of another moment. Delete it and make a new one.
- A share is `available` once its server offers it, not when its disk is made.
- A change that cannot be made is given up, and the share stays `available` as it was, with the reason in `status_reason`: no room to grow, files that do not fit, a revert that failed. The size goes back to what it is.
- A share whose disk is not on the node is an `error`. It is never replaced by an empty one.
- A file system with errors that `e2fsck -p` does not repair is not served. An operator repairs it with `e2fsck` on `/dev/<volume group>/fs-<share-id>`, or on the image `fs-<share-id>` after `rbd map` on the node of its share network; the next round goes on.
- Each share keeps the export number it got (`export_id`), and a number is not used again on that share network. NFS clients identify a mounted share by it.
- A share network whose node does not answer says so, and so do its shares, when it cannot go to another node: it is of the type `lvm`, or no other node can take it. That ends by itself when the node is back or another one can.
- A file system in Ceph that gave up, because Ceph was away for too long, is opened again by itself; its clients wait.
- When the disks of the node cannot be listed, or the volume group is not there, the worker changes nothing in that round. The reason is in `journalctl -u cloudx-file-store-worker`; what Ganesha said is in `/var/lib/cloudx/fs-state/<share-network-id>/ganesha.log` (started again at 20 MB, with one older file), and what Samba said is below `smb/` in the same directory.
- When networking-api does not take a change of the access rules, Ganesha still applies the rule, and the share network says that the rules are not all in force until it does.

Events: `share.create`, `share.update`, `share.error`, `share.delete`, `share_network.move` ([telemetry-billing-events.md](telemetry-billing-events.md)). Policy: 26 actions `file-store:*` ([policy.md](policy.md#file-store)); moving, and what concerns the nodes, is for admins.

## Proven in the lab

With a client that writes several times a second, one file open all the time (2026-12-25): the upgrade from 1.0.38, two snapshots, a copy, growing from 1 to 3 GB, shrinking to 1 GB and going back to a snapshot gave no error; the longest pause was 3.2 seconds with 100 MB of files. A client without an access rule does not reach port 2049; the rule alone is enough to mount. NFS-Ganesha killed: back within a round.

Ganesha listens on the port IP inside the netns without rpcbind; a VM on a compute node mounts and writes with its real IP; a VM without a rule is rejected; deleting the rule empties Clients; extending from 1 to 2 GB while mounted works; deleting the share and the share network cleans up the LV, mount, netns, OVS port and OVN port.

SMB (2026-12-25, a Linux client): a wrong password is refused; the connection is SMB 3.1.1 with AES-128-GCM without the client asking for it; the name with `-ro` refuses writes; going back to a snapshot while the client writes gave no error, with a pause of 2.3 seconds; the same for growing and going back on `lvm`. Windows was not tested, because the lab has none.

## Limits

No replication, NFSv3 or Kerberos, and no users, Active Directory or rights per file for SMB. Snapshots are not billed; only the size of the shares is. The share root is mode 0777 (access is controlled by the IP ACL and Root_Squash). Restarting the worker does not cut NFS (`KillMode=process`), but restarting Ganesha makes new files wait until every client has its locks back: 10 seconds as a rule, 90 at most. Details: `docs/releases/v0.8.5.md`.
