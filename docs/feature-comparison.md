# 📊 Feature Comparison: cloudx vs Standard Private Cloud

> This document maps the features implemented in **cloudx** against a standard private cloud specification,
> with an estimated similarity percentage.
>
> **Updated:** December 2026: section 9 was reviewed for release 2.0.0. The endpoint tables were checked against the routes in `services/*/app`. The rows for
> server actions in section 2 were also tried in a lab on 1.0.7~rc1; the rest was last reviewed for release 1.0.1. The
> percentages are estimates (see [Assessment Methodology](#-assessment-methodology)).

---

## 🔢 Overall Summary

| cloudx service | CloudX equivalent | Estimated similarity |
|---|---|:---:|
| `auth-api` | **Identity** | ~75% |
| `compute-api` + `compute-worker` | **Compute** | ~85% |
| `networking-api` | **Networking** | ~80% |
| `image-api` | **Image** | ~78% |
| `block-store-api` | **Block Storage** | ~82% |
| `metadata-api` | **Metadata API** | ~96% |
| `placement-api` | **Placement** | ~90% |
| `dashboard` | **CloudX Dashboard** | ~90% |

**Average over these eight services: ~84%**

The services below have no percentage because they are partial re-implementations, "not 1:1" with their counterparts.
Section 9 says what each one covers: Heat, Swift, Barbican, Octavia, Ceilometer/Aodh, CloudKitty, Panko, Designate,
Manila, Zun, Magnum, Masakari, Trove, Blazar and Zaqar. Ironic, Cyborg and Senlin (as a separate service) do not exist.

### Production Readiness (cross-service)

Status: ✅ shipped and used in the native (.deb) deployment, ✗ not available.

| Area | Feature | Status |
|---|---|:---:|
| Infrastructure | Adaptive multi-node deployment (Control Plane / Compute / Storage) | ✅ |
| Infrastructure | Instance HA: host monitor, evacuation, self-fencing watchdog, second `ha-api`; servers on LVM, Ceph and NFS volumes (see docs/ha.md) | ✅ |
| Infrastructure | HA for the control plane's own RabbitMQ and PostgreSQL (not provided; use your distro's tooling; `cloudx-manage ha render` writes its configuration files) | ✗ |
| Infrastructure | HAProxy multi-backend round-robin + Keepalived VIP in front of the APIs (not provided; `cloudx-manage ha render` writes their configuration files) | ✗ |
| Backup | PostgreSQL backup job for CloudX's own databases (not provided; schedule `pg_dump` yourself) | ✗ |
| Backup | Full volume backup to object storage + restore (`POST /volumes/{id}/backup`), with schedules | ✅ |
| Observability | `/metrics` endpoint on all API services (bearer token) | ✅ |
| Observability | Prometheus scrape config, alert rules and Grafana dashboards (not provided; you run your own) | ✗ |
| Security | Internal TLS between services: HTTPS on the API ports with one internal CA (`cloudx-manage tls`), opt-in per node; TLS on the RabbitMQ and PostgreSQL servers (`cloudx-manage tls rabbitmq|postgres`, Patroni command printed, not applied), `amqps` and `sslmode` on the clients ([internal-tls.md](internal-tls.md)) | ✅ |
| Database | Alembic migrations, one history per service, `cloudx-manage db sync` | ✅ |
| Packaging | OpenStack-style `.deb` packages and a service catalog in `auth-api` | ✅ |
| CloudX Dashboard | UI in the style of the AWS Console with the Cloudscape Design System | ✅ |

---

## 1. Identity — `auth-api`

### ✅ Existing Features

#### Tokens & Authentication
| Feature | Endpoint | Status |
|---|---|:---:|
| Login (username + password + project) | `POST /auth/tokens` | ✅ |
| **Scoped login**: `scope` is `{"project": ...}`, `{"domain": ...}` (domain admin of that domain, or admin) or `{"system": true}` (admin); a domain-scoped token has no project: every service lists, shows, changes and deletes the resources of the domain's projects with it, creating needs a project-scoped token (400); `cloudx auth login --scope` | `POST /auth/tokens` | ✅ |
| Token validation | `GET /auth/tokens/validate` | ✅ |
| Fernet tokens (`auth_token_format = fernet`), key repository with staged/primary/secondary keys, `cloudx-manage fernet setup\|rotate`; JWTs stay accepted | Integrated | ✅ |
| Logout | `DELETE /auth/tokens/current` | ✅ |
| Switch the project of a session | `POST /session/switch-project` | ✅ |
| JWT-based token (stateless) | Internal | ✅ |
| Token expiry (configurable) | `AUTH_TOKEN_EXPIRE_HOURS` | ✅ |

#### Project Management
| Feature | Endpoint | Status |
|---|---|:---:|
| Create project | `POST /projects` | ✅ |
| List projects | `GET /projects` | ✅ |
| Show / update project | `GET\|PUT /projects/{ref}` | ✅ |
| Delete project | `DELETE /projects/{ref}` | ✅ |
| Project quota | `GET\|PUT /projects/{ref}/quota` | ✅ |
| Default project `admin` auto-bootstrap | Startup | ✅ |

#### User Management
| Feature | Endpoint | Status |
|---|---|:---:|
| Create user | `POST /users` | ✅ |
| List users | `GET /users` | ✅ |
| Show / update user | `GET\|PUT /users/{ref}` | ✅ |
| Delete user | `DELETE /users/{ref}` | ✅ |
| Role assignment per project (admin/member/reader) | `PUT\|DELETE /projects/{project}/users/{user}/roles/{role}` | ✅ |
| List role assignments | `GET /role-assignments` | ✅ |
| Default admin user auto-bootstrap | Startup | ✅ |

#### Group Management
| Feature | Endpoint | Status |
|---|---|:---:|
| Create group | `POST /groups` | ✅ |
| List / Delete group | `GET\|DELETE /groups` | ✅ |
| Add / Remove user to/from a group | `PUT\|DELETE /groups/{ref}/members/{user_ref}` | ✅ |

#### Domains
| Feature | Endpoint | Status |
|---|---|:---:|
| Create / list / show / update / delete domain | `/v3/domains` | ✅ |
| Domain quota | `GET\|PUT\|DELETE /v3/domains/{id}/quota` | ✅ |
| Domain isolation (a domain only sees its own projects) | Integrated | ✅ |

#### Service Catalog
| Feature | Endpoint | Status |
|---|---|:---:|
| Register / list / delete a service | `/v3/services` | ✅ |
| Register / list / delete an endpoint | `/v3/endpoints` | ✅ |
| Catalog for the current token | `GET /v3/auth/catalog` | ✅ |
| Catalog sync from the packages | `cloudx-manage catalog sync` | ✅ |

#### Access Key & Application Credentials
| Feature | Endpoint | Status |
|---|---|:---:|
| Create access key | `POST /access-keys` | ✅ |
| List access keys | `GET /access-keys` | ✅ |
| Delete access key | `DELETE /access-keys/{key_id}` | ✅ |
| Token from an access key | `POST /auth/tokens/access-key` | ✅ |
| Create / list / show / delete application credential | `/v3/users/{user}/application_credentials` | ✅ |
| Token from an application credential | `POST /auth/tokens/application-credential` | ✅ |
| **Rotate** an application credential: new secret shown once; the previous secret keeps working for `grace_seconds` (0 to 86400, default 0) | `POST /v3/users/{user}/application_credentials/{cred}/rotate` | ✅ |

#### Trusts
| Feature | Endpoint | Status |
|---|---|:---:|
| Create / list a trust (a trustor delegates roles it holds in one project to another user, with an optional expiry and use count) | `POST\|GET /v3/OS-TRUST/trusts` | ✅ |
| Show / revoke a trust (revoking also ends the tokens issued from it: auth-api at once, other services within 30 s) | `GET\|DELETE /v3/OS-TRUST/trusts/{id}` | ✅ |
| The trustee exchanges a trust for a token that acts as the trustor, with the delegated roles; read-only on auth-api; each exchange is written to the audit log | `POST /auth/tokens/trust` | ✅ |

#### Policy & Audit
| Feature | Endpoint | Status |
|---|---|:---:|
| The effective rule of each of the 150 actions that a policy file can change (30 of `auth-api`, 55 admin-only actions of the other services, 65 actions of project members in compute, block-store, image, networking and placement), and whether it comes from the file or the built-in default | `GET /policy` | ✅ |
| Per-project rules that narrow any of those actions in one project (admin, or domain admin in its domain), seen by every service within 30 s | `GET /projects/{ref}/policy`, `PUT\|DELETE /projects/{ref}/policy/{action}`, `cloudx auth project policy` | ✅ |
| Check whether the caller's token may perform one of those actions (the rule and the caller's project rule are evaluated against the token; the other service is not called) | `POST /policy/enforce` | ✅ |
| Audit log | `GET\|POST /audit-logs` | ✅ |

