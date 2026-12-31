# Changelog

All notable changes to CloudX. Each release from 0.7.0 on has full notes, including upgrade steps, in
`docs/releases/<tag>.md`; this file is the short version. Versions before 1.0.0 may change configuration and database
schema between releases, so read the upgrade steps before moving a running cloud.

## 2.0.0 (2026-12-31)

The services that 1.0 had only in part are finished: single sign-on, encrypted disks, load balancers on two nodes, Kubernetes with three masters, databases with replicas, stacks that can be taken back, bills with budgets, and much more. Go to the newest 1.0.x first and read `docs/upgrade-2.0.md`; the list of what is new is in `docs/releases/v2.0.0.md`.

- Root volumes count in `max_volume_gb`, and there are new limits for each project.
- Port forwarding of floating IPs works, also for rules that 1.0 stored without effect.
- Scaling groups are kept at their minimum, and leases are billed.
- What shows the nodes and networks of the whole cloud is for admins.
- Volume backups no longer need the program `mc` on the storage node.

## 1.0.50 (2026-12-31)

For clouds with three controllers: what a worker reports while PostgreSQL changes its primary is no longer lost, and HAProxy lets go of database sessions whose client is gone. No schema change. See `docs/releases/v1.0.50.md`.

## 1.0.49 (2026-12-31)

Security: `GET /ovn/show` of networking-api answered without a login and showed the networks and addresses of every project; it needs an admin now. No schema change. See `docs/releases/v1.0.49.md`.

## 1.0.48 (2026-12-30)

ED25519 private keys that CloudX makes work with every version of OpenSSH that knows this type; many refused them. No schema change. Keys that you have already can be converted: see `docs/releases/v1.0.48.md`.

## 1.0.47 (2026-12-30)

Scaling groups: one reason makes one server, also with several workers or users, and a group knows which of its servers still exist. No schema change. See `docs/releases/v1.0.47.md`.

- Scaling by hand keeps the load balancer pool right, and no server is removed while the CPU of another one is not known.

## 1.0.46 (2026-12-30)

Security groups: ports are made and deleted much faster on a cloud with many groups, and the rules in OVN stay those of the database. No schema change. See `docs/releases/v1.0.46.md`.

- A port only touches its own groups, the rules of a group are replaced in one transaction, and a rule that OVN does not take is not stored.

## 1.0.45 (2026-12-29)

Fixes for ports and volumes that stayed behind when something failed or was deleted midway. No schema change. See `docs/releases/v1.0.45.md`.

- A port that OVN could not finish, the port of a deleted server when networking was slow, and a volume that was deleted while it was still being made.

## 1.0.44 (2026-12-29)

Fixes for database instances, one of them a security fix. No schema change. Change the admin password of existing instances: see `docs/releases/v1.0.44.md`.

- The admin password could be read by every member of the project in the container or the user data of the server.
- Slow servers and large restores, a backup that is being restored, a restart during a backup, servers that stopped or died, the first login to MariaDB, and names.

## 1.0.43 (2026-12-29)

A security fix for network load balancers. No schema change. See `docs/releases/v1.0.43.md`.

- A router could answer on its external network for the private address of a network load balancer.

## 1.0.42 (2026-12-26)

Fixes Kubernetes clusters, the quota and room for a resize, the size of volume copies, and idle database connections. Contains 1.0.41, which was tagged but never published.
Schema change: run `cloudx-manage db sync` (or `cloudx-db-migrate k8s_engine`) for `k8s_engine` (0003) before the new service handles requests. See `docs/releases/v1.0.42.md`.

### Fixed
- A Kubernetes cluster that was made smaller could not grow again, and stayed in `SCALING`.
- The servers of a Kubernetes cluster did not start K3s again after a reboot. Clusters made before have to be made again.
- The dashboard could not make a Kubernetes cluster.
- A cluster whose nodes were ready after the timeout stayed in `ERROR`.
- A cluster accepted a number of masters other than one, names that no server can have, and the template of another project.
- A resize was checked against neither the quota nor the room on the node, and unshelving a server was not checked against the quota.
- A volume made from a snapshot or another volume with a larger size kept the size of its source on Ceph and NFS.
- The services kept so many idle connections that three controllers with all services came close to the limit of PostgreSQL.

## 1.0.40 (2026-12-25)

Fixes project quotas. No schema change. See `docs/releases/v1.0.40.md`.

### Fixed
- Making a volume larger was not checked against the quota.
- Requests at the same moment could all get the last place of a project: servers, volumes, networks and what belongs to them, zones and recordsets.
- A volume has its old size back when it cannot be extended, and does not stay in `extending` when no worker can be asked.

## 1.0.39 (2026-12-25)

Fixes instance HA, stacks, scaling groups, containers, databases and Kubernetes clusters. Upgrade first if you use instance HA or stacks: both could lose data.
Schema change: run `cloudx-manage db sync` (or `cloudx-db-migrate database`) for `database` (0005) before the new service handles requests. See
`docs/releases/v1.0.39.md`.

### Fixed
- An ha-api that was cut off from the network took every compute node for dead; a recovery that was interrupted was never finished.
- An update of a stack could delete a volume or a server with its data. It is refused now.
- Failed stacks, scaling groups and databases left servers and volumes behind, and a scaling group could grow without end.
- A restart of one orchestration-api or database-api failed the work of the others.
- Servers created at the same moment could be given the same free memory of a node.
- One image pull held up every container of the node, containers that end were restarted without end, and their output had no limit.
- A short outage ended the creation of a Kubernetes cluster, and a refused scale stayed in `SCALING`.
- With two access rules for one address of a share, the wide one could win.

## 1.0.38 (2026-12-24)

Fixes the file store: a share could stop working because of another share. Schema change: run `cloudx-manage db sync` (or
`cloudx-db-migrate file_store`) for `file_store` (0003) before the new service handles requests. See `docs/releases/v1.0.38.md`.

### Fixed
- Adding or deleting a share could renumber the others: VMs that had one mounted got `Stale file handle`, and the new share was not served.
- One failed listing of the disks took all shares of the node away for a few seconds.
- A share that did not mount held up the changes of its share network, deleted access rules included.
- A share that could not grow was no longer served.
- A share is `available` only once NFS-Ganesha exports it, and one in `error` recovers by itself.

## 1.0.37 (2026-12-24)

A security release for clouds that run the DNS service. Schema change: run `cloudx-manage db sync` (or `cloudx-db-migrate dns`) for `dns` (0002)
before the new service handles requests. Zones that exist keep being served; an admin should look at them once, see `docs/releases/v1.0.37.md`.

### Security
- The resolver of the platform, which all VMs ask, served every zone that anybody made. It now needs to know that the name is its project's.
- A zone could be made above or below a zone of another project. Now 409; reverse zones and domains above the platform's are for admins.
- Every user could list the names and private addresses of all projects in the platform's zones.

### Added
- `cloudx dns zone verify`, `cloudx dns zone trust` and `cloudx dns zone list --proof`.

## 1.0.36 (2026-12-24)

A security release for clouds that use load balancers. No schema change. A listener that uses the certificate of another load balancer is not served
any more; see `docs/releases/v1.0.36.md` for how to find them.

### Security
- `SSL_DN_FIELD` rules of a listener with optional client certificates also looked at certificates that its CA had not signed.
- A new CRL, CA or certificate did not take effect until haproxy was loaded again for another reason.
- A listener accepted a certificate of another load balancer, also of another project.
- OVN's health checks of an NLB could go to a server of another project with the same address. Existing NLBs are corrected after the upgrade.

### Fixed
- `pool sync` emptied the pool when compute-api did not answer, and set the port of every member to 80.
- An HTTPS listener of an ALB without a certificate answered plain HTTP. It is now refused (400).

## 1.0.35 (2026-12-23)

For clouds that use billing: the monthly invoices were never made, and usage was deleted after 90 days although it was on no invoice. After the
upgrade the invoices of past months appear. No schema change, see `docs/releases/v1.0.35.md`.

### Fixed
- billing-worker made no monthly invoices. They are now made for every project that has usage, and months that were missed are made up for.
- Usage records are deleted in whole months, and only after the invoices of those months were made.
- An invoice made during its month kept the real one from being made. A month that is not over is now refused (422), and drafts that were made
  too early are completed.
- When a service did not answer, the usage of that hour was lost. The worker tries again after a minute and bills the hours that it missed.

### Changed
- An invoice has one line per resource and rate, not one per hour.

## 1.0.34 (2026-12-23)

For clouds that use scaling groups: their cooldowns did not hold. No schema change, see `docs/releases/v1.0.34.md`.

### Fixed
- A scaling group grew or shrank by a server every 30 seconds until its maximum or minimum, whatever its cooldowns were, because
  orchestration-worker did not learn when the group was scaled last.

## 1.0.33 (2026-12-23)

For clouds with more than 200 servers: volumes that a running server uses could be marked as available, and then be deleted or attached
elsewhere. Upgrade before anybody deletes or attaches volumes, and check your volumes as in `docs/releases/v1.0.33.md`. No schema change.

### Fixed
- block-store-api took the volumes of all but the 200 oldest servers for orphans, whenever somebody listed volumes, and marked them available.
- billing-worker and telemetry-worker saw only the 200 oldest servers, and dns-worker the 1000 oldest: the others were not billed, had no
  metrics and no DNS name.
- `cloudx server list` and the dashboard show all servers of a user, not the 200 oldest.

## 1.0.32 (2026-12-23)

An urgent security release: every user who could log in to the dashboard could get a root shell on the controller. Upgrade the dashboard at
once, or stop it until you can. No schema change; XShell and XIDE are off after the upgrade, see `docs/releases/v1.0.32.md`.

### Security
- XShell gave every user root on the controller that serves the dashboard, with the keys of the cloud in its environment. XShell and XIDE are
  now off unless the operator turns them on (`xshell_enabled`, `xide_enabled`), and for system admins only.
- The name of an XIDE workspace could be any path, so every user could have the dashboard delete any directory of the controller, as root.
- The live event feed of the dashboard (`/ws/events`) needed no login and carried the events of every project. It now checks the login and
  sends a user only the events of the own project.

## 1.0.31 (2026-12-22)

A security release: an uploaded image could bring a file of the compute or storage node with it, and image imports and webhooks could be
led to addresses inside the cloud. No schema change; read "Before you upgrade" in `docs/releases/v1.0.31.md` if you import images or
send webhooks inside your own network.

### Security
- A qcow2 with a backing or data file, or a VMDK that names its extents, made the worker (root) copy the named file of its node into the
  user's volume or server disk. Such an image is now refused at upload, at import, and on every node that uses it.
- `POST /v2/tasks` downloaded images from any address the controller can reach. Webhooks were checked when subscribed, but not when
  sent, and followed redirects. Both now go to public addresses only, checked at the moment of the request, or to the networks in the
  new setting `outbound_allowed_networks`. Webhooks no longer follow redirects.

## 1.0.30 (2026-12-22)

A security release: a page uploaded to a bucket could act with the dashboard login of whoever opened it. No schema change; see `docs/releases/v1.0.30.md`.

### Security
- The dashboard showed the objects of a bucket (`/storage/<bucket>/<key>`) as pages of its own, so a script in an uploaded HTML or SVG file could read
  the login token of a user who opened the link. The dashboard now sends everything under `/storage/` and `/api/`, and object-store every object, with
  `Content-Security-Policy: sandbox` and `X-Content-Type-Options: nosniff`.

## 1.0.29 (2026-12-22)

Adds `anti_spoofing = enforce | audit | off` (default `off`: nothing changes until it is set) so that a guest can only send with its own MAC, fixed IPs and allowed address pairs, and `cloudx-manage networking spoof-audit` to see what `enforce` would drop. No schema change; see `docs/releases/v1.0.29.md` and `docs/anti-spoofing.md`.

### Added
- OVN `port_security` for server ports (`enforce`), a logging-only mode (`audit`) and the command above. `networking-api` applies the mode at start-up and every five minutes.

## 1.0.28 (2026-12-21)

A security release: keypairs had no owner, a floating IP could be put on another project's server, any
project could change or delete the external network, and a port could take an address in use on it. Schema change: run `cloudx-manage db sync` (or `cloudx-db-migrate compute`) for `compute` (0006) before the new compute-api handles requests; see `docs/releases/v1.0.28.md`.

### Security
- Every user saw every keypair and any member could delete any of them, so a member could replace another user's `deploy` keypair with
  their own public key and log in to the victim's next server. A keypair now belongs to the user who made it; other users get 404. Admins
  name a user with `user_id` (`--user` in the CLI); a domain admin may do so inside its domain. Existing keypairs go to the one user who
  created servers with them; the others are left to admins.
- A member could associate a floating IP with another project's server or port, by id or by name, and give it a public address the member
  controls. The port must now be one the caller can see, and a server name is matched exactly in the caller's project.
