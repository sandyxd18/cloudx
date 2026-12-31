# Future work

What CloudX does not have after 2.0.0, why, and where the work would start. Nothing on this page is promised or has a
date. It exists so that somebody who wants to build one of these does not have to find out first what is missing.

Most of the list waits for hardware. The lab where CloudX is tested is made of virtual machines and small PCs without
management controllers, graphics cards, SR-IOV network cards or Fibre Channel. Code that nobody can run against the real
thing is not merged as finished, so these parts were left out on purpose.

**If you have the hardware, you are the person this page is written for.** Open an issue that says which part, what
hardware you have, and whether you can run tests on it more than once. Then follow [development.md](development.md):
a short design, agreement, code with tests, a run on the hardware.

## Services and features that need hardware

The first three were on the plan of 2.0.0 and were left out because of the hardware. The others were never planned; they
are here because they need hardware too and users of other clouds will look for them.

| Part | Counterpart in OpenStack | Hardware needed | On the 2.0.0 plan |
|---|---|---|---|
| [Bare-metal servers](#bare-metal-servers) | Ironic | Servers with IPMI or Redfish, a network they boot from | Left out |
| [Fencing by power control](#fencing-by-power-control) | Masakari with Pacemaker and STONITH | Nodes with IPMI or Redfish | Left out |
| [Fibre Channel volumes](#fibre-channel-volumes) | Cinder FC drivers | HBAs, a switch or direct cable, a disk array | Left out |
| [Graphics cards and other PCI devices](#graphics-cards-and-other-pci-devices) | Cyborg, Nova PCI passthrough and vGPU | GPU, FPGA or another PCI card, IOMMU on the node | No |
| [Fast networking](#fast-networking) | Neutron SR-IOV and DPDK, hardware offload | Network cards with SR-IOV or switchdev | No |
| [CPU pinning, NUMA and huge pages](#cpu-pinning-numa-and-huge-pages) | Nova NUMA topology | A node with two or more NUMA cells, to test the placement | No |
| [Hardware security module](#hardware-security-module) | Barbican PKCS#11 and KMIP | An HSM (SoftHSM is enough to start) | No |
| [Encrypted memory](#encrypted-memory) | Nova SEV | AMD EPYC with SEV, or Intel with TDX | No |
| [Arm nodes](#arm-nodes) | arm64 images and hosts | An arm64 server with KVM | No |

### Bare-metal servers

A user asks for a server and gets a whole machine instead of a VM.

- **What is there:** nothing. `docs/feature-comparison.md` lists it as not implemented.
- **What it takes:** a service that keeps the list of machines, their power control and their state (enrolled, checked,
  free, in use, being wiped); drivers for Redfish and IPMI; DHCP, TFTP or HTTP boot on a network of its own; a small
  system that is started over the network to write an image, report the hardware and wipe the disks.
- **Where it joins:** a new service like the others (`services/baremetal`, `services/baremetal_worker`); custom resource
  classes in `placement-api` for the kinds of machines; `compute-api` for a flavor that asks for one, so that
  `cloudx server create` stays the same for users.
- **Hard parts:** the network. A VM gets its address and its security group from OVN on its compute node; a machine is
  behind a physical switch, so either the switch is configured too, or bare metal stays on provider networks without
  security groups. The second is the smaller first step. Wiping the disks between two projects is a security
  requirement and cannot be left for later.
- **To try without hardware:** sushy-tools and VirtualBMC give VMs a Redfish or IPMI address. That is good for the tests
  of the drivers, and not a proof that it works with a real controller.

### Fencing by power control

High availability moves the servers of a dead node to another one. It has to be sure that the dead node writes to no disk
any more. Today it cuts the node off from the storage, and a watchdog on the node stops its own guests; see
[ha.md](ha.md). Neither turns off a node that hangs in between.

- **What is there:** the point where the fence happens (`services/ha/app/recovery.py`), segments, a retry, and
  `cloudx ha notify HOST --source NAME`, with which a script of your own that has already turned the node off can start
  the recovery.
- **What it takes:** for each host the address of its controller and a user whose password is in `key-manager`; a driver
  that turns the node off, asks until it is really off, and says so; the order "power off, then cut off the disks, then
  move". The recovery waits when the controller does not answer: no answer is not "off".
- **Hard parts:** a controller that shares the power supply or the network with its node is silent when the node is
  dead, which is the case where it is needed. The storage fence stays as the second way.
- This is the smallest of the three from the plan and a good first one. A power driver written for this can be used by
  bare metal, and the same controllers give temperature and power readings for `telemetry-api`.

### Fibre Channel volumes

- **What is there:** `lvm` (over iSCSI between nodes), `ceph` and `nfs`. A backend is a module in
  `services/block_store_worker/app/drivers/` with functions such as `create`, `delete`, `extend`, `snapshot`, `clone` and
  `restore`.
- **What it takes:** a driver for the array (they have no common API, so it is one driver per maker; an LVM group on a
  shared LUN is not safe without a cluster lock); the WWPNs of each compute node in its report; a rescan and multipath on
  the node when a volume is attached or detached.
- **Hard parts:** the names of the backends are compared in many places in `block_store`, `block_store_worker` and
  `compute_worker`. A change without new features that asks the driver what it can do comes first. Live migration needs
  the disk on both nodes at once, and the fence of high availability needs a way to take a node's access away.

### Graphics cards and other PCI devices

- **What is there:** the resource classes `PCI_DEVICE`, `GPU`, `VGPU`, `VGPU_DISPLAY_HEAD` and `FPGA` are names that
  `placement-api` accepts. No node reports them and no flavor asks for them. Flavors have `extra_specs`, which so far
  only choose host aggregates.
- **What it takes:** the compute worker reports the devices that the operator allows in its configuration; a flavor asks
  for one (`extra_specs`); placement counts them; the worker gives the device to the guest (`hostdev`) and takes it back
  clean.
- **Hard parts:** a guest is defined as the machine type `pc` with a BIOS (`domain_xml` in
  `services/compute_worker/app/libvirt_driver.py`); modern cards want `q35` and UEFI, and a running guest cannot change.
  Placement answers with a flat list of hosts, so "a GPU on the same socket as the memory" needs nested providers first.
  A server with such a device cannot be live migrated, which draining a node and the maintenance mode have to know.
- Whole devices come first. Shared ones (vGPU, MIG) depend on the maker and often on a licence.
- Emulated TPM and Secure Boot need the same step to `q35` and UEFI and no special hardware. That step is worth doing
  alone.

### Fast networking

- **What is there:** virtio on a tap device in Open vSwitch, with the rules in OVN. The resource class `SRIOV_NET_VF` is
  only a name.
- **SR-IOV:** a port gets a virtual function of the card. It goes past Open vSwitch, so it has no security groups,
  floating IPs or metadata from OVN, unless the card supports switchdev and offload. Ports need a kind (`normal`,
  `direct`), and the ones without rules have to say so.
- **DPDK:** Open vSwitch in user space; needs huge pages and vhost-user ports, so the next item comes first.
- **Hardware offload:** Open vSwitch already hands flows to cards that can take them. This may be mostly configuration
  and measurement; somebody has to try it with OVN's rules.

### CPU pinning, NUMA and huge pages

- **What is there:** virtual CPUs share all cores of the node, with an overcommit ratio.
- **What it takes:** the worker reports cells, cores and huge pages; a flavor asks for dedicated CPUs or huge pages;
  the choice of cores is written down with the server, so that a restart and a migration keep or redo it.
- It can be built on any node, and tested for real only on one with several cells. It uses the same nested providers in
  placement as the PCI devices, so those two belong in one design.

### Hardware security module

- **What is there:** `key-manager-api` keeps secrets encrypted in PostgreSQL with a master key from the configuration
  file, and can rotate it ([key-manager.md](key-manager.md)).
- **What it takes:** a master key in a device that never gives it out (PKCS#11). Today that key encrypts each secret
  directly; with a device, every secret gets a key of its own and the device only wraps and unwraps those keys. SoftHSM
  is enough to build and test it.

### Encrypted memory

SEV and TDX hide a guest's memory from its host. It takes `q35` and UEFI (see above), a limit per node, a flavor that
asks for it, and a way for the user to check the proof that the processor signs. Without that check the feature
promises more than it does.

### Arm nodes

Packages are built for amd64 and a guest is defined as x86_64. It takes packages for arm64, the architecture of each
node in placement, images that say which one they are for, and the machine type `virt`.

## Limits of OVN

| Part | Why not |
|---|---|
| Guaranteed minimum bandwidth | OVN's QoS has a maximum and no minimum |
| Limit of packets per second | OVN has no such rate |

Both would need their own rules beside OVN on each node ([networking-qos.md](networking-qos.md)). If a later OVN has them,
they are small.

## Work that needs no hardware

Open, and useful to more people than most of the list above:

- A scheduled backup of the control plane's databases. Today it is a page of instructions
  ([production-readiness.md](production-readiness.md)).
- A package with dashboards and alert rules for the `/metrics` of all services.
- A guided installation of the HA control plane from empty machines. `cloudx-manage ha render` writes the configuration,
  the rest is the [tutorial](tutorials/ha-control-plane.md).
- One address for the consoles of all compute nodes.
- Nested resource providers in placement, the base for PCI devices and NUMA.
- Guests with `q35` and UEFI, the base for Secure Boot, TPM, modern GPUs and encrypted memory.

"What it lacks" in section 9 of [feature-comparison.md](feature-comparison.md) names smaller gaps for each service.

## Decided against

| Part | Reason |
|---|---|
| Ephemeral disk | Every disk is a volume that outlives its server; two kinds would make each operation on a server twice as complex |
| Firewall service (FWaaS) | Security groups cover it |
| Several image stores at once | A file store or an S3 store is enough |

A new reason can change this; please bring it before the code.