### ❌ Missing Features (vs. the real Identity service)
| Feature | Notes |
|---|---|
| **Federation / SAML / OAuth2** | Partly: SSO with OpenID Connect and SAML 2.0 (Keycloak tested): providers registered per domain, users made on first login, provider groups mapped to member/reader roles per project, dashboard login (OIDC code + PKCE, SAML with a signed answer) and `cloudx auth login --sso` (OIDC device code). Not done: logout at the provider, roles above member through a mapping, SAML on the CLI |
| **Multi-factor authentication** | Yes: TOTP (secret in key-manager, 10 recovery codes, replay protection, lockout, admin reset) and security keys (WebAuthn, dashboard only); MFA can be required per project or per domain, and a user without a second factor then gets a 15-minute token that can only set one up. Not done: MFA for access keys and application credentials (OpenStack does not cover them either) |
| **Policy files (oslo.policy)** | Partly: `/etc/cloudx/policy.yaml` (its own rule language, not oslo.policy syntax) overrides the rule of 144 actions (24 of `auth-api`, the 55 admin-only actions of compute, block-store, placement, billing, telemetry, networking, object-store and ha, and 65 create/delete/change/read actions of project members in compute, block-store, image, networking and placement), reloads without a restart and is checked with `cloudx-manage policy check` (`docs/policy.md`). The file has to be the same on every node that runs an API service. Ownership, visibility and state checks, internal routes and the bulk billing and telemetry routes stay in code. Per-project rules in `auth-api` narrow any action for one project |

**Estimated Identity similarity: ~75%**

---

## 2. Compute (Compute API) — `compute-api` + `compute-worker`

### ✅ Existing Features

#### Server Lifecycle
| Feature | Endpoint | Status |
|---|---|:---:|
| Create server (boot VM) | `POST /servers` | ✅ |
| Server names unique per project; a name finds your own project's server first, 409 when still ambiguous | `/servers/{ref}` | ✅ |
| List servers | `GET /servers` | ✅ |
| Show server detail | `GET /servers/{ref}` | ✅ |
| Start server | `POST /servers/{ref}/start` | ✅ |
| Stop server (graceful shutdown) | `POST /servers/{ref}/stop` | ✅ |
| Reboot server (soft & hard) | `POST /servers/{ref}/reboot` | ✅ |
| **Pause** (hypervisor-level suspend) | `POST /servers/{ref}/pause` | ✅ |
| **Resume** from pause | `POST /servers/{ref}/resume` | ✅ |
| **Suspend** (managed save to disk) | `POST /servers/{ref}/suspend` | ✅ |
| **Unsuspend** (restore from managed save) | `POST /servers/{ref}/unsuspend` | ✅ |
| **Resize** (live vCPU + RAM change up to the size the domain was created with; a larger flavor shuts the guest down and starts it again; it needs quota, and room on the node of the server) | `POST /servers/{ref}/resize` | ✅ |
| **Confirm / revert resize** (a resized server waits in VERIFY_RESIZE until one of them; a second resize is refused meanwhile; `cloudx server confirm-resize`, `revert-resize`) | `POST /servers/{ref}/confirmResize\|revertResize` | ✅ |
| **Resize auto-confirm** (the `reaper` confirms a server that has waited in VERIFY_RESIZE longer than `RESIZE_CONFIRM_WINDOW_SECONDS`, default 86400, `0` turns it off; it runs every `REAPER_INTERVAL` seconds, so the confirm can come one interval late) | `POST /servers/{ref}/confirmResize` | ✅ |
| **Rebuild** (replace the root disk from a new image) | `POST /servers/{ref}/rebuild` | ✅ |
| **Rescue** (boot from a rescue image) | `POST /servers/{ref}/rescue` | ✅ |
| **Unrescue** (return to the root disk) | `POST /servers/{ref}/unrescue` | ✅ |
| **Shelve / Unshelve** (shelve removes the domain from the node and frees its vCPU and memory; the ports and volumes stay, no image is made; unshelve builds the domain again on a node placement picks) | `POST /servers/{ref}/shelve\|unshelve` | ✅ |
| **Lock / Unlock** (a locked server refuses every action that changes it from a member, including volume attach and detach; snapshot and reads stay open; admins and services bypass it) | `POST /servers/{ref}/lock\|unlock` | ✅ |
| Delete server | `DELETE /servers/{ref}` | ✅ |
| Delete + keep root volume | `DELETE /servers/{ref}?keep_root_volume=true` | ✅ |
| Snapshot a server to an image (asynchronous: the worker that holds the root volume uploads it as qcow2; the image appears when the upload ends) | `POST /servers/{ref}/snapshots` | ✅ |

#### Migration & Recovery
| Feature | Endpoint | Status |
|---|---|:---:|
| **Live migration** of an `ACTIVE` server to another compute node (admin; the scheduler picks the target or `--host` names it; RBD disks, and LVM disks that the target reaches over iSCSI; a network pause of about 0.1-0.4 s with the OVN multi-chassis handover; optional TLS for the libvirt connection and the memory stream; a failed migration leaves the server `ACTIVE` on the source; lab-tested; see docs/live-migration.md) | `POST /servers/{ref}/live-migrate` | ✅ |
| **Drain a compute node** (`cloudx host drain`: disables the node, live-migrates its `ACTIVE` servers and cold-migrates the `SHUTOFF` ones, one at a time, and skips what cannot move; with `--move-volumes --target NODE` it first copies the local LVM volumes of running servers, root disks included, to NODE (lab-tested); `cloudx host enable` puts the node back) | CLI over `PUT /os-services/{host}` and the two calls above | ✅ |
| Cold migration | `POST /servers/{ref}/migrate` | ✅ |
| List possible target hosts | `GET /servers/{ref}/migration-candidates` | ✅ |
| Evacuate a server from a failed host | `POST /servers/{ref}/evacuate` | ✅ |
| Automatic recovery of protected VMs | `ha-api` (docs/ha.md) | ✅ |

