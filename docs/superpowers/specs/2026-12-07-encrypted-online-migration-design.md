# Online migration of encrypted volumes

Date: 2026-12-07. Status: approved by Sandy on 2026-12-07 (item 4 of the online-migration gaps), after a lab spike.

## Why

An encrypted data volume of a running server cannot move. The spike (QEMU 8.2, libvirt 10) showed that blockCopy between
two LUKS containers works when the guest sees exactly the same size on both, and only then. On LVM the guest sees the size
minus the LUKS header (2 MiB); on Ceph and NFS it sees the full size.

## Approaches

1. **A LUKS destination of the guest's exact size** (chosen): the source's size is read from the running guest. For LVM the
   header's length is set with `cryptsetup --align-payload`, on an LV a few MiB bigger when needed.
2. Copy the container's bytes below the LUKS layer: libvirt mirrors the guest-visible disk, so this needs the guest stopped.
3. A bigger LV limited with a libvirt storage slice: every later attach would have to repeat the slice.

## Design

- Encrypted data volumes move between LVM, Ceph and NFS, and to the LVM of another node. The key stays the same.
- block-store worker: asks the compute worker for the guest-visible size (`guest_disk_size`), then makes the volume. An older
  compute worker does not answer, so it can never copy an encrypted disk into a plain one.
- compute-worker: `<encryption>` in the copy's destination and in the saved definition, also after a restart. A copy of an
  encrypted disk to a destination without encryption is refused before it starts.
- An LV bigger than the volume's size is kept by clones, restores and cold node moves.
- `cryptsetup-bin` is recommended by the storage package and installed by `cloudx-setup-storage`. No passphrase in messages, journal, logs or arguments.
- Volumes with snapshots stay refused. Cold moves are unchanged.

## Tests

Unit: each point. Lab: all directions while the guest writes, stop/start, live migration, cancel, extend after a move,
clone of a moved volume, unreadable bytes on the storage.