- Every project that saw a network could delete it or make subnets on it: the external network, which everyone sees, and networks shared by an
  RBAC entry. A subnet on the external network also overwrote its CIDR, gateway and floating IP pool. Now 403 for anyone but the network's
  project and admins.
- A port on the external network could be made with the address of another project's floating IP or router gateway, asked for by hand or
  by accident, because ports and floating IPs were allocated without looking at each other. Every address there has one holder now (409).
- Any project could set `allowed_address_pairs` on its port in a shared or external network, so that OVN answered for another project's
  address. Pairs and turning port security off are now for the network's project and admins (403), as in Neutron.
- `POST /floating-ips` took any `floating_ip` when no network was named, also an address in use. `external_network` is required now.

### Fixed
- Without `router`, a floating IP went through the oldest router of the cloud instead of the one on the server's subnet; `router` may be left
  out now, and one that does not serve the port is refused (409). Moving a floating IP left its NAT rule on the old router.

## 1.0.27 (2026-12-17)

A data-loss fix for clouds that keep images on CephFS (or another shared file system) and upload with `convert_to=raw`. No schema change; see `docs/releases/v1.0.27.md`.

### Fixed
- `convert_to=raw` (`cloudx image upload --convert-to raw`, `POST /images`, `POST /images/import-path`): qemu-img wrote the raw file into the
  image store, and on CephFS the data next to its holes read back as zeros once the page cache was dropped. The raw file is now written in
  `IMAGE_CONVERT_DIR` (default `/var/lib/cloudx/image-convert`) on the image-api node and copied into the store byte by byte.

## 1.0.26 (2026-12-08)

A security release for clouds that run the object store or event webhooks. Schema change: run `cloudx-manage db sync` (or `cloudx-db-migrate object_store`) for `object_store` (0002) before the new service handles requests; see `docs/releases/v1.0.26.md`.

### Security
- Object store: a project that made a bucket with the name of another project's could read, overwrite and delete its objects. On S3 it could
  take over any bucket of the account. New buckets are stored as `cx-<id>`; existing ones stay where they are (`object_store_0002`).
- Webhooks: a subscription without a secret, or an event whose payload is not JSON, stopped the deliveries of every project behind it.

### Fixed
- Uploads to a bucket type with the `s3` driver answered 502.

## 1.0.25 (2026-12-08)

Schema changes: run `cloudx-manage db sync` (or `cloudx-db-migrate block_store`) for `block_store` (0005, 0006) before the new services handle requests. Metadata switches to `localport` mode on upgraded clouds too, and NFS snapshots made by older versions are not usable; see `docs/releases/v1.0.25.md`.

### Added
- Online volume migration (`cloudx volume migrate VOL --backend lvm|ceph|nfs`) also moves root volumes, to and from NFS, encrypted data volumes,
  and volumes with snapshots. Snapshots stay on the storage the volume leaves (`block_store_0006`). See `docs/storage-backends.md`.
- `cloudx volume migrate-cancel VOL` (`os-migrate_volume_cancel`) stops an online migration before the guest is switched.
- Dashboard: Unsuspend for a `SUSPENDED` server.

### Changed
- `metadata_mode = localport` is the default in networking-api, on upgraded clouds too; `metadata_mode = router` keeps the old path.
- The LV of a volume moved online to LVM is made on the server's own node when that is an LVM storage node.
- Deleting a group snapshot deletes the snapshots of its volumes.
- A snapshot of an NFS volume is a full copy, and so takes as much space as the volume has data.
- compute-api answers 409 to rebuild, rescue, resize, shelve and migrations while the server's root volume is migrating.
- 409 for: force delete of a volume with snapshots; the cold move of a detached volume with snapshots, or from or to NFS; delete or migration
  of a volume during its backup; snapshot or backup of a multi-attach NFS volume in use.
- `cloudx port delete` asks for `--force` when a server's record or a CloudX service owner names the port, not because of `device_id`.

### Fixed
- Snapshots of unencrypted NFS volumes changed with every later write to the volume.
- Snapshot schedules took no snapshot, and their retention dropped the records of manual snapshots (`block_store_0005`).
- Backups of NFS volumes could not be restored. A backup of a Ceph volume in use did not hold one moment.
- Group snapshots: on LVM they went to `error`, and those of encrypted volumes did not record the key. A group or group snapshot name already
  in use answered 500 (now 409).
- A Ceph snapshot could be restored only once.
- Live migration failed with "Secret not found" for a server whose disk had been moved online to Ceph, when the nodes have different secrets.
- After an online migration the running guest kept the throttle of its old disk.
- The second thin LVM volume on a node tried to create the thin pool again.

## 1.0.24 (2026-12-06)

Versions 1.0.21 to 1.0.23 were not released; 1.0.24 follows 1.0.20. Schema changes: run `cloudx-manage db sync` (or `cloudx-db-migrate SERVICE`) for `auth` (0010), `block_store` (0004) and `networking` (0011 to 0013) before the new services handle requests. Two security fixes (OVN object names, metadata identity); see `docs/releases/v1.0.24.md` for the upgrade order.

### Security
- OVN logical switches, routers and switch ports were named after the CloudX names, which are unique only within a project, so objects of
  different projects with the same name could share one OVN object. New objects are named by id (`net-<id>`, `router-<id>`, `port-<id>`);
  existing ones keep their stored name (`networking_0012` fills `ovn_name`). See "Names in OVN" in `docs/ovn.md`.
- The server a metadata request is answered for is no longer taken from fields of the port that a user can set. Both metadata proxies send the
  ids of the ports that may have sent the request (`X-Port-ID`), and compute answers only when exactly one live server owns one of them, as its
  first port or an added one; otherwise 404. A `device_owner` starting with `network:` can only be set by an admin or a service.
- `host` on `POST /ports` is admin only (or a service acting for the user).

### Added
- Metadata on every compute node, opt-in with `metadata_mode = localport` in networking-api (the default stays `router`): an OVN localport per
  IPv4 subnet with DHCP, a DHCP route (option 121) to `169.254.169.254` through it, and a new `cloudx-metadata-agent` unit (in the
  `cloudx-metadata-proxy` package) that answers in a namespace per network on each compute node. Routed networks and second subnets are served.
  See `docs/metadata-proxy.md`.
- A NIC added with `cloudx server port add` gets metadata (it was answered 404).
- Moving volumes between storage nodes: an attached LVM volume, root disks included, moves to another node's LVM while its server runs
  (`cloudx volume migrate VOL --backend lvm --node NODE`); a detached LVM volume moves the same way; a stopped server's LVM volumes move with its
  cold migration (`cloudx server migrate SERVER --host T --move-volumes`, new command).
- `cloudx host drain NODE --move-volumes`: copies the node's local volumes and moves its servers; without `--target` it picks the LVM storage node
  with the most free space and moves only what fits. block-store answers `GET /scheduler-stats/get_pools`.
- Online migration of an attached data volume between LVM and Ceph (`cloudx volume migrate VOL --backend ceph|lvm`, libvirt `blockCopy`).
- Subnets bound to network segments (routed provider networks): a server gets an address of the segment its node reaches and is only placed or
  moved where that works; containers, file shares and ALBs follow the same rule. `cloudx server port add --subnet`.
- Internal TLS: `cloudx-manage tls init-ca | issue | bundle | status | enable | disable` for the APIs behind nginx, `tls rabbitmq` and
  `tls postgres` for the servers, and `tls check` for a handshake test. Off by default. See `docs/internal-tls.md`.
- `cloudx-manage ha render`: the HA configuration files of a three-controller control plane (etcd, Patroni, RabbitMQ, OVN raft, HAProxy,
  keepalived, nginx) from one inventory. It only writes files. See `docs/tutorials/ha-control-plane.md`.
- TOTP second factor, opt-in per user (`cloudx auth mfa enable|status|disable|reset`); the secret lives in key-manager (`auth_0010`).
- Images can be converted to raw at upload (`cloudx image upload --convert-to raw`, file backend).
- Encrypted volumes: extend on LVM, Ceph and NFS, and backups of encrypted LVM and Ceph volumes (`block_store_0004`).
- Dashboard: live migration and drain, and the console through the dashboard (`console_base_url` in compute-api).

### Changed
- Every router with an external gateway takes an address of its own from the pool (`networking_0013`); existing routers keep theirs.
- External address allocation (floating IPs, router gateways, VPN gateways, BGP speakers) is serialized per external network, and a floating IP
  asked for by address must belong to the network (400) and be free (409).
- Network segments are found by id or name.

### Fixed
- A stopped server moved to another node by a cold migration or an evacuation stays off; it used to boot for about a minute on the target.
- Removing a router interface or clearing a gateway left SNAT rows in OVN; networking-api now removes them, and the orphans at start.
- `cloudx-manage ha render`'s `cloudx-bind-direct` wrapper imported a `tls_for` that did not exist.
- Attach, extend and delete of a volume wait while it is migrating.
- The cold migration of a detached volume between LVM and Ceph kept a temporary name, did not update the volume's host and left the old volume;
  a Ceph volume going to LVM could be sent to a worker without a volume group.
- Restoring a backup of an encrypted Ceph volume read the LUKS header as the format and failed.

## 1.0.20 (2026-12-01)

Versions 1.0.17 to 1.0.19 were not released; 1.0.20 follows 1.0.16. Schema changes: run `cloudx-manage db sync` (or `cloudx-db-migrate SERVICE`) for `networking` (0008 to 0010), `block_store` (0003) and `ha` (0003, 0004) before the new services handle requests; see `docs/releases/v1.0.20.md`.

### Added
- Networking QoS reaches OVN. `qos_max_kbps` of a port and the QoS policies used to be stored only; now each port and direction gets a row of the OVN
  `QoS` table (rate, burst, DSCP). A policy attaches to a port, a network (the default of the ports without a policy of their own), a floating IP
  (limits that address while it is associated) and a router (limits the gateway address, which is what instances without a floating IP leave
  from). Bandwidth rules apply to egress and ingress, the lowest limit of a direction wins, and a policy that is in use cannot be deleted. The
  rows come back when networking-api starts. Measured in the lab: 800 kbps egress / 500 kbps ingress on a floating IP gave about 880 and 530 kbps.
  See `docs/networking-qos.md`. Needs `cloudx-db-migrate networking` (migration `networking_0010`).
- Subnets from subnet pools (`subnetpool_id`, with `prefixlen` or a `cidr` inside the pool), address scopes (a pool joins a scope of the same IP
  version, no overlap inside a scope), network segments, and RBAC policies (`/rbac-policies`) that share a network with a project or with `*`.
  Commands in the CLI (`qos-policy`, `address-scope`, `subnet-pool`, `network-segment`, `rbac`) and pages in the dashboard. See
  `docs/networking-rbac-scopes-segments.md`.
- RBAC policies also share QoS policies, subnet pools and address scopes (`object_type` `qos_policy`, `subnetpool`, `address_scope`, action
  `access_as_shared`). The target project sees and uses the object; changing or deleting it stays with the owner and admins. An entry cannot be
  removed while its target project still uses the object. `cloudx rbac create --qos-policy|--subnet-pool|--address-scope`, and the RBAC page of
  the dashboard takes the object type.
- `DELETE /routers/{ref}/gateway` and `cloudx router clear-gateway`: take the external gateway off a router (the dashboard button called an endpoint
  that did not exist). It answers 409 while floating IPs are associated through the router. The QoS policy stays on the router.
- Encrypted data volumes: `cloudx volume create --encrypted` (blank volumes, and their clones and snapshot restores) makes a LUKS volume on LVM,
  Ceph or NFS. The key lives in key-manager (new internal routes), block-store-worker formats the volume, and compute-worker attaches it with a
  libvirt secret that is defined on attach, on the target of a live migration and on a rebuild. Image sources, boot, extend, backup, replication,
  retype and image upload are refused for encrypted volumes. Lab-verified on all three backends, including live migration with the data intact.
  See `docs/storage-backends.md`.
- A volume type's limits follow a change on attached volumes: `PATCH /volume-types` with a new `max_iops` or `max_throughput` used to apply at the
  next attach; now the attached LVM and NFS disks are updated at once (`setBlockIoTune`, also on the saved definition) and Ceph images too.
- `GET /images` pages with `marker` and answers `next_marker` (the list stopped at 50 images); the dashboard image lists read every page.
- Instance HA fences an NFS server's node: the node reports its address in the heartbeat, `POST /internal/fence` blocks it at the NFS server (an
  nftables set that drops tcp 2049, then the client state is expired so its locks are freed at once; lock free 2.9 s after the fence in the lab),
  `cloudx ha reset` lifts the block, and ha-api puts the block back every 30 seconds for a host that is still fenced (the set is lost when the NFS
  server reboots). See `docs/ha.md`.

