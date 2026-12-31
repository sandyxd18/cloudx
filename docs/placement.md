# Placement API: versions and access

`placement-api` (port 8006 behind nginx) keeps the capacity of the compute nodes (resource providers, inventories, traits, aggregates) and the allocations of the servers. `compute-api` claims capacity through its `/internal/...` routes; everything below is about the public routes.

## Microversions

The request header `OpenStack-API-Version: placement X.Y` chooses the behaviour, as in OpenStack Placement:

| Header | Result |
|---|---|
| `placement 1.17` | version 1.17 |
| `placement latest` | 1.36 |
| `compute 2.1, placement 1.17` | the `placement` entry is used, the rest is ignored |
| none, or only other services | **1.36** |
| `placement`, `placement abc`, `placement 1`, `placement 1.05` | `400` |
| `placement 0.9`, `placement 2.0`, `placement 1.37` | `406`, the answer names the range 1.0 to 1.36 |

Every answer carries `OpenStack-API-Version: placement <version used>` and `Vary: OpenStack-API-Version`. Error bodies are `{"detail": "...", "errors": [{"status": ..., "title": ..., "detail": ...}]}`.

Two differences from OpenStack: a request without the header gets the latest version here (OpenStack answers 1.0), because the CloudX clients send no header and use everything; and the newest version is 1.36 (OpenStack is at 1.39: any-traits syntax and other newer fields are not implemented).

What exists at each version (the numbers are those of the OpenStack microversion history):

| From | What |
|---:|---|
| 1.1 | `GET\|PUT /resource_providers/{uuid}/aggregates` |
| 1.2 | `/resource_classes` |
| 1.6 | `/traits`, `/resource_providers/{uuid}/traits` |
| 1.7 | `PUT /resource_classes/{name}` answers `201` for a new class and `204` (no body) for one that exists; below 1.7 it answers `201` with `created: false` |
| 1.9 | `GET /usages` |
| 1.10 | `GET /allocation_candidates` |
| 1.13 | `POST /allocations` |
| 1.14 | `in_tree` and `parent_provider_id` filters of `GET /resource_providers`, and the `parent_provider_id` field in providers (a provider cannot be created with a parent below 1.14) |
| 1.16 | `limit` of `allocation_candidates` |
| 1.17 | `required` (traits) of `allocation_candidates` |
| 1.22 | `forbidden` (traits) of `allocation_candidates` |
| 1.30 | `POST /reshaper` |

A route below its version answers `404`; a parameter below its version answers `400` that names the version it needs. Routes that only CloudX has (`/compute_nodes`, `/scheduler/select_destination`, the heartbeat, `/internal/...`) do not depend on the version.

```
curl -s -H "X-Auth-Token: $TOKEN" -H "OpenStack-API-Version: placement 1.22" \
  "http://placement.example:8006/allocation_candidates?resources=VCPU:2,MEMORY_MB:2048&forbidden=HW_CPU_X86_AVX2"
```

## Which nodes are there

Every compute-worker reports to placement every 10 seconds: running VMs, CPU and memory of the node. A node that is silent for 60 seconds (`placement_node_down_seconds` in `placement-api.conf`) is `down` in `GET /compute_nodes`, in `cloudx hypervisor list` and on the Hypervisors page, and it gets no new servers, no moved ones and no new places of a lease until it reports again. A worker whose libvirt does not answer sends no report. What is on the node stays as it is: only [instance HA](ha.md) or an operator moves servers away.

- When no node is left, creating a server answers `409 No valid host`, with the number of nodes that do not answer. After an outage of the whole control plane that can last some 10 seconds, until the nodes have reported again.
- A resize where the server is, and the return of a claim after a failed live migration, do not need an answer of the node.
- `unknown` is a node that never reported: its compute-worker is older than 2.0. It is used as before, so the controllers can be upgraded first.

## Who may call what

Every route is gated by the central policy (`docs/policy.md`, section placement):

- Admin by default: providers, inventories, traits, aggregates, resource classes, allocations (including reading `GET /allocations/{consumer}`), candidates, `select_destination`, the reshaper and the heartbeat. A member gets `403 Policy does not allow placement:...`. Until 2.0 these reads were open to every member; scripts of project members that read them must be given an admin, or the operator opens one action in `/etc/cloudx/policy.yaml`, for example `"placement:compute-node:list": "@"`.
- `GET /usages` (`placement:usage:list`): any member, for the own project. `?project_id=` of another project answers `403 admin role required`; an admin reads any project.
- A service that holds the internal token (`X-Internal-Token`) passes as the admin: compute-api reads `migration-candidates` this way. The slots of leases (`/internal/leases`, see [reservation](reservation.md)) are for reservation-api only.

`cloudx hypervisor list|show` and `cloudx placement provider-list|provider-show` need an admin; `cloudx placement usage` works for members. The dashboard page Hypervisors is an admin page.
