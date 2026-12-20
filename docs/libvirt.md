# Libvirt

The compute path is host libvirt, with `compute-worker` running as a systemd unit (`cloudx-compute-worker`, as root) on each compute node. The `cloudx-compute` package and `cloudx-setup-compute` set this up (see [deb-install.md](deb-install.md) section 4.2); on a checkout, `scripts/setup-compute-node.sh` does the same.

```bash
sudo scripts/prepare-host-libvirt.sh --create-br-int
sudo systemctl restart cloudx-compute-worker
```

Required host checks:

```bash
ls -l /dev/kvm
virsh -c qemu:///system list --all
qemu-img --version
cloud-localds --help
ovs-vsctl br-exists br-int
```

`compute-worker` runs directly on the host, not in a container, because tap devices must exist in the host network namespace used by libvirt/QEMU, and libvirt must open the same paths that appear in the domain XML. These paths are used by the worker and by libvirt:

```
/var/run/libvirt/libvirt-sock
/dev/kvm
/dev/net/tun
/var/run/openvswitch
/var/lib/cloudx/compute/instances
/var/lib/cloudx/compute/cache
/var/lib/cloudx/volumes
```

## Crash dumps

`cloudx server dump-create <server>` (`POST /servers/{ref}/trigger-crash-dump`, or "Trigger crash dump" in the dashboard) sends the guest a non-maskable interrupt, for a guest that hangs and no longer answers. The server must be `ACTIVE`, `PAUSED` or `RESCUE`; its status does not change, and the request is in the action log as `trigger-crash-dump`.

What happens next is up to the guest. Linux by default only logs the interrupt ("Uhhuh. NMI received for unknown reason") and runs on. To get a dump, set up the guest beforehand:

1. install and enable kdump (`linux-crashdump` on Ubuntu, `kexec-tools` on RHEL and its relatives), which reserves memory for the second kernel;
2. set `kernel.unknown_nmi_panic = 1` in `/etc/sysctl.d/`, so that the interrupt makes the kernel panic.

The dump is written inside the guest, usually under `/var/crash`.