### Changed
- QoS policy rules take the policy by id or name (`cloudx qos-policy bandwidth-rule-add gold`); they used to take the id only.
- Only the owner of a QoS policy or an admin changes its rules or deletes it. A shared policy is visible to every project, but any project could
  add or remove its rules before.
- The dashboard keeps the active tab of a network after an action.

### Fixed
- Cloning a Ceph volume (`rbd cp` now) always ended in `error`: the branch protected a snapshot that was never created.
- Deleting a Ceph snapshot that a volume was restored from leaked the snapshot and its base image; the restored volumes are flattened first.
- compute-worker mounts the NFS share when a root volume is missing because the node booted while the NFS server was unreachable.
- A failed NFS fence lifts the block again, so a host that could not be fenced does not stay cut off.
- The QoS policies page showed DSCP rules as `undefined kbps`.

## 1.0.16 (2026-11-30)

### Changed
- New Ceph RBD images made by block-store (`ceph.create`, the data volumes) get the `exclusive-lock` feature next to
  `layering`. With the lock, the Ceph client of an evacuated guest breaks the lock of an old owner that has lost its
  watch and has that owner blocklisted, so a node that lost Ceph as well as ha-api can no longer write to the image
  when it reconnects (instance HA's own fence finds no client to cut off in that case). Root volumes made from an image
  already had the lock. A data volume made before this change keeps `layering` only until you run
  `rbd feature enable POOL/IMAGE exclusive-lock` on it (done while attached on the lab); see `docs/ha.md`, "Servers on
  Ceph". Run on the 8-node lab: a root volume that had the lock under a writing guest, and a data volume made with the lock moved from the old guest's Ceph client to the new one's in an evacuation. A guest writing to that data disk during the cut was not checked.

### Added
- Instance HA protects servers whose volumes are on the NFS backend of block-store. `cloudx ha protect` used to answer
  `422 server volumes could not be located` for them, because an NFS volume has no host. An NFS volume now counts as
  shared storage; `POST /internal/fence` answers `no-fence` for it (CloudX does not manage the NFS server, so there is
  nothing to revoke) and the recovery notes that only the image lock and `ha-watchdog` stop an old guest. The evacuated
  guest can meet a qcow2 that the old node still has locked (an NFSv4 lease of 90 s, or the old guest itself), so
  `cloudx-compute-worker` starts a domain again every 5 seconds while libvirt says the disk is in use, for
  `COMPUTE_START_LOCK_WAIT` seconds (default 150); other start errors fail at once. A node that is also cut off from the
  NFS server is covered by the watchdog only (`docs/ha.md`, "Servers on NFS"). Update block-store, ha-api and
  compute-worker together. Run on the 8-VM lab with an NFS server on `ceph01`: power-off and cut-off recoveries, lock
  timings and the backend lifecycle are in `docs/ha.md`.
- A volume type can be created with `--backend nfs` (the API and `cloudx volume-type create` refused it), and the
  snapshot of an NFS volume no longer looks for `NAME.qcow2.qcow2`.
- Instance HA protects servers whose volumes are on Ceph. `cloudx ha protect` used to answer `422 server volumes could
  not be located` for any server with a Ceph RBD volume, because a Ceph volume has no host in CloudX. A Ceph volume now
  counts as shared storage (a volume of a known LVM host on the server's own node, or of unknown host, is still
  refused). Before evacuating, the fence blocklists the Ceph clients that have each of the server's images open (`rbd
  status`, then `ceph osd blocklist add`) through a new block-store-worker call `fence_volume`; `POST /internal/fence`
  answers `ok`, `no-watcher` (nothing had the image open: the evacuation goes on and the recovery says so) or an error
  (the evacuation does not happen). The node's iSCSI initiator name is needed only for servers that have an LVM volume.
  The cephx user of the block-store worker needs `osd blocklist` (`mon 'profile rbd'` has it). A node that is cut off
  from Ceph as well loses its watch before the fence and is covered by `ha-watchdog` only (`docs/ha.md`, "Servers on
  Ceph"). Update block-store, block-store-worker and ha-api together. Run on the 8-node lab (hand-patched files): the
  old guest's client was blocklisted and the server was `ACTIVE` on the other node; see `docs/ha.md` for what was and
  was not run.

### Fixed
- Kubernetes clusters: the security group `k8s-<cluster id>` of a new cluster lets its own members in on every port with a rule that
  names the group itself, instead of every port from the cluster network's IPv4 subnets. A server of the same network that is not a node of
  the cluster no longer reaches the nodes on every port, and a network with no IPv4 subnet no longer fails the cluster. The rule that names a
  group works between compute nodes since 1.0.15 (`remote_group_id` fix). A cluster made by 1.0.15 keeps its subnet rule until it is deleted.
- Instance HA no longer records a successful recovery of a stopped (`SHUTOFF`) protected VM as `failed`. Evacuate gives
  such a VM back as `SHUTOFF`, but ha-api waited for `ACTIVE` for 300 seconds, then wrote `not ACTIVE within 300s`, and
  the next protected VMs of the same host waited those 300 seconds first. It now waits for the status the VM had
  (`ACTIVE` or `SHUTOFF`; a VM in `ERROR` is still expected `ACTIVE`). Run on the 8-node lab: a stopped and a running
  protected VM on an isolated node were both recovered as `done`, in about 70 seconds.
- `ha-watchdog` no longer destroys a protected VM while a live-migration job runs on it. On an isolated source node it used to kill the guest in the middle of the move: the migration failed, no copy of the guest ran, and the server stayed `MIGRATING` until an operator settled it. The watchdog now looks again every 5 seconds and destroys the VM on the first pass after the job has ended, or after `ha_watchdog_migration_grace` seconds (default 1800). Run on the 8-node lab: the watchdog waited while the migration job ran, the migration completed after the speed limit was lifted, and the server was `ACTIVE` on the target (`docs/ha.md`).
- A consistency group snapshot of a group with NFS volumes failed with `Unknown backend: nfs`. The worker now takes a
  snapshot of each NFS volume, as it does for LVM and Ceph.
- Deleting a snapshot that a consistency group snapshot made left its LVM logical volume or NFS file behind, because the
  worker looked for a name made from the snapshot id, not the name the group snapshot had used. It now removes the object
  its stored path names (Ceph already did). Snapshots from before this change that were deleted left their object; remove
  a leftover `snap-*` logical volume or `snap-*.qcow2` file by hand.

## 1.0.15 (2026-11-27)

### Added
- The browser console proxy can serve https. Set `console_proxy_cert` and `console_proxy_key` (a certificate chain and a
  key file, both readable by root) in `/etc/cloudx/compute-worker/compute-worker.conf` on a compute node and restart
  `cloudx-compute-worker`: `cloudx-novnc-proxy` then accepts https only on port 6080, and the console link starts with
  `https://`. Before, the proxy was always plain http and the console token crossed the network in the clear. Without the
  two settings nothing changes. One of them alone, or a file that cannot be read, stops the proxy with the reason in
  `journalctl -u cloudx-novnc-proxy` instead of serving http under an https link. CloudX does not create the certificate:
  use one your users' browsers trust, or accept a self-signed one once by opening `https://<console_proxy_host>:6080`.
  The unit now starts `python -m console_proxy` (same websockify, same port, same plugin), so the unit file is replaced
  by the upgrade; `cloudx-compute-api` reads a new optional `proxy_scheme` from the worker and uses `http` when the
  worker does not send one.
- A volume type's `max_iops` and `max_throughput` (MB/s) now limit LVM volumes (and NFS file volumes) too. They used to
  be applied only on Ceph, so an LVM volume ignored them. The compute node sets them as a libvirt `<iotune>` on the
  disk (one total for reads and writes together): on a data volume when it is attached, and on the root volume when the
  server is built (so also after a cold migrate or an unshelve). Block-store reads the limits
  from the type at that moment, so a change to the type applies from the next attach; a disk already attached to a
  running VM keeps its limit until then. A Ceph volume is not given an `<iotune>`: it keeps the limit set on its RBD
  image when it was created. No schema change and no configuration change, and the services can be updated in any order:
  the limits apply once block-store, compute-api and the compute worker are all updated. A `rebuild` and a `rescue`
  define the domain again without a limit on the root disk (as they do without its data disks).
- Live migration. `POST /servers/{ref}/live-migrate` (`cloudx server live-migrate SERVER [--host NODE]`) now moves a
  running server to another compute node instead of answering 501. The policy action is `compute:server:live_migrate`
  (`role:admin` by default). The source worker drives it over `qemu+ssh`: it prepares the target (taps, iSCSI logins,
  config drive), migrates the domain, then binds the ports on the target and cleans up the source. A migration that
  fails before it completes is rolled back: the server is `ACTIVE` on the source again with the reason in
  `os-instance-actions`, and the placement claim goes back to the source. A migration that completed but whose cleanup
  or final port binding failed is reported as success with a message that starts with `migrated, but cleanup failed:`.
  When libvirt fails the call after the guest has moved, the migration is finished instead of rolled back; when it
  cannot be told where the guest runs, nothing is rolled back and the server stays `MIGRATING` with an `error_message`.
  `reconcile_stale_domains` leaves the domain of a `MIGRATING` server alone, and a worker that starts aborts a migration
  job libvirtd still runs and frees a `MIGRATING` server whose domain then runs on its node (the claim goes back). While
  a server is `MIGRATING`, start, stop, reboot, pause, resume, suspend, rebuild, rescue, unrescue, set-password, delete
  and port detach answer 409; evacuate accepts it once its source is forced down. Compute nodes need distinct iSCSI
  initiator names for servers with LVM volumes. Disks on Ceph RBD, and LVM volumes that the target reaches over
  iSCSI, can move; there is no block migration. Expect a network pause of one to three seconds, no zero-loss guarantee.
- `cloudx host drain NODE [--dry-run] [--timeout SECONDS]` disables a compute node and moves its servers away one at a
  time (live migration for `ACTIVE`, cold migration for `SHUTOFF`). A server it cannot move, such as one with a local LVM
  volume on that node, is skipped and listed, and the command exits non-zero. The node stays disabled; the new
  `cloudx host enable NODE` puts it back in service.
- Six settings for the compute worker, all optional: `live_migration_host`, `live_migration_uri`,
  `live_migration_timeout` (1800), `live_migration_max_downtime_ms` (300), `live_migration_bandwidth_mbps` (0 = no
  cap, in megabits per second) and `live_migration_auto_converge` (false).
- `cloudx-setup-migration-ssh [--dry-run] NODE...` (in the `cloudx-cli` package; `scripts/setup-migration-ssh.sh` in
  the source) prepares the ssh trust between the compute nodes (a key
  `/root/.ssh/cloudx_migration` per node, `authorized_keys`, `known_hosts` and `config` entries). It gives every compute
  node root access to every other one; `docs/live-migration.md` explains the prerequisites, the open ports (TCP 22 and
  49152-49215 between the compute nodes) and the limits.

### Fixed
- A volume in `error` kept losing its error message. The block-store reconciler marked every volume that was already
  `error` and had no backend object as `error` again on each pass (every 60 seconds, on every worker), and the generic
  text `Physical storage object missing on node` replaced the reason that was stored: the one a failed create had
  written, and the one the stale-`creating` check below writes. Found in the lab, where the new text was readable for
  a few seconds. A volume that is already `error` is now left alone. An `available` or `in-use` volume whose backend
  object is gone is still marked `error`, and an `error` volume whose object comes back still returns to `available`.
- A volume whose create request was lost no longer stays in `creating` forever. This happened when the broker lost
  quorum or a worker died before it handled the message: the volume had no backend object and the reconciler skipped
  `creating` on purpose. Now the block-store reconciler marks a volume `error` (with a message that says to delete it and
  create it again) when it has been `creating` for more than `VOLUME_CREATING_TIMEOUT_SECONDS` (default 3600, 0 switches
  the check off) and nothing exists on the backend. A volume whose backend object exists is left alone, because the
  handler may still be converting an image into it. The conductor's `list_all_volumes` now also returns `created_at`; a
  worker that does not receive it never judges a `creating` volume, so the services can be updated in any order.
- Security group rules that name a remote group (`remote_group_id`) now let traffic through between members that run on
  different compute nodes. Before, the rule matched `inport == @group`, which ovn-controller expands only to the ports
  bound on the node that evaluates the packet, so a member on another node never matched: two servers of the same group
  could talk when they shared a node and not otherwise (found with a TCP connection between two servers while one was
  live-migrated). The rule now matches the address set OVN keeps for every port group (`ip4.src == $<group>_ip4`, `ip4.dst`
  for egress, `_ip6` for IPv6 rules), which holds the addresses of all the group's ports on every node. The address sets
  are made by OVN; nothing to configure. Rules are re-applied whenever a group's rules or ports change, so existing
  rules are fixed by the next change to the group (or restart the networking-api and add or remove any rule).
- Kubernetes clusters: a worker no longer reports ready before it has joined. The worker VM used to start `k3s agent`,
  wait a fixed 20 seconds and call back whatever happened, so a cluster could be `ACTIVE` while its Kubernetes API listed
  only the master. The VM now waits (up to ten minutes) until its own node is `Ready` in the cluster, and a worker that
  cannot join never calls back, so the cluster ends in `ERROR` at `ready_timeout` with the reason. The VM images need no
  change: the cloud-config asks the master with `k3s kubectl` and the kubelet's credentials.
- Kubernetes clusters: the nodes used the project's default security group, which lets only ssh and icmp in, so workers
  could not reach the master's port 6443 and never joined (flannel and kubelet traffic was blocked too). The worker now
  creates a security group `k8s-<cluster id>` for each cluster (every port is open to the cluster network's IPv4 subnets, ssh and icmp stay
  open from anywhere), puts every node in it and deletes it after the cluster's VMs. Each cluster counts one security group against the
  project's quota. Reaching the API from outside is not opened: add a rule to that group. Clusters made before this
  change keep the default group.
- networking-api: creating and deleting a security group and adding a rule to one now accept a service that holds the
  internal token and states the caller's project (as showing a group already did), so the Kubernetes engine can make
  the cluster's group as the cluster's project. Without the internal token and a stated identity the routes still
  answer 401, and a project cannot see or delete another project's group.
- The metadata service (`169.254.169.254`) answered `404` to every VM that came through a router. The router's NAT
  rules rewrote the request's source address (to the router's external address, or to the floating IP), and
  `metadata-proxy` finds the VM by its source address. networking-api now makes the address set `cloudx_metadata` in the
  OVN NAT database and lists it as `exempted_ext_ips` on every NAT row of every router, so traffic to the metadata
  address is not translated. It does so when a subnet `snat` row or a floating IP is added and again at every start, so
  existing routers and floating IPs are fixed by restarting networking-api; no schema change. The rest of the setup is as
  before (`docs/metadata-proxy.md`): a route for the address on the router and the host rule from
  `scripts/setup-metadata-route.sh`; only VMs whose traffic leaves through the proxy's node are served. Found on the
  8-node lab.
