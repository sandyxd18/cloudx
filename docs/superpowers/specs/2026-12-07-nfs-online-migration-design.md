# Online migration of NFS volumes

Date: 2026-12-07. Status: approved by Sandy on 2026-12-07 (item 3 of the online-migration gaps).

## Why

A volume of a running server moves between LVM and Ceph; an NFS volume is refused. NFS volumes are qcow2 files, while the
saved definition of a moved disk is always written as `raw`: allowing NFS without more would hand the guest the qcow2
file as a raw disk at its next start.

## Approaches

1. **qcow2 file as a blockCopy source and destination** (chosen): the same path as LVM and Ceph, the format follows the file.
2. Raw files on NFS for moved volumes: two formats on one backend; snapshots, extend and delete expect `.qcow2`.

## Design

- NFS <-> LVM and NFS <-> Ceph, root disks included. NFS -> NFS is refused. `--node` stays for an LVM target, also from NFS.
- block-store API: `nfs` as source and target; 409 when the NFS driver is off. Cold moves from or to NFS answer 409.
- block-store worker: makes the qcow2 file, refuses when a file of that name exists, deletes it on abort and the old one
  on finish. An NFS volume has no home node (`host` is null).
- compute-worker: an NFS destination is a qcow2 file disk in blockCopy and in the saved definition. A destination file
  that this node does not see (missing mount) fails the move before the copy.
- Throttle and cancel as for LVM. CLI: `--backend nfs`. Encrypted volumes and volumes with snapshots stay refused.
- The copy is full: the new file can grow to the size of the volume.

## Tests

Unit: each point above. Lab: root and data volume LVM -> NFS -> Ceph -> NFS -> LVM while the guest writes; hard reboot and
live migration on NFS; a cancel.
