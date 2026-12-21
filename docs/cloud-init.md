# Cloud-Init

The lab uses NoCloud/config-drive first. Metadata HTTP at `169.254.169.254` is planned for a later phase.

Per instance:

```text
/var/lib/cloudx/compute/instances/<server_id>/seed.iso      (or seed.vfat)
/var/lib/cloudx/compute/instances/<server_id>/cloud-init/meta-data
/var/lib/cloudx/compute/instances/<server_id>/cloud-init/user-data
/var/lib/cloudx/compute/instances/<server_id>/cloud-init/network-config
```

`meta-data` includes `instance-id`, `local-hostname` and `launch-index` (the number of the server within its create request).

The drive has the label `cidata`. By default it is an ISO9660 image on a CD-ROM. With `config_drive_format = vfat` in `/etc/cloudx/compute-worker/compute-worker.conf` a new server built on that node gets a vfat image on a small read-only virtio disk (`/dev/vda` in the guest) instead, for images that cannot read a CD-ROM. The node needs `mkfs.vfat` (`dosfstools`) and `mcopy` (`mtools`). A server keeps the format it was built with: rebuild, rescue and every migration make the same kind again, also on a node with the other setting, so nodes may differ and changing the setting does not touch existing servers.

`user-data` includes:

- hostname through metadata
- optional SSH authorized key, given to the image's own default user (`ubuntu` on an Ubuntu image, `cirros` on CirrOS): the default `user-data` lists `users: [default]`, so it does not replace that user. Releases up to 1.0.2 created a user `cirros` instead, and an Ubuntu image had no `ubuntu` user
- `ssh_pwauth: false`
- root disable hint
- growpart/rootfs resize hints
- `package_update: false`

`network-config` uses the fixed IP, CIDR, gateway, and DNS from networking-api when available. If no fixed IP exists, it falls back to DHCP.

A server created on several networks (`networks` in the create request) has one port, and so one NIC, per network. The first network's port is `eth0` and carries the default route; the others are `eth1`, `eth2`, ... in the order given. Each NIC is matched by its MAC address and gets the addresses networking-api allocated, as static configuration, with no default route of its own so that it cannot compete with `eth0`'s; a port with no address asks DHCP. The extra NICs are plugged when the server is built, also when it is evacuated to another host, and their taps are removed when it is deleted. A port attached later with `cloudx server port add` is hot-plugged and is not in `network-config`: configure it inside the guest.