- Live migration: an IPv6 `live_migration_host` is put in brackets in the libvirt URI and the memory stream URI
  (`tcp://[fd00::2]`); before, the migration could not connect.
- Live migration: when the source domain is gone although libvirt was never asked to migrate it, the worker no longer
  reports the guest as moved to the target; the outcome is unclear and the server stays `MIGRATING` with an
  `error_message`.
- Live migration: compute-api records the `live_migrate` action as soon as the server is `MIGRATING` and casts its id;
  the worker's report names it. A late report of an earlier migration no longer sets a newer migration's server back
  to `ACTIVE` or moves its placement claim. A request refused after that point keeps its action, closed as an error with
  the reason. A new `live_migrate`, `migrate` or `evacuate` request closes a `live_migrate` action that was left open
  (message `superseded by a later ... request`). A restarting worker frees a `MIGRATING` server only when its newest open
  move action is a `live_migrate`, so it leaves a cold migration alone.
- Live migration of a server with a Ceph RBD disk no longer fails with `Secret not found: no secret with matching uuid`.
  `cloudx-setup-ceph-secret` gives every compute node its own libvirt secret UUID and the domain XML named the one of
  the source node, which the target does not have. The target now answers its `ceph_secret_uuid` in the prepare step
  and the source writes it into the XML it sends. A target on an older worker sends none, so the XML stays as it was and
  both nodes still need the same UUID; upgrade the compute nodes first (as before). Found on the 8-node lab.
- An empty `live_migration_*` setting in `compute-worker.conf` (for example `live_migration_timeout =`) means the
  default. Before, an empty number stopped the compute worker at start with a `ValueError`.
- Deleting a managed Kubernetes cluster while one of its node VMs is `MIGRATING` (for example during `host drain`):
  the worker deletes the other VMs and retries the busy one on its next pass instead of failing the pass.
- `cloudx host drain` retries a failed status read (3 in a row before giving up). When the state of a server stays
  unknown, or a migrate request gets no answer, it stops instead of starting the next migration on top of one that may
  still run; a read timeout no longer ends in a traceback. Every exit after the node was disabled, also a failed server listing, prints the
  `cloudx host enable NODE` hint.

Upgrade: no schema change. Update all compute nodes first, then compute-api. A server can still stay `MIGRATING` in rare
cases (a migration job that cannot be aborted, or an unclear outcome); `docs/live-migration.md` says how to settle it. The code is covered by unit tests, and live migration and `host drain` were run on the 8-node lab (results in `docs/live-migration.md`, "What was run on a lab").

## 1.0.11 (2026-11-10)

No change since 1.0.11-rc1: the release is built from the same code, and the section of 1.0.11-rc1 below holds the changes. No schema change. The release files of 1.0.11-rc1 (the checksums of the 47 `.deb` files matched `SHA256SUMS`) were installed on the lab (three controllers, two compute nodes, controllers first) and checked there; see `docs/releases/v1.0.11.md`.

## 1.0.11-rc1 (2026-11-10)

Release candidate of a patch release after 1.0.10: three fixes, no schema change, no configuration change. The notes are in `docs/releases/v1.0.11.md`.

### Fixed
- `POST /qos/policies/{id}/bandwidth_limit_rules` answered `500` (`type object 'Port' has no attribute 'qos_policy_id'`)
  after it had stored the rule, so the dashboard's "Add bandwidth rule" showed an error for a rule that existed and a
  retry stored a second one. It answers `201`. The call tried to apply the rule to the ports that use the policy, but no
  port refers to a policy (the column was dropped from the port model), so that step is removed: a policy only holds
  rules, and a port is limited with `qos_max_kbps` and `qos_burst_kbps`. Rules that a failed call left behind stay; delete
  the duplicates with `DELETE /qos/policies/{id}/bandwidth_limit_rules/{rule_id}`.
- `cloudx-manage policy check` on `/etc/cloudx/policy.yaml` as a user who cannot read it (the directory is `root:cloudx`
  750) printed only `Permission denied`; it now adds a line saying to run it with `sudo` or as a user in the `cloudx`
  group. The exit status is still 1 and the other problems are unchanged.
- `cloudx object-store object put`, `get` and `delete` quote the key in the URL and `list --prefix` sends the prefix as
  a query parameter, so a key or prefix with `#`, `?`, `%`, `&` or a space reaches object-store as typed. `put --key
  'a b#c.txt'` used to store the key `a b`. The bucket name is quoted as one path segment too.

## 1.0.10 (2026-11-10)

No change since 1.0.10-rc8: the release is built from the same code, and the sections of 1.0.10-rc1 to rc8 below hold the changes (behaviour changes 1 to 22 are listed in `docs/releases/v1.0.10.md`, which also has the upgrade steps and what was and was not tested). There are **three schema changes** since 1.0.9 (`cloudx-manage db sync` after the first controller is upgraded). The release files of 1.0.10-rc8 (the checksums of the 47 `.deb` files matched `SHA256SUMS`) were installed on the lab (three controllers, two compute nodes, controllers first) and checked there: the unit list and states and a hash of `/etc/cloudx` were identical to before on every node, no unit failed, and `vm-default` kept running (the same QEMU process); the release files of 1.0.10 itself were installed the same way afterwards with the same result. The checks of the release notes were run on rc7 and rc8, except a browser, a system scoped login and the upgrade from 1.0.9.

## 1.0.10-rc8 (2026-11-09)

Release candidate, after 1.0.10-rc7: the same features and checks, plus a synchronous RPC that reconnects once when its connection went stale while idle. No schema change beyond rc1's three. The notes are in `docs/releases/v1.0.10.md`.

### Fixed
- A synchronous RPC (`RPCClient.call`) on a connection that the broker side had closed while it sat idle (the HAProxy
  defaults of the HA guide, `timeout client 30m`, apply to the RabbitMQ listener) failed with `BrokenPipeError` or `Transport
  indicated EOF` on its first use. It now reconnects and tries once more when the failure comes before the message is
  published, as `cast` already did; a failure after the publish is still raised, so a method is never sent twice. This
  was visible as `novnc_url: null` from `console-url` once per compute-api worker after a quiet period.

## 1.0.10-rc7 (2026-11-09)

Release candidate, after 1.0.10-rc6: the same features and checks, plus a port that belongs to one server at a time, port security using the port's project `default` group, the dashboard's storage gateway quoting bucket and key, block-store rows without a project reachable by admins only, and the metadata proxy refusing ambiguous source addresses. No schema change beyond rc1's three. The notes are in `docs/releases/v1.0.10.md`.

### Fixed
- Adding a port to a server (`POST /servers/{ref}/ports`) refuses, with `409 port is in use`, a port that another live
  server already has as its port or one of its secondary ports. Enabling port security on a port without security
  groups gives it the `default` group of the port's own project, else the installation's, whoever makes the call.
- The dashboard's storage gateway (`/storage/<bucket>/<key>`) sends the bucket and the key to object-store as path
  segments: URL characters in them are quoted, and an empty, `.` or `..` bucket, or a key with `.` or `..` segments or
  a backslash, answers `404`.
- Block-store rows without a project (volumes, backups, consistency groups and schedules kept from versions that did
  not record one) are reachable by admins and services only; other callers get `404`, as for another project's row.
  Nothing created by this version lacks a project.
- The metadata proxy and compute's `metadata-lookup` by address serve a VM only when exactly one live instance holds
  the source address. When projects reuse an address range, the HTTP metadata path answers `404` for those VMs instead
  of picking one; SSH keys and user-data still arrive through the config drive.

## 1.0.10-rc6 (2026-11-09)

Release candidate, after 1.0.10-rc5: the same features and checks, plus deleting a user, a group or a project removing what belongs to it instead of answering `500`. No schema change beyond rc1's three. The notes are in `docs/releases/v1.0.10.md`.

### Fixed
- Deleting a user, a group or a project no longer fails with `500` when other rows refer to it. A user's application
  credentials, access keys, group memberships and trusts are deleted with it; a group's memberships go with the group.
  A project that is still the home project of a user answers `409 project still has users`; otherwise its groups, access
  keys and application credentials are deleted with it.

## 1.0.10-rc5 (2026-11-09)

Release candidate, after 1.0.10-rc4: the same features and checks, plus containers, share networks and load balancers allocating their ports as the caller, cluster VMs of the k8s-engine created as the cluster's project, and a per-cluster readiness token. **Upgrade soon.** Read behaviour changes 20 to 22 in `docs/releases/v1.0.10.md` first. No schema change beyond rc1's three. The notes are in `docs/releases/v1.0.10.md`.

### Fixed
- Containers, share networks and load balancers allocate their ports and floating IPs as the caller, so the network,
  subnet and security groups a user names are checked against the caller's project (networking's rules: own project,
  its domain's admin, shared and external networks); the ports belong to the caller's project and count against its
  port quota. A subnet named for a port must belong to the port's network (networking answers `404 subnet not found`).
  The k8s-engine worker creates and deletes cluster VMs as a member of the cluster's project, so its network is
  checked the same way and the VM image and flavors it uses must be usable by that project: the worker's VM image
  (`VM_IMAGE`) must be public or owned by the cluster's project, and its master and worker flavors (`MASTER_FLAVOR`,
  `WORKER_FLAVOR`) must be public. References that are empty, `.` or `..`, or contain `/` or `?`, in reservation,
  orchestration and database provisioning are validated as path segments. The k3s cloud-config no longer carries the
  platform's internal token; a cluster's VMs report readiness with a per-cluster token (VMs of existing clusters keep
  working). **Upgrade soon.**

## 1.0.10-rc4 (2026-11-09)

Release candidate, after 1.0.10-rc3 and not yet run on the lab: the same features and image access fixes, plus project checks on volumes and snapshots, networks, ports and security groups, consistency groups and schedules, autoscaling and the metadata proxy, and a few smaller fixes. **Upgrade soon.** Read behaviour changes 13 to 19 in `docs/releases/v1.0.10.md` first. No schema change beyond rc1's three. The notes, with the upgrade steps and what was and was not tested, are in `docs/releases/v1.0.10.md`.

### Fixed
- **Volume and snapshot references are checked against the caller's project.** Booting from a volume, and cloning a
  volume or a snapshot, now require the volume or snapshot to belong to the caller (or the caller to be an admin or a
  service). Attaching a volume through `POST /volumes/{ref}/attach` also checks the target server's project. Compute's
  `POST /servers/{ref}/volumes/attach` and `/detach` now accept only an admin or the internal token, whoever owns the
  volume; users attach and detach through block-store's `POST /volumes/{ref}/attach` and `/detach`. The owner of an
  image made from a volume is the volume's project unless an admin or a service names another one; a domain admin no
  longer names it. **Upgrade soon.**
