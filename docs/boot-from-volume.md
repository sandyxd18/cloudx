# Boot From Volume

The project now uses a volume-first architecture. Every VM boots from a root volume. There is no ephemeral root disk and no direct boot from an image.

Default flow:

```text
Image -> Root Volume -> VM
```

Example:

```bash
compute server create vm1 --image cirros --flavor tiny --network private-net
compute server show vm1
block-store volume show <root_volume_id>
```

When a server is created from an image, compute-api asks block-store to create a bootable volume from that image. Compute-worker then uses that volume's path as the libvirt boot disk.

Boot from an existing volume:

```bash
block-store volume create ubuntu-root --size 10 --image ubuntu
compute server create vm2 --boot-volume ubuntu-root --flavor small --network private-net
```

Boot-volume validation:

- `bootable=true`
- `status=available`

A volume restored from a backup is bootable when the backed-up volume was, and keeps the image it came from (backups keep both
since `block_store_0011`, 2026-12-17; run `cloudx-manage db sync`). Backups made before that restore as not bootable. Mark such
a volume by hand, as its project or an admin:

```bash
cloudx volume set-bootable restored-root          # os-set_bootable {"bootable": true}
cloudx volume set-bootable restored-root --off    # not bootable
```

The dashboard has the same switch in the Volumes actions (Mark bootable / Mark not bootable). The volume must be `available` or
`in-use`.

Delete policy:

```bash
compute server delete vm1                    # the root volume is deleted too
compute server delete vm1 --keep-root-volume # the root volume is kept
```