#### Server Console & Diagnostics
| Feature | Endpoint | Status |
|---|---|:---:|
| Serial console (virsh console) | `GET /servers/{ref}/console` | ✅ |
| Console URL (VNC info + a noVNC link with a 5-minute token to the `websockify` on the server's compute node, port 6080; `console_proxy_host` sets the address; see docs/console.md) | `GET /servers/{ref}/console-url` | ✅ |
| Remote console request | `POST /servers/{ref}/remote-consoles` | ✅ |
| Console log (PTY output) | `GET /servers/{ref}/logs` | ✅ |
| Server metrics | `GET /servers/{ref}/metrics` | ✅ |
| Instance action history | `GET /servers/{ref}/os-instance-actions` | ✅ |
| SSH info (IP + keypair) | `GET /servers/{ref}/ssh-info` | ✅ |
| Password injection via QEMU GA | `POST /servers/{ref}/password` | ✅ |

#### Metadata, User Data & Tags
| Feature | Endpoint | Status |
|---|---|:---:|
| Get server metadata | `GET /servers/{ref}/metadata` | ✅ |
| Get / set user-data | `GET\|PUT /servers/{ref}/user-data` | ✅ |
| Server tags | `GET\|PUT /servers/{ref}/tags`, `PUT\|DELETE /servers/{ref}/tags/{tag}` | ✅ |

#### Flavor
| Feature | Endpoint | Status |
|---|---|:---:|
| Create flavor (vCPU, RAM, Disk) | `POST /flavors` | ✅ |
| List / Show / Delete flavor | `GET\|DELETE /flavors` | ✅ |
| Flavor extra specs | `/flavors/{ref}/os-extra_specs` | ✅ |
| Default flavors (tiny, small, medium) | Bootstrap | ✅ |

#### Keypair
| Feature | Endpoint | Status |
|---|---|:---:|
| Generate keypair (RSA 2048) | `POST /keypairs` | ✅ |
| Import keypair (public key) | `POST /keypairs/import` | ✅ |
| List / Show / Delete keypair | `GET\|DELETE /keypairs` | ✅ |
| Keypair belongs to its user; an admin works on another user's with `user_id` (domain admin: inside its domain) | `?user_id=` | ✅ |

#### Server Groups
| Feature | Endpoint | Status |
|---|---|:---:|
| Create server group | `POST /server-groups` | ✅ |
| Policy: affinity / anti-affinity | Integrated | ✅ |
| List / Show / Delete server group | `GET\|DELETE /server-groups` | ✅ |
| Affinity enforcement on server create | Integrated in `POST /servers` | ✅ |

#### Aggregates, Zones, Quotas & Services
| Feature | Endpoint | Status |
|---|---|:---:|
| Host aggregates (admins) | `/os-aggregates` | ✅ |
| Availability zones | `GET /os-availability-zone`, `availability_zone` on create | ✅ |
| Compute quota | `GET\|PUT /os-quota-sets/{project}` | ✅ |
| Absolute limits | `GET /limits` | ✅ |
| Compute service list and update (admins) | `GET /os-services`, `PUT /os-services/{host}` | ✅ |

#### Network & Volume Hotplug
| Feature | Endpoint | Status |
|---|---|:---:|
| Attach a port to a server (multi-NIC) | `POST /servers/{ref}/ports` | ✅ |
| Detach a port from a server | `DELETE /servers/{ref}/ports/{port_ref}` | ✅ |
| Attach a volume (LVM/Ceph) to a server | `POST /volumes/{ref}/attach` (block-store; compute's `POST /servers/{ref}/volumes/attach` is service-to-service: internal token or admin) | ✅ |
| Detach a volume from a server | `POST /volumes/{ref}/detach` (block-store; compute's `POST /servers/{ref}/volumes/detach` is service-to-service: internal token or admin) | ✅ |

#### Host
| Feature | Endpoint | Status |
|---|---|:---:|
| Host check (KVM, libvirt, OVS) | `GET /host/check` | ✅ |
| Host resource info | `GET /host` | ✅ |

#### Compute Backend (compute-worker)
| Feature | Status |
|---|:---:|
| Provisioning via **libvirt/QEMU/KVM** | ✅ |
| Boot from an **LVM block device** (`/dev/VG/LV`), local or over iSCSI | ✅ |
| Boot from **Ceph RBD** (network disk) | ✅ |
| NoCloud config drive for cloud-init: ISO9660 on a CD-ROM, or vfat on a disk (`config_drive_format`) | ✅ |
| Several servers in one request (`min_count`, `max_count`, at most 20), with a reservation id and launch index | ✅ |
| Trigger a crash dump (NMI): `POST /servers/{ref}/trigger-crash-dump` | ✅ |
| Inject an SSH public key via cloud-init | ✅ |
| Tap interface + OVS binding | ✅ |
| OVN port binding per VM | ✅ |
| libvirt XML auto-detect: block / network / file | ✅ |
| Multi-node scheduling through placement (`select_destination`) | ✅ |

### ❌ Missing Features (vs. the real Compute service)
| Feature | Notes |
|---|---|
| **Separate ephemeral disk** | Volume-first, no ephemeral disk (flavors carry `ephemeral_gb` but it is not used) |
| **One console proxy address** | Done and run on the lab (page, files and WebSocket through the dashboard, and the console in a browser; also with an https node proxy and with a node proxy that is down): with `console_base_url` set in compute-api, the link goes through the dashboard, which forwards the page and the WebSocket to the node's own proxy (`cloudx-novnc-proxy`, port 6080), so browsers reach only the dashboard (`docs/console.md`). Each node still runs its proxy, and the dashboard host must reach port 6080 on every node. Without the setting the link is the node's own, as before, and then browsers must reach every node |
| **Live migration beyond the basics** | No libvirt block migration (local LVM volumes are copied as a separate step: online for a running server, with a cold migration for a stopped one), no guaranteed zero-loss network handover (the OVN multi-chassis handover leaves a pause of about 0.1-0.4 s), no automatic evacuation by `ha-api` |

**Estimated Compute similarity: ~85%**

---

## 3. Networking (Networking API) — `networking-api`

### ✅ Existing Features

#### Network & Subnet
| Feature | Endpoint | Status |
|---|---|:---:|
| Create network (internal/tenant) | `POST /networks` | ✅ |
| Create external/provider network | `POST /networks` (`external=true`) | ✅ |
| Shared network (visible to other projects) | `POST /networks` (`shared=true`) | ✅ |
| List / Show / Delete network | `GET\|DELETE /networks` | ✅ |
| Create subnet with CIDR, gateway, DNS | `POST /subnets` | ✅ |
| DHCP via OVN DHCP options | Integrated | ✅ |
| IPAM (automatic IP allocation) | Integrated in port | ✅ |
| List / Show / Delete subnet | `GET\|DELETE /subnets` | ✅ |
| `no-dhcp` option for provider subnets | Integrated | ✅ |
| Subnet pools (prefixes, prefix lengths; a subnet takes a free block with `subnetpool_id` and `prefixlen`, or a `cidr` inside the pool) | `/subnetpools`, `POST /subnets` | ✅ |
| Address scopes (pools of one scope never overlap; a network shows the scope of its subnets) | `/address-scopes`, `address_scope_id` on a pool | ✅ |
| Network segments (flat and VLAN segments become OVN localnet ports, geneve is a record) | `/segments` (admin) | ✅ |
| Routed provider networks: an IPv4 subnet bound to a segment, address and scheduling follow the node (lab-tested with simulated segments) | `segment_id` on `POST /subnets` (admin) | ✅ |
| RBAC policies on networks (`access_as_shared`, `access_as_external`, per project or `*`) | `/rbac-policies` | ✅ |
| RBAC policies on QoS policies, subnet pools and address scopes (`access_as_shared`, per project or `*`) | `/rbac-policies` (`object_type` `qos_policy`, `subnetpool`, `address_scope`) | ✅ |
| IPv6 subnets (`ip_version: 6`, RA and address modes, optional gateway; the CLI takes the version from `--cidr`) | `POST /subnets` | ✅ |

#### Router & L3
| Feature | Endpoint | Status |
|---|---|:---:|
| Create router | `POST /routers` | ✅ |
| Update router | `PUT\|PATCH /routers/{ref}` | ✅ |
| Set gateway (external network) | `POST /routers/{ref}/gateway` | ✅ |
| Clear gateway (removes the gateway port, SNAT and default route; refused with 409 while a floating IP goes through the router) | `DELETE /routers/{ref}/gateway` | ✅ |
| Add interface (subnet) | `POST /routers/{ref}/interfaces` | ✅ |
| Remove interface | `DELETE /routers/{ref}/interfaces/{subnet}` | ✅ |
| List / Show / Delete router | `GET\|DELETE /routers` | ✅ |
| VPC peering between routers | `POST /routers/{ref}/peering`, `/vpc-peerings` | ✅ |
| OVN Logical Router | OVN backend | ✅ |
| Gateway chassis binding (OVN) | OVN backend | ✅ |

#### Port
| Feature | Endpoint | Status |
|---|---|:---:|
| Create port (manual) | `POST /ports` | ✅ |
| List / Show / Update / Delete port | `GET\|PUT\|PATCH\|DELETE /ports` | ✅ |
| Set security group on a port | `POST /ports/{ref}/security-groups` | ✅ |
| Clear security groups | `POST /ports/{ref}/security-groups/clear` | ✅ |
| Enable / Disable port security | `POST /ports/{ref}/security/enable\|disable` | ✅ |
| Anti-spoofing (MAC/IP/ARP source checks with allowed address pairs): `anti_spoofing = enforce\|audit\|off`, `cloudx-manage networking spoof-audit` | OVN `port_security` | ✅ |
| Inspect a port's OVN state | `GET /ports/{ref}/ovn` | ✅ |
| Automatic MAC address | Integrated | ✅ |
| IPv6 on a port: automatic on a network with no IPv4 subnet; opt-in with `fixed_ips` where an IPv4 subnet exists. The address is allocated and checked | `POST /ports` | ✅ |
| Trunk ports with subports | `/trunks`, `PUT /trunks/{ref}/add_subports\|remove_subports` | ✅ |

#### Floating IP
| Feature | Endpoint | Status |
|---|---|:---:|
| Create floating IP | `POST /floating-ips` | ✅ |
| Associate FIP with a server/port | `POST /floating-ips/{ref}/associate` | ✅ |
| Disassociate FIP | `POST /floating-ips/{ref}/disassociate` | ✅ |
| Delete FIP | `DELETE /floating-ips/{ref}` | ✅ |
| List / Show FIP | `GET /floating-ips` | ✅ |
| Port forwarding on a FIP | `/floatingips/{fip}/port_forwardings`, `cloudx floating-ip port-forwarding` | ✅ |
| OVN DNAT+SNAT NAT rule | OVN backend | ✅ |

#### Security Group
| Feature | Endpoint | Status |
|---|---|:---:|
| Create security group | `POST /security-groups` | ✅ |
| List / Show / Delete SG | `GET\|DELETE /security-groups` | ✅ |
| Add rule (ingress/egress, TCP/UDP/ICMP/any) | `POST /security-groups/{ref}/rules` | ✅ |
| Delete rule | `DELETE /security-group-rules/{id}` | ✅ |
| List rules per SG | `GET /security-groups/{ref}/rules` | ✅ |
| IPv6 rules (`ethertype`; `--ethertype` in the CLI) | `POST /security-groups/{ref}/rules` | ✅ |
| The default group has the same rules for IPv6 as for IPv4 (egress, ssh, ICMPv6) | Bootstrap | ✅ |
| Rule presets | `GET /security-groups/presets`, `POST /security-groups/{ref}/apply-preset` | ✅ |
| Automatic default SG per project | Bootstrap | ✅ |
| OVN Port Group + ACL translation | OVN backend | ✅ |
| Remote group (an SG referencing another SG) | Integrated | ✅ |
| Inspect an SG's OVN state | `GET /security-groups/{ref}/ovn` | ✅ |
| Port-level security group enforcement | OVN ACL | ✅ |

#### QoS
| Feature | Endpoint | Status |
|---|---|:---:|
| QoS policies with bandwidth limit rules (egress and ingress) | `/qos/policies`, `/qos/policies/{id}/bandwidth_limit_rules` | ✅ |
| DSCP marking rule (one per policy) | `/qos/policies/{id}/dscp_marking_rules` | ✅ |
| Policy on a port; a change to a rule reaches every port that uses it | `qos_policy_id` on `POST\|PUT /ports` | ✅ |
| Per-port rate limit (`qos_max_kbps`, `qos_burst_kbps`, egress) | `POST\|PUT /ports` | ✅ |
| Policy on a network (default of its ports), on a floating IP and on a router (its gateway address) | `qos_policy_id` on `PATCH\|PUT /networks/{ref}`, `PATCH\|PUT /floating-ips/{ref}`, `PATCH\|PUT /routers/{ref}` | ✅ |
| Limits and markings enforced in OVN (`QoS` table rows per port and direction, kept after a restart) | [docs/networking-qos.md](networking-qos.md) | ✅ |

#### VPN & BGP
| Feature | Endpoint | Status |
|---|---|:---:|
| Site-to-site VPN: IKE policy, IPsec policy, site connection | `/vpn/ikepolicies`, `/vpn/ipsecpolicies`, `/vpn/site-connections` | ✅ |
| BGP peers | `/bgp-peers` | ✅ |

#### Provider Network (OVN Localnet)
| Feature | Status |
|---|:---:|
| OVN `localnet` port to `br-ex` | ✅ |
| Bridge mapping `physnet1:br-ex` | ✅ |
| ARP proxy in OVN | ✅ |
| Gateway chassis binding | ✅ |

#### OVN Diagnostics
| Feature | Endpoint | Status |
|---|---|:---:|
| Show the whole OVN topology (admins) | `GET /ovn/show` | ✅ |

### ❌ Missing Features (vs. the real Networking service)
| Feature | Notes |
|---|---|
| **Load Balancer** | Separate service, see section 9 (`load-balancer-api`), not in `networking-api` |
| **Firewall as a Service (FWaaS)** | Deliberately excluded |
| **BGP Dynamic Routing** | Advertise and learn (BIRD, eBGP IPv4), not 1:1; see docs/bgp-dynamic-routing.md |
| **VPN as a Service** | Site-to-site only (strongSwan), see docs/vpn-site-to-site.md |
| **IPv6 router advertisements (SLAAC)** | A router port on an IPv6 subnet sends them: `ipv6_ra_configs` is set when the interface is added and again when networking-api starts. The mode is the subnet's `--ipv6-ra-mode`, else its `--ipv6-address-mode`, else `dhcpv6-stateful`; the advertisement carries the prefix, the router lifetime, the network's MTU and one DNS server (RDNSS: the first IPv6 address in the subnet's `--dns`, since OVN takes one). On a `slaac` or `dhcpv6-stateless` subnet a port gets the EUI-64 address the guest builds for itself. A VM also gets its address and prefix from the config drive (static, like IPv4), so cloud-init images work; a subnet with no router sends none, and a security group does not filter them |
| **Network Segment** | Admin API for flat, VLAN and geneve segments, see docs/networking-rbac-scopes-segments.md. An IPv4 subnet can be bound to a segment (routed provider networks, lab-tested with simulated segments), the physical network needs an `ovn-bridge-mappings` entry on the chassis, and a plain network's own overlay is not listed as a segment |
| **DNS Integration (Designate)** | `dns_domain` on a network and `dns_name` on a port: A/AAAA records with the fixed address in a zone of the port's project, servers are registered by name. No `dns_domain` on a port and no names on a floating IP; zones and recordsets are in the separate DNS service (docs/dns.md) |
| **RBAC policies per object** | Networks, QoS policies, subnet pools, address scopes and security groups (a shared group is used by its ID), and the subnets of a network shared this way stay hidden from the other project as they are with the `shared` flag |
| **Address scopes** | Overlap checks, and no SNAT from a subnet to an external network of the same scope when scope and pool belong to one project; see docs/networking-rbac-scopes-segments.md |
| **QoS rule types** | Bandwidth limit and DSCP marking. Minimum bandwidth and packet-rate limits are not offered: OVN's QoS table cannot guarantee a minimum or limit packets per second |
| **QoS policy on a network, floating IP or router** | A network policy is the default of the ports that have none (not the ports of the network service); a floating IP policy limits that address while it is associated; a router policy limits the gateway address, shared by every instance without a floating IP. Measured in the lab: 600 KB through a floating IP limited to 800 kbps out / 500 kbps in took 5.6 s / 9.3 s, against 0.1 s without the policy (see networking-qos.md) |

**Estimated Networking similarity: ~80%**

---

## 4. Image (Image API) — `image-api`

### ✅ Existing Features

| Feature | Endpoint | Status |
|---|---|:---:|
| Upload image (multipart file) | `POST /images` | ✅ |
| Import an image from a local path | `POST /images/import-path` | ✅ |
| List images (filters, sort, `limit`) | `GET /images` | ✅ |
| Show image detail | `GET /images/{ref}` | ✅ |
| Download image | `GET /images/{ref}/download` | ✅ |
| Delete image | `DELETE /images/{ref}` | ✅ |
| Update image metadata | `PATCH /images/{ref}` | ✅ |
| **Deactivate image** | `POST /images/{ref}/deactivate` | ✅ |
| **Reactivate image** | `POST /images/{ref}/reactivate` | ✅ |
| **Image members** (share with another project) | `/images/{ref}/members` | ✅ |
| **Image tags** | `PUT\|DELETE /images/{ref}/tags/{tag}` | ✅ |
| **Signed images** in the format of Glance (`img_signature*` properties, certificate in key-manager; RSA-PSS, DSA, ECC; SHA-224 to SHA-512), checked at upload and again by the node that uses the image; trusted certificates per server, as in Nova (`docs/image-signing.md`) | `properties` on upload, `PATCH /images/{ref}`, `trusted_image_certificates` on `POST /servers` and rebuild | ✅ |
| **Checksum check** (the older `sign`/`verify`: records and recomputes the SHA-256, no key) | `POST /images/{ref}/sign`, `GET /images/{ref}/verify` | ✅ |
| **Tasks** (async import) | `/v2/tasks` | ✅ |
| **Prefetch** to the compute nodes' cache | `POST /images/{ref}/prefetch` | ✅ |
| **Image conversion** to raw, qcow2, vmdk, vdi or vhd, in the background by image-worker (file and MinIO) | `convert_to` on upload, `POST /images/{ref}/convert` | ✅ |
| **Encrypted images** of encrypted volumes and servers (LUKS container, own copy of the key; volumes of them are encrypted) | `POST /volumes/{ref}/upload-image`, `POST /servers/{ref}/snapshots` | ✅ |
| **Visibility: public / private** | Integrated + project scoping | ✅ |
| Format: `qcow2`, `raw`, `vmdk`, `vdi`, `vhd`, `iso` | Integrated | ✅ |
| Backend: **local file** | Default | ✅ |
| Backend: **MinIO** (S3-compatible) | `IMAGE_STORAGE_BACKEND=minio` | ✅ |
| Image metadata (name, disk_format, size, checksum) | Integrated | ✅ |
| Project scoping (private image per project) | Integrated | ✅ |
| Pagination | `GET /images?limit=&marker=<id>`; the response has `next_marker` while another page follows | ✅ |

### ❌ Missing Features (vs. the real Image service)
| Feature | Notes |
|---|---|
| **Multi-store backend** (Ceph, Swift, HTTP) | File + MinIO only (deliberately limited) |
| **Dedicated image cache service** | Prefetch to compute nodes only |
| **User-encrypted images** (`os_encrypt_*`) | Not done. Images of encrypted volumes and servers are encrypted (the LUKS container with a copy of the key, as Cinder does), see docs/image-storage.md |

**Estimated Image similarity: ~78%**

---

## 5. Block Storage — `block-store-api`

### ✅ Existing Features

#### Volume Lifecycle
| Feature | Endpoint | Status |
|---|---|:---:|
| Create an empty volume | `POST /volumes` | ✅ |
| Create a volume from an image (boot volume) | `POST /volumes` (`image=...`) | ✅ |
| Create a volume from a snapshot | `POST /volumes` (`snapshot=...`) | ✅ |
| Create a volume from another volume (clone) | `POST /volumes` (`source_volume=...`) | ✅ |
| List / Show volume | `GET /volumes` | ✅ |
| Delete volume (refused while it has snapshots; deleting a server keeps its root volume for the same reason) | `DELETE /volumes/{ref}` | ✅ |
| Attach a volume to a server | `POST /volumes/{ref}/attach` | ✅ |
| Detach a volume from a server | `POST /volumes/{ref}/detach` | ✅ |
| Force detach | `POST /volumes/{ref}/force-detach` | ✅ |
| Detach all volumes from a server | `POST /servers/{id}/volumes/detach-all` | ✅ |
| **Extend volume** (resize) | `POST /volumes/{ref}/extend` | ✅ |
| **Multi-attach** (when created with `multiattach=true`) | `POST /volumes/{ref}/attach` | ✅ |
| **Migrate volume**: an `available` volume is copied cold, a volume of a running server online (between LVM, Ceph and NFS, or to the LVM of another node with `--node`); see docs/storage-backends.md | `POST /volumes/{ref}/action` (`os-migrate_volume`) | ✅ |
| **Volume actions** (reset status, force delete) | `POST /volumes/{ref}/action` | ✅ |

#### Backup
| Feature | Endpoint | Status |
|---|---|:---:|
| Backup a volume to object storage | `POST /volumes/{ref}/backup` | ✅ |
| List / show / delete backups | `GET\|DELETE /backups` | ✅ |
| Restore a backup into a new volume (bootable and image kept from the backed-up volume) | `POST /backups/{id}/restore` | ✅ |
| Mark a volume bootable or not | `POST /volumes/{ref}/action` `os-set_bootable` | ✅ |
| Scheduled backups | `POST\|GET /volumes/{ref}/schedules`, `DELETE /schedules/{id}` | ✅ |

#### Replication
| Feature | Endpoint | Status |
|---|---|:---:|
| Enable / disable replication | `POST /volumes/{ref}/enable-replication\|disable-replication` | ✅ |
| Sync (only changed chunks) and failover | `POST /volumes/{ref}/sync-replication\|failover` | ✅ |
| Replica on LVM of another node, Ceph or NFS; failover moves the volume there | `enable-replication {"target_type", "target"}` | ✅ |
| Sync schedule | `POST /volumes/{ref}/set-replication {"interval"}` | ✅ |

#### Volume Groups & Quotas
| Feature | Endpoint | Status |
|---|---|:---:|
| Group types (admin), `consistent_snapshot` spec | `/group-types` | ✅ |
| Volume groups: create, add/remove volumes, delete with or without their volumes | `/groups`, `POST /groups/{ref}/action` | ✅ |
| Group snapshots (consistent types pause the guests while the snapshots are taken) | `/group-snapshots` | ✅ |
| Group from a group snapshot or from another group | `POST /groups` with `group_snapshot` or `source_group` | ✅ |
| Volume created in a group | `POST /volumes` with `group` | ✅ |
| Consistency groups (deprecated aliases of groups of type `consistency`) | `/consistencygroups`, `/cgsnapshots` | ✅ |
| Volume quota per project | `GET\|PUT\|DELETE /os-quota-sets/{project}` | ✅ |

#### Volume Types — AWS EBS-style Performance Profiles
| Feature | Endpoint | Status |
|---|---|:---:|
| List volume types (alphabetical) | `GET /volume-types` | ✅ |
| Create volume type (admin) | `POST /volume-types` | ✅ |
| Show volume type | `GET /volume-types/{ref}` | ✅ |
| Update volume type (`description`, `max_iops`, `max_throughput`, `is_public`) | `PATCH /volume-types/{ref}` | ✅ |
| Delete volume type (admin) | `DELETE /volume-types/{ref}` | ✅ |
| **Delete protection while the type is in use** | Embedded | ✅ |
| **No auto-bootstrap** — an admin must create them | Design | ✅ |
| Field `disk_type`: `sata_ssd`/`sas_ssd`/`nvme_ssd`/`sata_hdd`/`sas_hdd` | Schema | ✅ |
| Field `max_iops` | Schema | ✅ |
| Field `max_throughput` MB/s | Schema | ✅ |
| Field `backend`: `lvm` or `ceph` (infrastructure) | Schema | ✅ |

#### Storage Backend
| Feature | Status |
|---|:---:|
| **LVM backend** (block device `/dev/VG/LV`), thick or thin (`lvm_type: thin`) | ✅ |
| **Auto-create VG** from `LVM_PV_NAME` at startup | ✅ |
| **Ceph RBD backend** (network disk `rbd:pool/image`) | ✅ |
| Both backends can be active at the same time | ✅ |
| `STORAGE_LVM_DRIVER` + `STORAGE_CEPH_RBD_DRIVER` toggles | ✅ |
| LVM volumes shared over **iSCSI** between nodes (`ISCSI_EXPORT`) | ✅ |
| NFS file driver (`qcow2` files on a shared mount) | ✅ |
| Image-to-LVM: `qemu-img convert -O raw ... /dev/VG/LV` | ✅ |
| Image-to-Ceph: a base RBD per image (converted once), every volume a copy-on-write clone of it | ✅ |
| Node image cache (downloads kept per storage node, size limit) | ✅ |
| LVM snapshot (COW, 20% size) | ✅ |
| Ceph RBD snapshot | ✅ |
| QoS on Ceph volumes (`rbd_qos_iops_limit`, `rbd_qos_bps_limit` from the volume type) | ✅ |
| QoS on LVM (and NFS file) volumes: the volume type's `max_iops` and `max_throughput` become a libvirt `<iotune>` on the disk (data volumes at attach, the root volume when the server is built) | ✅ |

#### Snapshot
| Feature | Endpoint | Status |
|---|---|:---:|
| Create a snapshot from a volume | `POST /volumes/{ref}/snapshots` | ✅ |
| Upload a volume's snapshot as an image (server snapshots use it) | `POST /volumes/{ref}/upload-image` | ✅ |
| Create a snapshot (standalone) | `POST /snapshots` | ✅ |
| List / Show / Delete snapshot | `GET\|DELETE /snapshots` | ✅ |

#### Boot-from-Volume
| Feature | Status |
|---|:---:|
| Boot a VM from an LVM root volume | ✅ |
| Boot a VM from a Ceph RBD root volume | ✅ |
| Volume-first architecture (all VMs boot from a volume) | ✅ |
| Delete a VM + keep the root volume | ✅ |

### ❌ Missing Features (vs. the real Block Storage service)
| Feature | Notes |
|---|---|
| **Volume encryption** | Partly: volumes (blank or from an image, and clones, snapshots, backups and restores of them) and root disks of servers are LUKS-encrypted with a key in key-manager on LVM, Ceph and NFS, see docs/storage-backends.md. Extend (detached), backup and retype to or from encrypted (detached volumes) work. An encrypted volume or server becomes an encrypted image, and volumes of it are encrypted. Not for replication to NFS, or rebuild and rescue of a server with an encrypted root |
| **Online volume migration** | Partly: a volume of a running server, root disk included, moves between LVM, Ceph and NFS with libvirt blockCopy and a pivot (`cloudx volume migrate --backend`), see docs/storage-backends.md; LVM <-> Ceph lab-tested on a running guest in both directions, local and over iSCSI. An attached LVM volume, root disks included, can also move to the LVM of another storage node (`--node`; lab-tested). A running online move can be cancelled before the switch (`cloudx volume migrate-cancel`), and a cold move of a detached volume (between LVM, Ceph and NFS, encrypted ones included, or to another node) before its copy is done. Snapshots stay restorable on the storage the volume leaves. Not done: volumes with replication |
| **Volume replication** | Partly: a replica on the LVM of another node, on Ceph or on NFS, synced by changed chunks, by hand or on a schedule; failover of a detached volume, back to the last good sync after a failed one. Not done: replication of NFS volumes, group replication, failover of an attached volume, replicating to another cloud |
| **Generic volume groups** | Partly: group types, groups, group snapshots, groups from a group snapshot or another group. Not done: group replication, a consistent snapshot of a multi-attach volume in use, and quiescing guest file systems (the guests are paused, as after a power cut) |
| **FC backend** | LVM (with iSCSI), Ceph and NFS only; see [future-work.md](future-work.md) |
| **QoS limits that follow a type change** | `PATCH /volume-types/{ref}` with a new `max_iops` / `max_throughput` reaches the volumes of that type that are attached now: an LVM or NFS disk (the root disk too) is re-throttled by libvirt on the node that runs the server, live and in the saved definition; the limits of a Ceph image are replaced by the block-store worker. The message is a cast: if the broker is down or the server has no host yet, the volume takes the limits at its next attach. A Ceph image already open by a guest may keep its old limit until the guest reopens it (librbd reads the image config when it opens the image). The limit is one total for reads and writes together; there are no separate read and write limits |

**Estimated Block Storage similarity: ~82%**

---

## 6. Metadata API — `metadata-api`

### ✅ Existing Features

#### EC2-compatible Metadata (cloud-init compatible)
| Endpoint | Status |
|---|:---:|
| `/{version}/meta-data/` (index) | ✅ |
| `/{version}/meta-data/instance-id` | ✅ |
| `/{version}/meta-data/hostname` | ✅ |
| `/{version}/meta-data/local-hostname` | ✅ |
| `/{version}/meta-data/instance-type` | ✅ |
| `/{version}/meta-data/local-ipv4` | ✅ |
| `/{version}/meta-data/public-ipv4` | ❌ always 404 |
| `/{version}/meta-data/public-hostname` | ❌ always 404 |
| `/{version}/meta-data/ami-launch-index` | ✅ |
| `/{version}/meta-data/reservation-id` | ✅ |
| `/{version}/meta-data/block-device-mapping/` | ✅ |
| `/{version}/meta-data/public-keys/` | ✅ |
| `/{version}/meta-data/public-keys/0/openssh-key` | ✅ |
| `/{version}/user-data` | ✅ |

#### CloudX Metadata Format
| Endpoint | Status |
|---|:---:|
| `/openstack/latest/meta_data.json` | ✅ |
| `/openstack/latest/network_data.json` (multi-NIC) | ✅ |
| `/openstack/latest/vendor_data.json` | ✅ |
| **`/openstack/latest/vendor_data2.json`** (v2 format) | ✅ |
| `/openstack/latest/user_data` | ✅ |
| `/openstack/latest/password` | ⚠️ empty answer |

#### Instance Identity Document
| Endpoint | Status |
|---|:---:|
| **`/openstack/latest/identity`** (JSON document) | ✅ |
| **`/openstack/latest/identity/document`** (raw JSON) | ✅ |
| **`/openstack/latest/identity/signature`** (HMAC-SHA256) | ✅ |
| HMAC signing key via `METADATA_HMAC_KEY` (optional) | ✅ |
| **PKCS7 (CMS) signature** with a certificate of the CloudX CA in `identity` (`cloudx-manage tls issue --signing`), and the certificate at `identity/certificate` | ✅ |
| **Dynamic vendor_data2**: targets `name@url` (`metadata_vendor_data2_targets`), POST of the identity with a shared token, timeout, cache, a failing target leaves `{}` | ✅ |

#### Lookup Mechanism
| Feature | Status |
|---|:---:|
| Lookup by source IP (X-Real-IP) | ✅ |
| Lookup by `X-Forwarded-For` header | ✅ |
| Lookup by `instance_id` query param | ✅ |
| Lookup by `port_id` query param | ✅ |
| Lookup by `fixed_ip` query param | ✅ |
| Metadata proxy (`metadata-proxy`) | ✅ |
| iptables DNAT `169.254.169.254:80` | ✅ |

#### `meta_data.json` Fields
| Field | Status |
|---|:---:|
| `uuid`, `name`, `hostname` | ✅ |
| `project_id` | ✅ |
| `availability_zone` | ✅ |
| `instance_type` (flavor name) | ✅ |
| `created_at` | ✅ |
| `public_keys` (keypair) | ✅ |
| `random_seed` | ✅ |

### ❌ Missing Features
| Feature | Notes |
|---|---|
| **`public-ipv4` and `public-hostname`** | The EC2 paths answer 404 for every server, also for one with a floating IP |
| **`password`** | A placeholder that answers an empty body: there is no guest agent that sets or reads it |

**Estimated Metadata API similarity: ~96%**

---

## 7. Placement — `placement-api`

### ✅ Existing Features

#### Resource Provider
| Feature | Endpoint | Status |
|---|---|:---:|
| Create resource provider (optionally with `parent_provider_id`) | `POST /resource_providers` | ✅ |
| List / Show resource provider (`in_tree` and parent filters) | `GET /resource_providers` | ✅ |
| Delete resource provider | `DELETE /resource_providers/{uuid}` | ✅ |
| Heartbeat from a compute node | `GET\|POST /resource_providers/{uuid}/heartbeat` | ✅ |
| List compute nodes | `GET /compute_nodes` | ✅ |

#### Inventory
| Feature | Endpoint | Status |
|---|---|:---:|
| Set inventory (VCPU, MEMORY_MB, DISK_GB) | `PUT /resource_providers/{uuid}/inventories` | ✅ |
| Get inventory | `GET /resource_providers/{uuid}/inventories` | ✅ |

#### Resource Classes, Traits & Aggregates
| Feature | Endpoint | Status |
|---|---|:---:|
| List / show / create / delete resource class | `/resource_classes` | ✅ |
| List traits | `GET /traits` | ✅ |
| Set traits on a provider | `PUT /resource_providers/{uuid}/traits` | ✅ |
| Get a provider's traits | `GET /resource_providers/{uuid}/traits` | ✅ |
| Provider aggregates | `GET\|PUT /resource_providers/{uuid}/aggregates` | ✅ |

#### Allocations & Scheduling
| Feature | Endpoint | Status |
|---|---|:---:|
| Create an allocation (consume resources) | `POST /allocations` | ✅ |
| Get allocations per consumer (server) | `GET /allocations/{consumer_uuid}` | ✅ |
| Delete an allocation | `DELETE /allocations/{consumer_uuid}` | ✅ |
| Allocation candidates (`required` and `forbidden` trait filters) | `GET /allocation_candidates` | ✅ |
| Reshaper (atomic inventory + allocation move) | `POST /reshaper` | ✅ |
| Select a destination host | `POST /scheduler/select_destination` | ✅ |

#### Usages
| Feature | Endpoint | Status |
|---|---|:---:|
| Usage per project (quota-like) | `GET /usages` | ✅ |
| Usage per resource provider | `GET /resource_providers/{uuid}/usages` | ✅ |

#### Versions and access
| Feature | Endpoint | Status |
|---|---|:---:|
| `OpenStack-API-Version: placement X.Y` or `latest` is read (a request without the header gets 1.36, Placement itself answers 1.0); a bad header is 400, a version outside 1.0-1.36 is 406; the answer names the version used | every route | ✅ |
| Routes and parameters newer than the requested version are hidden (404) or refused (400): aggregates 1.1, resource classes 1.2, traits 1.6, `PUT` resource class 201/204 1.7, usages 1.9, allocation candidates 1.10, `POST /allocations` 1.13, `in_tree` and the parent field 1.14, `limit` 1.16, `required` 1.17, `forbidden` 1.22, reshaper 1.30 (`docs/placement.md`) | see the list | ✅ |
| Every route is gated by the central policy (22 `placement:*` actions): admin by default; a member only reads the usage of the own project; a service with the internal token passes as admin | see the list | ✅ |

### ❌ Missing Features (vs. the real Placement service)
| Feature | Notes |
|---|---|
| Microversions after 1.36 | Placement itself is at 1.39 (any-traits syntax and others); CloudX stops at 1.36 |
| Nested provider candidates, `same_subtree`, granular request groups, consumer generations | Not implemented; the candidates list is flat |

**Estimated Placement similarity: ~90%**

---

## 8. CloudX Dashboard (Web Dashboard) — `dashboard`

### ✅ Existing Features

#### AWS Console-style Shell & Navigation (Cloudscape Design System)
| Feature | Status |
|---|:---:|
| **TopNavigation bar** — identity, global search jump-to-service | ✅ |
| **Dark / Light mode toggle** in the header (persisted via localStorage) | ✅ |
| Project switcher (multi-project scope) in the utilities menu | ✅ |
| User menu (API access, access keys, roles, sign out) | ✅ |
| AppLayout + SideNavigation per service group + automatic breadcrumbs | ✅ |
| Notification Flashbar (old toasts fully migrated) | ✅ |

#### Compute Pages
| Feature | Status |
|---|:---:|
| Instances — Cloudscape Table with multi-select, filter, pagination | ✅ |
| Bulk instance state actions (start/stop/reboot/delete) | ✅ |
| Actions dropdown: pause/resume/suspend/unsuspend/rescue/crash dump/shelve/lock/resize confirm-revert | ✅ |
| Launch instance modal (flavor/image/network/keypair select) | ✅ |
| Instance detail tabs: Details / Networking / Storage / Console | ✅ |
| **noVNC console** embedded (modal + detail tab + full page); loaded from port 6080 of the server's compute node, or through the dashboard when `console_base_url` is set | ✅ |
| Live console log with 2-second auto-refresh | ✅ |
| Flavors, Key Pairs, Server Groups CRUD | ✅ |
| Hypervisors | ✅ |

#### Storage Pages
| Feature | Status |
|---|:---:|
| Volumes — table + create/extend/snapshot/detach modals | ✅ |
| Volume backup to object storage + restore from the detail page | ✅ |
| Snapshots, Volume Types (with AWS EBS presets) | ✅ |
| Object Storage: buckets, bucket types, objects | ✅ |
| File Store (NFS and SMB shares) | ✅ |

#### Networking Pages
| Feature | Status |
|---|:---:|
| Networks (network + subnet modal), Routers, Floating IPs | ✅ |
| Security Groups with a rules manager (inbound/outbound, AWS-style) | ✅ |
| Network detail tabs (Details/Subnets/Ports) | ✅ |
| Network topology graph + node inspector panel | ✅ |
| VPC peering, VPN gateways, BGP peers | ✅ |
| Load balancers: create (HTTPS with a certificate, one or two nodes, floating IP), change and delete every part (listeners, pools, members, health checks, L7 policies, certificates), statistics, move to another node (admin) | ✅ |
| DNS zones and records (create, change, import, export, find in all zones, hand to another project, reserved names for admins), reverse name of a floating IP | ✅ |
| Trunks (create with VLAN-tagged sub-ports, add and remove sub-ports, delete) | ✅ |
| QoS policies (create, add a bandwidth rule and a DSCP rule, attach to a port, delete) | ✅ |
| Subnet pools (create with prefixes and prefix lengths, delete), address scopes, network segments, RBAC policies | ✅ |

#### Platform Pages
| Feature | Status |
|---|:---:|
| Stacks and scaling groups | ✅ |
| Telemetry, alarms, billing, event logs | ✅ |
| Secrets (key manager) | ✅ |
| Kubernetes clusters, containers, databases | ✅ |
| Queues (messaging), reservations | ✅ |
| High availability (protected VMs, hosts) | ✅ |

#### Admin & Overview
| Feature | Status |
|---|:---:|
| Overview dashboard: stat cards, allocation charts, quota progress bars | ✅ |
| API Access panel (endpoint catalog from the Identity service catalog) | ✅ |
| Admin: Projects / Users / Access Keys (tabs) | ✅ |
| Role management with an inline role selector, role assignments page | ✅ |
| WebSocket live events → auto-refresh of the instances & volumes tables | ✅ |

### ❌ Missing Features (vs. the real CloudX Dashboard)
| Feature | Notes |
|---|---|
| **Console over one address** | The console pages load the noVNC client from port 6080 of each compute node (https when the node has a certificate and a key, otherwise plain http); there is no single address, and CloudX does not issue the certificates |

**Estimated CloudX Dashboard similarity: ~90%**

---

## 9. Other Services

These services exist in the repository. Each is a partial re-implementation, so none is 1:1 with its counterpart.
The linked page for each says what is and is not covered.

| Cloud service | cloudx service | What it covers | What it lacks |
|---|---|---|---|
| **Heat** | `orchestration-api` | Stacks (create, update, preview, delete), resources, events, outputs, template; conditions, functions and parameter constraints; preview and rollback of updates; drift (`stack check`); cancel; parallel creation; wait conditions; resources of network (ports included), compute, block storage, load balancer, DNS, queues, object store, file store and key manager; auto-scaling groups with scale-out and scale-in; docs/orchestration-vpc-bgp.md | Not 1:1; a run that a restart interrupts is gone on with by another instance |
| **Swift** | `object-store-api` | Buckets (private or public-read) with bucket types on an `s3` or `filesystem` driver; objects up to 5 GiB in one request and up to 1000 parts of 5 GiB, streamed; versioning with restore; lifecycle rules (expiry, old versions, unfinished uploads); buckets shared for reading or writing with projects and users; signed URLs for `GET` and `PUT`; limits per bucket, project and domain; ETag, `Range`, `HEAD`, conditional requests, user metadata, expiry (`X-Delete-At`, `X-Delete-After`), copies inside the cloud (`X-Copy-From`), listings with prefix, delimiter and marker, a policy action for every route; docs/object-store.md | The API is its own: neither the Swift nor the S3 protocol, so their clients do not work. No static websites, container sync or encryption of objects |
| **Barbican** | `key-manager-api` | Secrets (expiry, payload given later, metadata, raw `/payload`, base64 for binary), typed containers (generic, rsa, certificate) with named references, orders for AES keys and RSA key pairs, read ACLs (users of any project, project access on or off), consumers with delete protection, rotation of the master key, a policy action for every route; docs/key-manager.md | Only read ACLs (no write or delete ACL operations), no certificate orders (no CA), no quota, one store (encrypted in PostgreSQL); block-store keeps the passphrases of encrypted data volumes in it |
| **Octavia** | `load-balancer-api`, `lb-worker` | Load balancers, listeners, pools, members, health monitors, L7 policies and rules, certificates; HAProxy for L7 and OVN for L4; every change with a status and a reason, limits and timeouts per listener, allowed CIDRs, certificates in key-manager with SNI, renewal in place and warnings before they expire, TLS versions and ciphers, HTTP/2, TLS to the members, session persistence, PROXY protocol, backup members, a security group that follows the listeners, quota per project and domain, a policy action for every route, ALBs on two nodes (keepalived moves the address in 3 to 4 seconds), failover on request, statistics per listener and member; docs/load-balancer.md | Not 1:1 with Octavia's API; no Amphora servers, active-active or WAF |
| **Ceilometer / Aodh** | `telemetry-api`, `telemetry-worker` | Metrics of servers, volumes and load balancers, hourly rollups, retention, alarms (also combined) that call webhooks, publish to topics or change scaling groups; docs/telemetry-billing-events.md | Not 1:1 |
| **CloudKitty** | `billing-api`, `billing-worker` | Usage of servers, volumes, snapshots, backups, images, buckets, shares, containers, floating IPs and load balancers to the minute, prices with a history, monthly invoices (PDF/HTML), costs per day with a forecast, budgets that warn by webhook or topic; docs/telemetry-billing-events.md | Not 1:1 |
| **Panko** | `event-api` | Event log with owner, actor, filters and retention; events of users; signed webhooks per project or for the whole cloud; docs/telemetry-billing-events.md | Not 1:1 |
| **Magnum** | `k8s-engine-api` | K3s clusters in CloudX VMs, not 1:1: templates, one or three masters behind a load balancer, version upgrades node by node, node replacement, scaling that drains nodes, an autoscaler, load balancers for Services, volumes for claims, node status, quota; see docs/k8s-engine.md | No snapshots of volumes through Kubernetes |
| **Designate** | `dns-api`, `dns-worker` | BIND9 zones, recordsets of 15 types, import and export, hand-over between projects, blacklist, reverse names of floating IPs, several name servers on all controllers, DNSSEC, secondaries with keys (TSIG), copies of zones from elsewhere, automatic names, not 1:1 (no pools or shared zones); see docs/dns.md | |
| **Manila** | `file-store-api` | NFSv4 shares via NFS-Ganesha, SMB 3 shares via Samba with a password per share network, access rules that also set the security group of the address, extend and shrink, snapshots, going back to one, shares from one, quotas per project and domain, a policy action for every route, events, a reason with every error, disks on LVM or in Ceph, several nodes, and those in Ceph go on on another node when theirs is down; no Active Directory, not 1:1; see docs/file-store.md | |
| **Zun** | `container-api` | Single containers with local storage, hardened by default; restart policies, limits that change while they run, quotas, memory limit per node, private registries, commands and shells in a container, removal of unused images, events, volumes (LVM, Ceph, encrypted) and NFS shares as mounts, a policy action for every route; mounts are fixed when the container is made, not 1:1; see docs/container.md | |
| **Masakari** | `ha-api`, `ha-watchdog` | Heartbeat host monitor, notifications, evacuation that is tried again, and a self-fencing watchdog; segments, reserved nodes, a limit to how much is moved, maintenance; monitors for the services of a node and for its guests; protects servers with LVM volumes (iSCSI ACL revoked), Ceph volumes (the old client is blocklisted) and NFS volumes (the image lock and the watchdog, or a block at the NFS server that you set up), alone or mixed; a server in live migration is skipped; no IPMI/STONITH of its own, not 1:1; see docs/ha.md | |
| **Trove** | `database-api` | PostgreSQL and MariaDB on a VM or in a container; on a VM with an agent on the server for users, databases, settings, sizes and health; backups with schedules and restore; back to a point in time; replicas, a fixed address and a change of the primary by command; quota, events, a policy action for every route, not 1:1; see docs/database.md | |
| **Blazar** | `reservation-api` | Time-boxed leases of places for servers of a flavor, kept on the nodes by placement and taken with `lease_id`; they can be changed, have quotas, events and `on_end`, and unused places are billed; no host or floating IP reservations, not 1:1; see docs/reservation.md | |
| **Zaqar** | `messaging-api` | Queues with settings, delayed messages, dead-letter queues and claims; topics with queue and signed webhook subscriptions; quotas and policy (at-least-once) in PostgreSQL. Not the Zaqar API, no mail subscriptions; see docs/messaging.md | |

### Not Implemented

| Cloud service | Function | Notes |
|---|---|---|
| **Ironic** | Bare-metal provisioning | VMs only; needs servers with IPMI or Redfish, see [future-work.md](future-work.md) |
| **Cyborg** | GPUs, FPGAs and other accelerators | Needs the hardware, see [future-work.md](future-work.md) |
| **Senlin** | Clustering service | Not a service of its own: the scaling groups in `orchestration-api`, with a wanted number, template versions, zones, load balancer pools, replacement of broken servers, rolling renewal, a CPU target, schedules, webhooks and a stack resource; docs/orchestration-vpc-bgp.md |

---

## 📈 Percentage Comparison Chart

```
Service            Estimate
─────────────────────────────────────────────
Identity           ███████████████░░░░░  ~75%
Compute            █████████████████░░░  ~85%
Networking         ████████████████░░░░  ~80%
Image              ███████████████▌░░░░  ~78%
Block Storage      ████████████████▌░░░  ~82%
Metadata API       ███████████████████░  ~96%
Placement          ██████████████████░░  ~90%
CloudX Dashboard   ██████████████████░░  ~90%
```

---

## 📝 Assessment Methodology

The similarity percentage is calculated along three dimensions:

1. **API endpoint coverage** — what percentage of the main CloudX endpoints are implemented
2. **Behavioural fidelity** — whether the business logic behaves the same (response format, error codes, lifecycle states)
3. **Authentic backend** — whether real components are used (libvirt, OVN, LVM, Ceph) rather than mocks/simulations

> **Note:** The percentages are **qualitative estimates**, not a formal measurement. Some features are deliberately
> excluded (FWaaS, ephemeral disks, and so on), not because they cannot be built, but because they are outside the scope of this project.
> CloudX has hundreds of sub-features per service; cloudx focuses on the **operational happy path** that is enough
> to run real cloud infrastructure on a handful of nodes.
>
> The endpoint tables list what the code exposes. `scripts/check_feature_comparison.py` (it runs in the test suite)
> fails when a table names an endpoint that is not a route in `services/*/app`. It does not show that each endpoint
> works in every deployment; a route can exist and still be only lightly tested. The roadmap and release notes
> (`docs/releases/`) say which features were exercised on a lab.

### Deliberately Excluded Features (by design)
| Feature | Reason |
|---|---|
| Ephemeral disk | Volume-first architecture — every disk is a persistent volume |
| FWaaS | Security groups are enough |
| Multi-store image backend | File + MinIO is enough |