- **Networks, ports, security groups and server groups named by a user are checked against the caller's project.**
  Creating a server, and adding a port to one, now resolve the networks, ports and security groups the user names as
  that user: compute sends its caller's identity to networking with the internal token, so networking's own rules apply
  (own project, the admin of its domain, shared and external networks). Server groups named by id are checked like
  those named by name. Ports of new servers belong to the project that created the server and count against its port
  quota; servers that already exist do not change. A member cannot delete a port that a server uses (`409`). A port with
  no security group named gets the project's `default` group, else the installation's. A network that other projects
  boot on needs to be `shared` or `external`, and a domain admin names another project's network by id. Every
  user-or-internal route that uses the shared auth middleware now honours the identity header when one is sent.
  **Upgrade soon.**
- **Consistency groups, their snapshots and volume snapshot schedules are checked against the caller's project.** A
  request is answered for the caller's own project, the admin of its domain, or an admin; a group takes only volumes the
  caller can see. A request for another project's group, snapshot or schedule now answers `404`; schedules answered
  `403` before. **Upgrade soon.**
- **Servers started by an autoscaling group belong to the group's project and count against its quota.** The
  orchestration worker now acts as a member of that project, so the image, network and load balancer pool of a group
  are checked against it by the services that own them. A group that names an image or network its project cannot use no
  longer scales out, and a pool it cannot use is left unchanged (the worker logs the refusal). A server that compute
  refuses to delete stays in the group and is tried again. Scaling history can only be recorded by the orchestration worker. Servers a group started before the
  upgrade stay in project `admin`, so scaling such a group in leaves them running until an admin deletes them.
  **Upgrade soon.**
- **Small fixes.** compute lists and uses a flavor that is not public for admins only (a scaling group needs a public
  flavor to scale out by itself; manual scaling by an admin is unchanged); a snapshot whose volume is gone is
  shown to admins only; references that are `.` or `..` and non-ASCII tokens in the internal-token, metrics-token and
  health-check headers are refused with an error instead of failing the request; the project in the quota path is
  quoted. **Upgrade soon.**
- **The metadata proxy identifies a VM by its source address and port only.** It no longer forwards the VM's query
  string to the metadata service, and its port lookup now carries the internal token, so the instance and port it states
  come from the port that owns the source address. **Upgrade soon.**
- **Placement routes that change scheduling data, and creating an external network, are for admins.** Heartbeats,
  traits, aggregates, custom resource classes and the reshaper in placement now need an admin or the internal token, and
  `POST /networks` with `external` set answers `403` for anyone else. **Upgrade soon.**

## 1.0.10-rc3 (2026-11-04)

Release candidate, after 1.0.10-rc2 and not yet run on the lab: the same features, plus two image access fixes. Reading
a non-public image needs the right to read it (a public image stays readable without signing in), and booting from,
rebuilding or rescuing with, and creating a volume from an image need it too. **Upgrade soon.** Upgrade the compute
and block-store workers before or soon after the node that runs `image-api`: until a node's workers are new, a boot from
a private image on it answers `404`. No schema change beyond rc1's three. The notes, with the upgrade steps and what was
and was not tested, are in `docs/releases/v1.0.10.md`.

### Fixed
- **Reading a non-public image needs a login and the right to read it.** On `image-api`, `GET /images/{image}`, its
  `download`, `tags`, `verify`, `members` and `prefetch` now answer only to the image's owner, an admin of the owner's
  domain, a system admin, the internal token, and a project the image was shared with that accepted it (a pending or
  rejected share grants nothing). Anyone else gets `404 image '<image>' not found`, the same answer as for a missing
  image. A public image is still readable, and downloadable, without signing in. `verify`, `members` and `prefetch`
  still need a login (the internal token is not accepted there, and nothing calls them with it). `GET /images` with a
  `visibility` filter now also applies the project filter. The compute and block-store workers now send the internal
  token when they read an image. Upgrade the compute and block-store nodes before the node that runs `image-api`. Until a node's workers are upgraded, booting
  from, rebuilding or rescuing with, or creating a volume from a private image (server snapshots, volume uploads and
  task imports are private by default) fails with `404` on that node; public images keep working. `image-api` logs
  `anonymous read of a non-public image refused: <ref>` for each refused read. Upgrade soon.
- **Booting from, rebuilding or rescuing with, and creating a volume from an image need the right to read it.** The
  image must be public, owned by the caller's project or its domain's admin, a system admin, or shared with it and
  accepted; otherwise the request fails with `404 image '<image>' not found` before anything is created. `compute`
  and `block-store` now tell `image-api` who is asking, with an `X-Caller-Claims` header sent together with the
  internal token, and `image-api` judges the read as that user. Any upgrade order is safe: the check applies once
  `image-api`, `compute` and `block-store` are all new. With `INTERNAL_TOKEN` unset those services read public images
  only. Upgrade soon.

## 1.0.10-rc2 (2026-11-04)

Release candidate, after 1.0.10-rc1 and not yet run on the lab: the same features, plus a policy file for the
admin-only actions of every service (57 actions), and two access fixes: who may change an image (**upgrade soon**) and
who may call the four bulk billing and telemetry routes. No schema change beyond rc1's three. The notes, with the
upgrade steps and what was and was not tested, are in `docs/releases/v1.0.10.md`.

### Added
- **A policy file for auth-api.** `/etc/cloudx/policy.yaml` (mode 640, owner root, group cloudx; `CLOUDX_POLICY_FILE`
  names another path) overrides the rule of any of 22 `auth-api` actions: the domain, user, project and role assignment
  actions, the service and endpoint catalog, project and domain quotas, and the audit log. A rule is a boolean expression
  of `role:NAME`, `domain_admin:True|False`, `rule:NAME` (a named rule of the same file), `@`, `!`, `and`, `or`, `not` and
  parentheses (at most 200 tokens). The built-in rules are the old checks, so a cloud without the file behaves as
  before. The file is re-read within 2 seconds of a change, no restart; a bad rule or a bad file never stops a service
  (the action keeps its default, an unreadable file keeps the last good rules) and is logged once per change by the
  `cloudx-policy` logger. It has to exist on every node that runs an API service. `cloudx-manage policy check [FILE]`
  validates a file and lists the rules that differ from the defaults; `cloudx-manage policy defaults` prints the built-in
  rules. `cloudx-common` installs a sample with every line commented out as `/usr/share/cloudx/policy.yaml.sample`
  (`etc/cloudx/policy.yaml.sample` in the repository and the tarball); no package creates `/etc/cloudx/policy.yaml`.
  See `docs/policy.md`. Ownership and visibility rules stay in code.
- **The policy file covers the admin-only actions of every service.** 35 more actions follow `/etc/cloudx/policy.yaml`,
  57 in all: 12 of compute (flavors and extra specs, aggregates, quota, service update, migrate, evacuate), 8 of
  block-store (volume types, quota, force-detach, and the `os-force_delete` and `os-reset_status` volume actions),
  5 of placement, 3 of billing, 2 each of telemetry, networking and object-store, and `ha:host:reset`. Each has the
  built-in rule `role:admin`, the check the route had, so a cloud without the file behaves as before. The file now has to
  exist, identical, on every node that runs any API service, not only auth-api nodes. `GET /policy` and
  `POST /policy/enforce` answer for all 57 actions, and `cloudx-manage policy defaults` and the sample list them.
  Ownership, visibility and state checks, `/internal/...` routes and the four bulk billing and telemetry routes stay in
  code. A rule of `"!"`, or one without `role:admin`, on `compute:service:update` or `compute:server:evacuate` stops HA
  recovery, and `compute:quota:set` also needs `identity:project:quota-set` to allow; see `docs/policy.md`.

### Changed
- **Bulk usage and metric calls need an admin or the internal token.** `POST /billing/usage-records/batch`,
  `POST /billing/cleanup`, `POST /telemetry/metrics/batch` and `DELETE /telemetry/metrics/cleanup` have accepted any
  signed-in user since 0.7.18, when they were opened to the billing and telemetry workers; they now answer `403` to anyone
  who is not an admin. The workers call them with the internal token and are not affected.
- **A denied request on the converted auth-api routes answers `403` with `Policy does not allow <action>`** instead of
  `admin role required` or `admin or domain admin required`. Who is allowed does not change unless a policy file says so.
- **A denied request on the 35 newly converted routes answers `403` with `Policy does not allow <action>`** instead of
  `admin role required`. This covers the admin-only routes of compute, block-store, placement, billing, telemetry,
  networking, object-store and ha, and the `os-force_delete` and `os-reset_status` volume actions of block-store. Who is
  allowed does not change unless a policy file says so.
- **`POST /policy/enforce` checks the real rules.** It answers `400` for an unknown or non-string `action` (it answered
  `allowed: true`), and the 17 action names of the old table, which no route ever enforced, are gone. `GET /policy` now
  lists every action of the table (57, see the entry above) and has a new `sources` map (`default` or `file` for each action).

### Fixed
- **Changing an image needs its owner.** `PATCH`, `DELETE`, `deactivate`, `reactivate`, adding or removing a tag, and
  sharing or unsharing with a project on `image-api` now require the image's owner, an admin of the owner's domain, or a
  system admin (the internal token counts as one, so `image-worker` is unchanged); anyone else gets `403 not authorized to
  modify this image`. An image without an owner can be changed by a system admin only. `PATCH` accepts `status`, `size`,
  `checksum`, `object_name`, `filename` and `storage_backend` from an admin or the internal token only; an owner still
  edits `name`, `visibility`, `protected`, `min_ram_mb`, the formats and `properties`. The file store serves only files
  inside its folder (`400 invalid image object name` otherwise). Upgrade soon.

## 1.0.10-rc1 (2026-11-04)

