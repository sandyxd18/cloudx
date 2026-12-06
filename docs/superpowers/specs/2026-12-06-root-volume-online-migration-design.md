# Online migration of a root volume between LVM and Ceph

Date: 2026-12-06. Status: approved by Sandy on 2026-12-06, built on branch `feat/root-volume-online-migrate`.

## Why

`cloudx volume migrate --backend ceph|lvm` moves an attached data volume while its server runs, and `--node` moves an
attached LVM volume, root disks included, to another storage node. The root volume between LVM and Ceph is refused, so a
server cannot be moved onto Ceph (live migration without a disk copy) or off it without being rebuilt.

## Approaches

1. **The online path that exists** (chosen): libvirt `blockCopy` of `sda`, pivot, the saved definition and the server's
   `disk_path` follow. The node move of #186 already does this for a root disk; the copy to an RBD image is lab-tested for
   data volumes; the domain boots by `<os><boot dev='hd'/>`, not by an attribute of the disk element.
2. Stop the server, move the volume cold, start it: an outage, and cold moves of root volumes do not exist either.
3. Server snapshot to an image, rebuild on the other backend: loses what is on the disk since the image.

## Design

- **block-store:** `os-migrate_volume` with a backend change accepts the root volume of an `ACTIVE` server and any
  bootable volume. The other refusals stay (encrypted, snapshots, multi-attach, replication, NFS, same backend, server not
  `ACTIVE`, locked for a member).
- **LVM target node:** the server's own compute node when it is an LVM storage node (`BLOCK_STORE_LVM_HOSTS`, short names
  compared), else the least allocated one, as before. This applies to data volumes too. An admin may name the node with
  `--node`, now also for a Ceph volume going to LVM.
- **compute-api:** rebuild, rescue, resize, shelve, cold migrate and live migrate answer 409 while the server's root
  volume is `migrating` (also covers the node moves of #186).
- The volume type is not changed by a move (as for data volumes); retype changes it.

## Tests

Unit: root and bootable volumes accepted for a backend change, the other refusals kept; node choice (own node, fallback,
admin `--node` from Ceph); compute's 409 for each guarded action while the root volume is `migrating`.
Lab: a CirrOS root LVM -> Ceph and back while the guest writes, data checked by checksum; reboot; live migration with the
root on Ceph; a guarded action refused during the copy.