Release candidate: it is installed on the lab before the final 1.0.10 is tagged. A resize that is confirmed
automatically, a browser console served by a noVNC proxy on every compute node, domain and system scoped tokens,
application credential rotation and trusts, three dashboard pages, and three access checks (application credential roles,
application credential lookup, a domain's consolidated invoice), in the compute service, the reaper, the compute worker,
auth, billing, the dashboard and the packaging. **Three schema changes** (`compute_0005`, `auth_0008`, `auth_0009`; run
`cloudx-manage db sync`). The browser console now needs the `novnc` package and port 6080 on every compute node (see
Changed). The notes, with the upgrade steps and what was and was not tested, are in `docs/releases/v1.0.10.md`. None of it
has been run on the lab yet.

### Added
- **Resizes are confirmed automatically.** `cloudx-reaper` confirms a server that has waited in `VERIFY_RESIZE` longer
  than `RESIZE_CONFIRM_WINDOW_SECONDS` (default 86400; `0` turns it off), through the public `confirmResize`. The reaper
  runs every `REAPER_INTERVAL` seconds (600), so the confirmation comes up to one interval after the window;
  `REAPER_DRY_RUN` only logs. compute-api has `GET /internal/resize-pending?seconds=N` for it, and the server record has
  a new column `resize_pending_since` (migration `compute_0005`). Servers already in `VERIFY_RESIZE` at the upgrade get
  a full window from the upgrade. A server that an older version left `ACTIVE` with a rollback snapshot is not swept.
- **Domain and system scoped tokens.** `POST /auth/tokens` takes `scope` with one of `{"project": ...}`,
  `{"domain": ...}` or `{"system": true}`. A domain token (domain admin of that domain, or admin) has no project; only
  auth-api and billing accept it, every other service answers 403 `project-scoped token required`. A system token needs
  the admin role. See `docs/identity.md`.
- **Application credential rotation:** `POST /v3/users/{user}/application_credentials/{cred}/rotate` with an optional
  `grace_seconds` (0 to 86400), during which the replaced secret still works, and `cloudx auth appcred rotate USER CRED
  [--grace-seconds N]` (migration `auth_0008`).
- **Trusts:** `POST|GET /v3/OS-TRUST/trusts`, `GET|DELETE /v3/OS-TRUST/trusts/{id}` and `POST /auth/tokens/trust`
  (migration `auth_0009`). A trustor delegates roles it holds in one project to another user; the trustee exchanges the
  trust for a token that acts as the trustor, which is read-only on auth-api. Each exchange is written to the audit log
  as `trust.token`. Revoking a trust does not revoke tokens already issued from it; they stay valid until they expire
  (`AUTH_TOKEN_EXPIRE_HOURS`), but never past the trust's own expiry (`expires_in` reports the real lifetime).
- Dashboard pages for Trunks, QoS policies and Subnet pools under Networking.

### Fixed
- **An application credential is reached through its own user only.** `GET` and `DELETE
  /v3/users/{user}/application_credentials/{cred}` looked a credential up by id without checking its owner, so a user
  could show or delete another user's credential through their own user reference; they now answer 404, as rotate
  already did. A login by `application_credential_name` alone now tries every enabled credential of that name (at most
  5) and accepts the one whose secret fits, instead of failing when another user's credential of the same name is found
  first.
- **An application credential carries only roles its user holds.** `roles` are now checked when the credential is
  created (400 for an invalid list, 403 for a role the user does not hold) and again at every login, where the token gets
  the credential's roles that the user still holds (401 when none is left). Credentials created by an earlier version are
  trimmed the same way at login; no migration is needed. Upgrade soon: a credential could be created with more roles than
  its user had.
- **A domain's consolidated invoice is limited to the system admin and that domain's own admin.** `GET
  /billing/invoices?domain_id=<id>` no longer returns the invoices of a domain the caller does not administer, and a
  domain admin gets 403 when creating an invoice for another domain.

### Changed
- **The browser console works through a proxy on the compute node.** `console-url` and `remote-consoles` return
  `http://<console_proxy_host>:6080/vnc.html?autoconnect=1&path=websockify%3Ftoken=<token>`. The new unit
  `cloudx-novnc-proxy` runs `websockify` and the noVNC client on port 6080 of every compute node; it ships in the
  `cloudx-compute-worker` package, which now depends on `novnc`, and the worker's unit has `Wants=` on it (on tarball
  nodes the guide's example worker unit has the line and its start command enables the proxy); the proxy unit has
  `PartOf=cloudx-compute-worker.service`, so it restarts and stops with the worker. The guest's VNC stays on
  127.0.0.1. The token is a JWT signed with a key derived from `auth_secret_key`, valid 300 seconds and good only for
  one VNC port of one libvirt domain on that node (`COMPUTE_HOST`); the proxy checks with libvirt that the domain still
  owns the port, and it is checked when the connection opens. The proxy logs every refusal with its reason. Before, the link pointed at `localhost:6080` and
  nothing in the packages started a proxy. To upgrade: let apt install `novnc` (tarball nodes: `apt install novnc`),
  open port 6080 to your users' browsers, and set `console_proxy_host` in
  `/etc/cloudx/compute-worker/compute-worker.conf` to an address the browsers can reach (default: the node name).
  `NOVNC_BASE_URL` is no longer read. See `docs/console.md`.

## 1.0.9 (2026-11-03)

One change since 1.0.9-rc1: `cloudx port delete` no longer deletes a port that a server uses when the port has no `device_id`
(below). The rest is in the rc1 section and the notes are in `docs/releases/v1.0.9.md`. The release files of 1.0.9-rc1 (the
checksums of the 48 `.deb` files matched `SHA256SUMS`) were installed on the lab (three controllers, two compute nodes,
controllers first, `cloudx-manage db sync` after the first) over the test packages and checked there: the unit list and
states and a hash of `/etc/cloudx` were identical to before on every node, no unit failed, no traceback in the logs, and
`vm-default` kept running (the same QEMU process). A resize waited in `VERIFY_RESIZE` and `confirm-resize` and
`revert-resize` ended it; stopping five servers at once left 0 of 10 running again after 80 seconds; a stopped server that
was resized and confirmed stayed `SHUTOFF`.

### Fixed
- `cloudx port delete` refuses a port that a server uses even when the port has no `device_id`. `server port add
  --network` makes a port with none, and the compute API does not set one when it attaches it, so the check of 1.0.9-rc1
  let through exactly the port a user adds to a running server: the lab deleted it, the logical port went from under the
  server, and `server port remove` then answered 404 because the dead id was still in the server record. The command now
  also reads the servers (`port_id` and `extra_port_ids`) and refuses a port that has a `device_owner` (a router interface,
  for example). `--force` still deletes it.

## 1.0.9-rc1 (2026-11-03)

Release candidate: it is installed on the lab before the final 1.0.9 is tagged. A `stop` that the system undid on its own,
a resize that waits for the user to confirm or revert it, `cloudx port delete`, and a quieter lb-worker, in the compute
service, the compute worker, the CLI, the orchestration engine and the lb-worker. **One schema change** (run
`cloudx-manage db sync`). The notes, with the upgrade steps and what was and was not tested, are in
`docs/releases/v1.0.9.md`.
The fixes were first built as test packages (named 1.0.9~rc0, rc0.1 and rc0.2, which are not this release) and installed on
the lab (three controllers, two compute nodes), where they were checked with CirrOS servers: five servers stopped at once
were running again after 80 seconds in 7 of 15 stops before the fix and in 0 of 15 after it; a resize waited in
`VERIFY_RESIZE` and `confirm-resize` and `revert-resize` ended it, also for a stopped server, which stayed stopped.

### Fixed
- **`cloudx server stop` no longer gets undone.** The worker reported `SHUTOFF` as soon as it had asked the guest to power
  off. If the power-state loop ran in the seconds before the guest was off, it saw a running domain under a `SHUTOFF`
  record and set `ACTIVE`, and one pass later auto-recovery found the domain off under an `ACTIVE` record and started
  it: the server the user had just stopped came back. On the lab, stopping five CirrOS servers at once left 7 of 15
  running again 80 seconds later; with the fix, 0 of 15. The worker now waits until the domain is off, up to
  `STOP_SHUTDOWN_WAIT` seconds (60, as in Nova), and destroys a guest that ignores the request. The status stays
  `STOPPING` meanwhile. The same function ends a relocated `SHUTOFF` server in `SHUTOFF`, which used to leave a running
  domain under that record when the guest ignored the first, early request.

### Added
- `cloudx port delete REF`. A port that a server still uses (the port has a `device_id`) is refused with a pointer to
  `cloudx server port remove`; `--force` deletes it anyway. Before, a port that `server port remove` had detached stayed
  in the project until someone called the API by hand.

### Changed
- **A resized server waits in `VERIFY_RESIZE`** until `confirmResize` or `revertResize`, as in Nova. It went straight to
  `ACTIVE` with its rollback snapshot still in the record, so a second resize silently replaced the size to go back to.
  Now: a resize is accepted only from `ACTIVE` or `SHUTOFF` (409 otherwise, and 409 from `VERIFY_RESIZE` until the resize
  is confirmed or reverted); `confirmResize` needs `VERIFY_RESIZE` (or an `ACTIVE` server that an older version left with
  its snapshot); `revertResize` works from `VERIFY_RESIZE`, from `ERROR` (a resize that failed) and from such an `ACTIVE`
  server, and the worker ends it with `ACTIVE`. `cloudx server confirm-resize` and `revert-resize` are new, and `cloudx
  server resize` tells the user about them. A stack update that changes a server's flavor confirms the resize itself. The
  dashboard already had both buttons for `VERIFY_RESIZE`, now enabled in that status only. A script that resizes and then
  uses the server must wait for `VERIFY_RESIZE` (the new size is already in the guest) and may confirm at once.
- **A resized server that was stopped ends stopped.** The worker and `confirmResize` set `ACTIVE` whatever the server was
  before, so the power-state loop found a stopped domain under an `ACTIVE` record and its auto-recovery started it as if
  it had crashed. The compute record now keeps the status from before the resize (`original_status`) and confirm and revert
  restore it.
- **Schema change:** `compute_servers.original_status` (migration `compute_0004`). Run `cloudx-manage db sync` after the
  upgrade, before the compute API serves resize.
- The lb-worker logs a failing poll of load-balancer-api once, then again every 5 minutes while it keeps failing (and
  says when it works again), instead of a warning every 5 seconds. A compute node of a cloud that does not run
  load-balancer-api logged the same line 720 times an hour. Every failure is still logged at debug level.

## 1.0.8 (2026-11-03)

No code change since 1.0.8-rc1; the full list is in the rc1 section below and the notes are in `docs/releases/v1.0.8.md`.
The release files of 1.0.8-rc1 (the checksums of the 48 `.deb` files matched `SHA256SUMS`) were installed on the lab (three
controllers, two compute nodes, controllers first) over the test packages, and checked there: the unit list and states and a
hash of `/etc/cloudx` were identical to before on every node, no unit failed, no traceback in the logs of the changed
services, and `vm-default` kept running (the same QEMU process). A CirrOS server with two NICs, a Ceph and an LVM data
volume went from `small` to `medium` and back (the domain kept 2 vCPUs and 2 GiB as its limits), was shelved and unshelved
on the same node and on the other one with both NICs and all three disks back, was snapshotted to an image that a new
server booted from, and was locked against a member user.

## 1.0.8-rc1 (2026-11-03)

Release candidate: it is installed on the lab before the final 1.0.8 is tagged. Fixes for six findings of a lifecycle sweep
on the 1.0.7-rc1 lab (a server with two NICs and a Ceph and an LVM data volume went through every server action), in the
compute, block-store and image services and their workers. No schema change and no change in the CLI. The notes, with the
upgrade steps and what was and was not tested, are in `docs/releases/v1.0.8.md`.
The fixes were first built as test packages (also named 1.0.8~rc1, up to rc4, which are not this release) and installed on the
lab (three controllers, two compute nodes), where they were checked with CirrOS servers:
- Resize from `small` to `medium` (1 to 2 vCPUs, 1 to 2 GB) ended `ACTIVE` in 9 s with the larger size in the guest;
  `revertResize` gave back the flavor name `small`.
- Shelve and unshelve kept both NICs and all three disks, on the same node and on the other one (where the LVM volume came
  in over iSCSI), with 4/4 pings on each network.
- Server snapshots of a Ceph and of an LVM root volume ended as `ACTIVE` private images (12 s and about 2 min), the volume
  snapshot was removed, and a server built from the Ceph image booted with a file that had been written in the original.
- Deleting servers whose root volumes had snapshots left the volumes `available` with their snapshots, and nothing on Ceph
  or LVM that the database did not know about.
- A member user got 409 on stop, reboot, resize, pause, rebuild, password, shelve, delete and volume attach of a locked
  server, could still read it, and an admin could still stop it.

### Fixed
- Resize to a flavor with more vCPUs or more memory than the server was created with no longer ends in `ERROR`. libvirt
  refuses to hot-plug past the maximums the domain was defined with. Inside them the change stays live; beyond them the
  worker redefines the domain with the new size and restarts it (ACPI shutdown first, destroy after 30 s without an
  answer; `RESIZE_SHUTDOWN_WAIT` sets the wait).
- `revertResize` puts the old flavor name back. Resize stored the flavor id where create stores the name, so the revert
  could not find the old flavor and kept the new one's name. The revert also reported `ACTIVE` before the worker had
  restored the size.
- `shelve` offloads the server. It called a block-store route that does not exist and only logged the 404, so the VM was
  stopped and called offloaded while its domain, taps and iSCSI sessions stayed. Now the worker removes them, the
  placement allocation is released, and the ports and volumes stay on the record. `unshelve` builds the domain again on a
  node placement picks, with the same ports and data volumes (the path evacuate uses). No image is made.
- `cloudx server snapshot` works for servers that boot from a volume, which is every server. It asked image-api to import
  the snapshot from a path, which image-api cannot read and the snapshot did not have yet (404 "source image path not
  found"), and left a volume snapshot behind. Now block-store snapshots the root volume (`POST /volumes/{ref}/upload-image`)
  and the block-store-worker that holds the volume exports it, converts it to qcow2, uploads it to image-api as a private
  image of the server's project and removes the volume snapshot. The call answers 202 and the image appears when the upload
  ends; a name that an image already has is refused with 409 first, and a failed upload leaves the volume snapshot in
  `error` with the reason. image-api lets a service name the owner of an uploaded image (`project_id` form field, internal
  token only). The Ceph export no longer fails with "File exists": `rbd export` will not write over the temporary file the
  caller had made. `cloudx volume backup` of a Ceph volume calls the same function with the same kind of file; it was not
  tried on the lab.
- Deleting a server whose root volume has snapshots no longer loses track of them. The internal delete that the server
  delete uses skipped the "volume has snapshots" check of `DELETE /volumes`, so the row went and the RBD image and its
  snapshot stayed on Ceph (on LVM the snapshot record went to `error`). Now the server is deleted and the root volume stays
  `available` until its snapshots are deleted.
- Lock covers every action that changes a server, not only delete, shelve and unshelve: start, stop, reboot, pause,
  resume, suspend, unsuspend, resize, confirm and revert resize, rebuild, rescue, unrescue, set password, adding and
  removing a port, and attaching and detaching a volume (also through `/volumes/{ref}/attach`, which reaches compute-api
  with the internal token). A member gets 409. Admins and services still bypass the lock, and snapshots and reads stay open.

- A volume made from an image whose size is exactly the volume size no longer fails on Ceph with `rbd: new size is equal to
  original size`. The image of a server snapshot is always that size, so a server could not be built from its own snapshot.

### Changed
- `POST /servers/{ref}/live-migrate` answers 501 and changes nothing. The worker read `server_id` where the API sends `id`,
  so the request left the server in `MIGRATING` until a `start`. Live migration is planned; cold migration
  (`POST /servers/{ref}/migrate`) and evacuate are the supported ways to move a server.

## 1.0.7 (2026-11-03)

No code change since 1.0.7-rc1; the full list is in the rc1 section below and the notes are in `docs/releases/v1.0.7.md`.
The candidate was installed on the lab (three controllers, two compute nodes) and checked there: a NIC and two data volumes
(`ceph-rbd` and `gp2`) attached after creation survived `reboot --hard`, and a server with two NICs kept both through
`rebuild`, `rescue` and `unrescue`, with 4/4 pings on each network.

### Documentation
- `docs/releases/v1.0.7.md` and `docs/releases/v1.0.6.md` carry the lab results found after 1.0.6 (dual-stack `slaac` port,
  explicit IPv6 `fixed_ips`, rebuild).
- The supported OVN is stated: the one from the Ubuntu 24.04 archive, 24.03.8 in `noble-updates`, which is what the lab tests of
  1.0.5 to 1.0.7 ran on. An older OVN is not tested (`docs/deb-install.md` section 8, `docs/releases/v1.0.7.md`).

## 1.0.7-rc1 (2026-11-02)

Release candidate: it is installed on the lab before the final 1.0.7 is tagged. Two bug fixes in the compute service and the
compute worker; no schema change and no change in the CLI. The notes, with the upgrade steps and what was and was not tested,
are in `docs/releases/v1.0.7.md`.
The candidate was installed on the lab (three controllers, two compute nodes) and checked there: a NIC and two data volumes
(`ceph-rbd` and `gp2`) attached after creation survived `reboot --hard`, and a server with two NICs kept both through
`rebuild`, `rescue` and `unrescue`, with 4/4 pings on each network.

### Fixed
- `cloudx server reboot --hard` no longer drops the NICs that were added after the server was created. It destroyed and
  undefined the domain and defined it again from the `domain.xml` written at creation, which does not have a NIC attached
  later (`POST /servers/{id}/ports`); the record still listed the port and the guest did not have it. A hard reboot now stops
  the domain and starts it again from the definition libvirt holds. The saved XML is used only when libvirt no longer has the
  domain. (#90)
- `rebuild`, `rescue` and `unrescue` keep every NIC of a server on several networks. They defined the domain with the primary
  NIC only: on the lab a server with two NICs had one after each of the three. The compute API now sends every port of the
  server to the worker, as evacuation already did, and the worker defines one NIC per port. The config drive of the three
  actions now also describes the primary port (it was sent empty). (#91)

## 1.0.6 (2026-11-02)

No code change since 1.0.6-rc1; the full list is in the rc1 section below and the notes are in `docs/releases/v1.0.6.md`.
The candidate was installed on the lab (three controllers, two compute nodes): a server made with two `--network` values had
two NICs, both ports bound, and kept both after an evacuation with 0% loss on each; a repeated network was refused.

## 1.0.6-rc1 (2026-11-02)

Release candidate: it is installed on the lab before the final 1.0.6 is tagged. One change, in the CLI only; the services, the
API and the database are the same as in 1.0.5. The notes, with the upgrade steps and what was and was not tested, are in
`docs/releases/v1.0.6.md`.
The candidate was installed on the lab (three controllers, two compute nodes) and checked there: a server made with two
`--network` values has two NICs, both ports bound, and keeps both after an evacuation with 0% loss on each; a repeated
network is refused.

### Added
- `cloudx server create` takes `--network` more than once: the first is the primary network, every other one adds a NIC. The
  API has taken several networks since 1.0.2; the CLI sent only one, and a second `--network` was silently ignored. A network
  given twice is refused before anything is sent.

### Documentation
- `docs/releases/v1.0.5.md` and `docs/releases/v1.0.4.md` carry the lab results found after those releases (Ubuntu guest,
  `dhcpv6-stateful`, a security group, evacuation of a one-NIC server). `docs/ipam.md`, `docs/feature-comparison.md` and
  `docs/releases/v1.0.3.md` no longer say that a security group which drops ICMPv6 drops the router advertisements: on the lab
  it does not.

## 1.0.5 (2026-11-02)

No code change since 1.0.5-rc1; the full list is in the rc1 section below and the notes are in `docs/releases/v1.0.5.md`.
The candidate was installed on the lab (three controllers, two compute nodes) and checked with a gateway-less IPv6 subnet
(refused with 400) and a CirrOS guest on a `slaac` subnet that got the RDNSS in its router advertisement and used it as its
only resolver.

## 1.0.5-rc1 (2026-11-02)

Release candidate: it is installed on the lab before the final 1.0.5 is tagged. Two changes, both from the known limitations
of 1.0.4. No schema change. The notes, with the upgrade steps and what was and was not tested, are in `docs/releases/v1.0.5.md`.
The candidate was installed on the lab (three controllers, two compute nodes) and both changes were checked there: the
gateway-less subnet is refused with 400, and a CirrOS guest on a `slaac` subnet got the RDNSS in its router advertisement and
used it as its only resolver.

### Fixed
- `cloudx router add-interface` on an IPv6 subnet that was created without a gateway answered 502
  (`ovn-nbctl: invalid network address: /64`), because the router port takes its address from the gateway. It now answers 400
  before anything reaches OVN, and says to create the subnet again with `--gateway` (a subnet cannot be edited).

### Added
- The router advertisements of a router port on an IPv6 subnet carry a DNS server (RDNSS, RFC 8106): the first IPv6 address
  in the subnet's `--dns`. OVN takes one RDNSS server per port. Router ports that exist get it when networking-api starts.
  IPv6 subnets have no default DNS, so a subnet advertises one only if it was made with an IPv6 `--dns`.

## 1.0.4 (2026-11-01)

No code change since 1.0.4-rc1; the full list is in the rc1 section below and the notes are in `docs/releases/v1.0.4.md`.
The candidate was installed on the lab (three controllers, two compute nodes) and checked with a server on two networks
that was evacuated while its source host was alive, and with Ubuntu 24.04 and CirrOS guests on `slaac` and
`dhcpv6-stateless` subnets.

## 1.0.4-rc1 (2026-11-01)

Release candidate: it is installed on the lab before the final 1.0.4 is tagged. Two changes, both found on the 1.0.3 lab.
No schema change. The notes, with the upgrade steps and what was and was not tested, are in `docs/releases/v1.0.4.md`.
The candidate was installed on the lab (three controllers, two compute nodes) and both changes were checked there: an evacuated
two-network server left no tap and no port claims on the source node, and Ubuntu and CirrOS guests on `slaac` and
`dhcpv6-stateless` subnets had exactly one global address, the allocated one.

### Fixed
- After an evacuation the compute node that still had the old domain destroyed it but left its taps in Open vSwitch.
  A leftover tap keeps its `iface-id`, so `ovn-controller` on that node and on the new host both claimed the port
  (about 60 claims a minute on each node, the port's chassis flipping every ~2 s). The node now deletes the taps of
  a stale domain with the domain. Taps left by an earlier evacuation stay until they are removed by hand.

### Changed
- On a subnet whose `ipv6_address_mode` is `slaac` or `dhcpv6-stateless`, a new port gets the EUI-64 address of its MAC,
  which is what the guest builds for itself, so the port, the server record, the OVN addresses and the guest agree on one
  address (Ubuntu had two, CirrOS only the one CloudX did not allocate). If that address is taken the port gets another
  MAC. An address named in `fixed_ips` is kept. `subnet create` refuses these modes on a prefix that is not a /64.
  Ports that exist keep their address.

## 1.0.3 (2026-11-01)

No code change since 1.0.3-rc2; the full list is in the rc2 and rc1 sections below and the notes are in
`docs/releases/v1.0.3.md`. The candidates were installed on the lab (three controllers, two compute nodes) and checked
with an Ubuntu 24.04 guest, a CirrOS guest and a router port made before the upgrade.

## 1.0.3-rc2 (2026-11-01)

Second release candidate, after rc1 was installed on the lab. The rc1 section below is part of it; the notes are in
`docs/releases/v1.0.3.md`.

### Added
- A router port on an IPv6 subnet sends router advertisements. DHCPv6 gives an address but no prefix length and no
  routes, so a DHCPv6 client got a /128 and could not reach its gateway or a neighbour. The mode is the subnet's
  `ipv6_ra_mode` (else `ipv6_address_mode`, else `dhcpv6-stateful`), the MTU the network's. Router ports that already
  exist get it when networking-api starts. Best effort: a refusal is logged and the interface is kept. No `rdnss` yet.

## 1.0.3-rc1 (2026-10-31)

Release candidate: it is installed on the lab before the final 1.0.3 is tagged. One fix, found with the Ubuntu 24.04
guest on the 1.0.1 lab. No schema change. The notes, with the upgrade steps and what was and was not tested, are in
`docs/releases/v1.0.3.md`.

### Fixed
- The default `user-data` keeps the image's own user. It listed `users: [{name: cirros, ...}]`, which replaces the image's
  user, so an Ubuntu server had no `ubuntu` user. It lists `users: [default]` now and the key goes to the default user
  (`ubuntu` on Ubuntu, `cirros` on CirrOS). On an image that is not CirrOS, use that user instead of `cirros@`.

## 1.0.2 (2026-10-31)

No code change since 1.0.2-rc2; the full list is in the rc2 and rc1 sections below and the notes are in
`docs/releases/v1.0.2.md`. The candidates were installed on the lab (three controllers, two compute nodes) and checked
with an Ubuntu 24.04 guest. Deleting a server now also removes the taps of ports added later with `server port add`,
which 1.0.1 left behind on the compute node.

## 1.0.2-rc2 (2026-10-31)

Second release candidate, after rc1 was installed on the lab. The rc1 section below is part of it; the notes are in
`docs/releases/v1.0.2.md`.

### Fixed
- A build no longer waits for its root volume inside the compute worker's RPC handler. The worker runs one handler at a
  time, so the loop (up to 300 s) stalled every other request for the node, and a 600 MB Ubuntu image took about 17
  minutes to import into Ceph on the lab, so the server went to `ERROR` although the volume became available later. The
  handler now looks at the volume once and, while it is being created, puts the build back on the node's queue. The
  wait is limited by the new setting `root_volume_wait_timeout` (3600 s by default, in `compute-worker.conf`): a volume
  that stays `creating` for good now holds the server in `BUILD` for up to an hour instead of 5 minutes.

## 1.0.2-rc1 (2026-10-31)

Release candidate: it is installed on the lab before the final 1.0.2 is tagged. Two fixes found by running the 1.0.1 cloud
with an Ubuntu 24.04 guest. No schema change. The notes, with the upgrade steps and what was and was not tested, are in
`docs/releases/v1.0.2.md`.

### Fixed
- A server created on several networks gets one NIC per port. Only the primary port was plugged: the extra ports were
  allocated and recorded as attached, but the guest had a single NIC (and `server port add --port` answered 409). The
  extra NICs are plugged on create and on evacuation, their taps are removed when the build fails or the server is
  deleted, and `network-config` configures them (`eth1`, ...; only `eth0` has a default route).

### Added
- `cloudx server create --ipv6` (`"ipv6": true` in the create request) gives a server an IPv6 address on each of its
  networks. On a dual-stack network the create request could only ask for IPv4. A network without an IPv6 subnet is
  refused with 400 before the root volume is created.

## 1.0.1 (2026-10-30)

No code change since 1.0.1-rc2; the full list is in the rc2 and rc1 sections below and the notes are in
`docs/releases/v1.0.1.md`. The candidates were installed on the lab (three controllers, two compute nodes) and checked.

## 1.0.1-rc2 (2026-10-30)

Second release candidate, after rc1 was installed on the lab. The rc1 section below is part of it; the notes are in
`docs/releases/v1.0.1.md`.

### Fixed
- The DHCPv6 options row of an IPv6 subnet is created. ovn-nbctl refused `cidr=fd42:7:7::/64` ('unexpected ":" parsing
  string'): the values of the row are OVSDB strings and are now quoted. The error was only logged, so rc1 still left
  `dhcp_options_id` empty on the lab. DHCPv4 needs no quotes and is unchanged.
- A Ceph snapshot no longer turns to `error` a minute after it is made. The block-store reconciler looked for an image
  called `snap-<id>`, which does not exist, instead of the snapshot `pool/image@snap` it recorded, so every Ceph snapshot
  was marked `error` while the worker log said it had just created it (a bug since 1.0.0, seen on the lab with rc1). A
  snapshot already marked `error` recovers by itself once the snapshot is found.

## 1.0.1-rc1 (2026-10-30)

Release candidate: it is installed on the lab before the final 1.0.1 is tagged. Fixes for what the 1.0.0 cloud showed
on the lab, and IPv6 for servers. No schema change. The notes, with the upgrade steps and what was and was not
tested, are in `docs/releases/v1.0.1.md`.

### Added
- A server on a network that has only an IPv6 subnet gets an address. `create_port` only looked at the IPv4 subnet, so
  the port had no address and the server showed none. A port on such a network now gets an IPv6 address (on a network
  that also has an IPv4 subnet IPv6 stays opt-in through `fixed_ips`), the server record shows the IPv6 address when
  there is no IPv4 one, and the config drive and `network_data.json` carry the IPv6 address, prefix and gateway. Config
  drives write `dhcp4: false` for an IPv6-only port instead of waiting for DHCPv4. `local-ipv4` never returns an IPv6
  address.
- `POST /servers/{ref}/unsuspend` and `cloudx server unsuspend`: restore a `SUSPENDED` server (409 in any other state).
  `start` also restores it.
- CLI: `subnet create` takes `--ipv6-ra-mode` and `--ipv6-address-mode` and works out the IP version from `--cidr`;
  `security-group rule add` takes `--ethertype` (IPv6 when `--remote-ip` is an IPv6 prefix).
- `scripts/check_feature_comparison.py`, run by the tests: it fails when `docs/feature-comparison.md` names an endpoint
  that is not a route.

### Changed
- The default security group has the same rules for IPv6 as for IPv4: egress to `::/0`, and ingress for ssh and ICMPv6
  under the same `DEFAULT_SECURITY_GROUP_ALLOW_SSH` / `DEFAULT_SECURITY_GROUP_ALLOW_ICMP` switches. networking-api adds
  them to an existing default group when it starts, so after an upgrade a server with an IPv6 address accepts ssh and
  ping over IPv6 from anywhere, as it already does over IPv4. Before, IPv6 traffic was dropped. An ACL whose remote
  prefix is `::/0` is written as plain `ip6`, since OVN drops an ACL it cannot compile without saying so.

### Fixed
- A suspended server stays `SUSPENDED`. libvirt calls a domain suspended to disk "shut off", and the compute worker's
  power-state sync (every 30 s) rewrote the status to `SHUTOFF`. The worker now tells a domain with a managed save apart
  and keeps the status. A server that is `ACTIVE` in the database while its domain is suspended (after `resume`, or a host
  that saved its guests on shutdown) is restored by the same auto-recovery pass that restarts a shut-off domain.
- A second dual-stack port on the same network no longer fails with a 502. IPv6 addresses held by other ports were not
  counted, so every automatic allocation returned the same address (`::2`) and OVN refused the duplicate. An IPv6 address
  given in `fixed_ips` was never checked either: it could be a duplicate or lie outside the subnet. It now gets the same
  checks as an IPv4 address (400 outside the subnet or not an address, 409 when taken or the gateway).
- The DHCPv6 options row of an IPv6 subnet used an IPv6 address as `server_id`; OVN wants an Ethernet address, so the
  row was refused (the error was only logged) and `dhcp_options_id` stayed empty. It now uses a MAC, adds
  `dhcpv6_stateless` for the stateless mode and the subnet's DNS servers, and ports on the subnet are bound to it with
  `lsp-set-dhcpv6-options`. Not run against OVN: the binding is best effort and cannot fail a port. An IPv6 subnet no
  longer needs a gateway.
- `PATCH /volume-types/{ref}` exists. `cloudx volume-type set` and the dashboard's API client already called it and got a 405. It changes
  `description`, `max_iops`, `max_throughput` and `is_public`; `backend`, `disk_type` and `lvm_type` are refused with 422.
- The CLI finds the auth API again after `cloudx auth login --auth-url`. The address was written to `~/.cloudx/config` and
  never read back, so on any machine other than the controller every later command went to `127.0.0.1:8005` unless
  `CLOUDX_AUTH_URL` was exported. The `[default]` section that `auth login` writes (`auth_url`, `project`, `output`) is
  now read; `CLOUDX_AUTH_URL` still wins.
- `cloudx subnet create --dns-nameserver` was answered with HTTP 422 (a joined string was sent for a list field).
- `cloudx server volume attach` and `detach` posted to the compute endpoint, which also needs the volume's path, and were
  answered with HTTP 422. They now call block-store, like `cloudx volume attach` and `detach`.
- Deleting a volume that still has snapshots is refused (409). It used to drop the database row and leave the backend
  volume behind for good (on Ceph, `rbd rm` refuses an image that has snapshots).
- Deleting a Ceph snapshot removes the RBD snapshot (`rbd snap rm pool/image@snap`). The worker ran `rbd rm` on a name
  that does not exist, logged a warning and dropped the record, so the snapshot stayed on the cluster.

### Documentation
- A tutorial for a highly available control plane with LVM and Ceph volumes (`docs/tutorials/ha-control-plane.md`); the
  docs are organised by deployment and storage backend, with notes on which nodes join the Ceph networks and where iSCSI
  should run in production.
- `docs/feature-comparison.md` was rewritten against the code (it described phases 1 to 5 and listed shipped features as
  missing); `docs/ipam.md` and `docs/security-group.md` cover IPv6.

## 1.0.0 (2026-10-28)

No code change since 1.0.0-rc1; the full list is in the rc1 section below and the notes are in `docs/releases/v1.0.0.md`.

### Documentation
- How to download and check the release assets: `docs/deb-install.md` section 3 ("Downloading a release"), the quickstart and the README.
- The tarball-to-packages upgrade runbook was fixed after a rehearsal with the rc1 assets: it installs from the downloaded
  files, keeps `cloudx-storage-init.service` (without it a loop-file volume group is gone after a reboot) and checks
  `system-id.conf` on compute nodes set up by 0.8.x.
- Troubleshooting entry for name lookups from a VM that take 5 seconds because a resolver in `dns_upstream` does not answer.
- Not tested: a cloud with the controller and the compute nodes on separate machines running different versions during the upgrade.

## 1.0.0-rc1 (2026-10-27)

The notes for the release this candidate leads to are in `docs/releases/v1.0.0.md`.

### Added
- OpenStack-style .deb packages: `cloudx-common`, `cloudx-db`, one package per API or daemon, role meta packages
  (`cloudx-controller`, `cloudx-compute`, `cloudx-storage`) and a standalone `cloudx-cli`. The twenty stateless APIs sit
  behind nginx. Built from `packaging/manifest.toml` with `make deb`; the venv is pinned with pip constraints.
- A service catalog in auth-api (`cloudx-manage catalog sync`). Services, workers, host daemons and the CLI resolve
  their peers through it instead of per-service URLs in config.
- `cloudx-manage` (`db sync`, `conf init`) and host setup scripts shipped with the role packages:
  `cloudx-setup-compute`, `cloudx-setup-ceph-secret`, `cloudx-setup-storage`.
- Messaging (Zaqar-like queues) and Reservation (Blazar-like leases) services.
- An all-in-one quickstart for the .deb packages (`docs/quickstart.md`), the full deb install guide and a lab upgrade
  runbook (`docs/deb-install.md`), and documented known limitations.
- Release assets: the `.deb` files, the tarball and `SHA256SUMS` are attached to each GitHub release. `docs/deb-install.md`
  section 3 ("Downloading a release"), the quickstart and the README show how to download and check them.

### Removed
- Files left over from the Docker Compose era and one-off scripts: the container entrypoints and reference configs under
  `services/` (`ovn`, `postgres`, `rabbitmq`, `haproxy`, `keepalived`, `backup`, `certs`, `grafana`, `prometheus`),
  `make generate-certs`, `.env.example`, the old per-service CLIs in `cli/` (`cloudx` replaces them), `scripts/bootstrap.sh`,
  `postgres-init/`, the phase 7 and 8 test scripts, the VirtualBox and PowerShell lab helpers, `docs/superpowers/` and an empty `CLAUDE.md`.
  The docs that described them say what is not provided.
- The "phase" prefix of three docs: `production-readiness.md`, `telemetry-billing-events.md`, `orchestration-vpc-bgp.md`.

### Fixed
- RBD volumes boot and attach against a real cephx cluster (Ceph 19.2.3 clients).
- Router gateways land on a real gateway chassis, and the node's OVN system-id survives an Open vSwitch restart.
- A clean .deb install now boots a VM: stale chassis cleanup, `ovn-bridge-mappings`, block storage preparation.
- Deleting a security group removes its OVN port group and ACLs; rule ports set from the CLI are kept.
- Subnets created without a nameserver no longer get the lab's resolver address (`172.20.0.118`) on an install without the
  DNS service: VMs get `dns_upstream` instead. `cloudx.conf.sample` ships `dns_public_address` and `dns_resolver_address`
  commented out.
- Node configuration files are written mode 640, owner `root:cloudx`, with the controller's credentials.
- The RabbitMQ password is no longer written to logs; RPC connections use TCP keepalive, so a dead peer is noticed in
  about a minute.
- A server deleted while it is still in BUILD no longer leaves a running domain behind; tap devices are recreated
  before a domain starts after a host reboot.
- ha-watchdog falls back to the last ha-api URL that resolved when the catalog is down.
- `cloudx ha protect` and `unprotect` accept a server name, as the CLI sends it (they only took an ID before).
- A missing load balancer API no longer stops the DNS worker's sweep of automatic names.
- `cloudx flavor list` shows memory and disk.
- A server group no longer accepts a member on a node that already holds one when every node is taken (409
  `No valid host`, not a silent placement on a used node).
- `cloudx scaling-group scale-out/scale-in` and stack calls no longer answer 401 (orchestration accepts `X-Auth-Token`).
- The telemetry worker sends metrics again: it read the wrong key of the server list and looked up libvirt domains by
  the wrong name, so no CPU, memory, disk or network data reached telemetry-api.

### Changed
- Pre-release packages get a tilde in their Debian version (`1.0.0~rc1-1`), so `apt` sorts a release candidate before
  the release.
- All documentation is English; the tarball install guide moved to `docs/tarball-install.md`; new architecture page,
  CLI guide checked by a test, and tutorials (three-node cloud, auto-scaling, Ceph, Kubernetes, dashboard tour).

## 0.8.6 - 2026-10-20
Database backup and scheduled backups, Instance HA hardening (watchdog and a second ha-api with a leader lock), an error
reaper, iSCSI cleanup and an IP allocation race fix.

## 0.8.5 - 2026-10-20
Four new services, each "not 1:1" with its OpenStack counterpart: File Store (Manila-like), Container (Zun-like),
Database (Trove-like) and Instance HA (Masakari-like).

## 0.8.0 - 2026-10-18
DNS service (Designate-like, on BIND9), client CRL for load balancer listeners.

## 0.7.21 - 2026-10-17
L7 ordering fix for the application load balancer; per-domain unique names and domain quotas in auth.

## 0.7.20 - 2026-10-17
Domain isolation in auth, L7 parity for the application load balancer, dashboard pages for stacks, alarms and role
assignments.

## 0.7.19 - 2026-10-17
Volume replication, VPC peering, VPN as a service, BGP and the K3s Kubernetes engine move from stubs to working features.

## 0.7.18 - 2026-10-11
Service-to-service calls use a shared `internal_token` instead of the admin password.

## 0.7.17 - 2026-10-10
Closes most limitations carried over from 0.7.5 to 0.7.16 (networking, compute and telemetry migrations).

## 0.7.16 - 2026-10-10
Orchestration, load balancer, telemetry with alarms, and billing.

## 0.7.13 - 2026-10-10
Core parity: configuration moves to OpenStack-style `/etc/cloudx/cloudx.conf` plus per-service files; Placement becomes
the scheduler; server groups with affinity and anti-affinity.

## 0.7.9 - 2026-10-07
Hardening: `internal_token` required on every node for `/internal/*` routes.

## 0.7.6 - 2026-10-07
`/metrics` on every API requires a bearer token. Fixes for items left open after 0.7.5.

## 0.7.5 - 2026-10-07
Telemetry, billing and events work end to end, with the dashboard pages on top of them.

## 0.7.0 - 2026-10-05
No new API features. Secrets are mandatory (no default passwords or keys), the database schema is managed by Alembic, and
volume quotas are enforced.

## 0.6.0 - 2026-10-03
Native systemd deployment replaces Docker Compose. Dashboard and CLI cover the full API.

## 0.2.5 - 2026-08-21
Production readiness and multi-node architecture.

## 0.2.0 - 2026-08-07
Third roadmap phase complete (preceded by 0.2.0-alpha-1 and 0.2.0-alpha-2 in June).

## 0.1.0 - 2026-06-13
First tagged release: single-node cloud on libvirt/QEMU/KVM and OVN, with volume types (LVM and Ceph) and a dashboard.
