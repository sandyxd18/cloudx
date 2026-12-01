# Address scopes, subnets from pools, network segments and RBAC policies

All four are in networking-api. Segments are admin-only; the others follow the usual project rules.

## Subnet pools and subnets taken from them

`POST /subnetpools` `{name, prefixes, default_prefixlen, min_prefixlen, max_prefixlen, shared, address_scope_id}` now checks the
prefixes (valid CIDRs, all of one IP version). `GET` shows `ip_version` and `address_scope_id`.

`POST /subnets` takes `subnetpool_id` (id or name of a pool the project can see) instead of a `cidr`:

| Body | Result |
|---|---|
| `{subnetpool_id}` | the first free block of the pool's `default_prefixlen` |
| `{subnetpool_id, prefixlen}` | the first free block of that length (400 outside the pool's min and max, or larger than every prefix; 409 when the pool is full) |
| `{subnetpool_id, cidr}` | that CIDR, if it lies inside a prefix and overlaps no subnet already taken from the pool (409) |

A subnet from an IPv4 pool with no gateway gets its first host as gateway. A pool with subnets cannot be deleted (409) or moved to
another address scope; a deleted subnet gives its block back. The subnet shows `subnetpool_id`.

## Address scopes

`/address-scopes` `{name, ip_version: 4|6, shared}` (`PUT` renames or changes `shared`; only the owning project or an admin).
A pool joins a scope with `address_scope_id` on create or `PUT /subnetpools/{id}`; its prefixes must match the scope's IP version
and overlap no other pool of the scope (409). A scope with pools cannot be deleted. A network shows `ipv4_address_scope` and
`ipv6_address_scope`: the scope its subnets' pools share, `null` when a subnet has no pool, no scope or another one.

What it does not do: OVN routing is unchanged, so subnets of one scope are not treated differently from others (no scope-based
NAT exemption). The scope is a record and a guard against overlapping pools.

## Network segments

`/segments` (admin) `{network, network_type: flat|vlan|geneve, physical_network, segmentation_id, name}`.

| Type | physical_network | segmentation_id | In OVN |
|---|---|---|---|
| `vlan` | required | 1-4094, required | localnet port `<network>-seg-<id8>`, `tag_request=<id>`, `network_name=<physical_network>` |
| `flat` | required | none | the same localnet port, untagged |
| `geneve` | none | optional, 1-16777215 | nothing (the overlay is what every network uses) |

A physical network and segmentation id can be used once across all networks (409); one flat segment per physical network. When
OVN refuses, nothing is stored. Deleting a segment or its network removes the port. A network shows its extra segments as
`segments` to an admin and `null` to everyone else.

The physical network must have an `ovn-bridge-mappings` entry on the chassis that should reach it; a segment does not create
the mapping. A subnet cannot be bound to a segment (routed provider networks are not supported).

## RBAC policies

`/rbac-policies` `{object_type, object_id, action, target_project}`. `object_type` is `network` (the default), `qos_policy`,
`subnetpool` or `address_scope`; `object_id` is an id or a name:

- `access_as_shared`: `target_project` (a project id, or `*` for all) may see the network and create ports on it. A `*` entry also
  makes the network show `"shared": true`.
- `access_as_external`: only on an external network. An external network with no such entry stays open to everyone, as before; once it
  has one, only the owner, an admin, and the targets (or everyone, for `*`) see it.

Only the owner of the network or an admin creates, changes (`PUT` `{target_project}`) or deletes entries (403 otherwise; 404 for a
network the caller cannot see). Removing or moving an `access_as_shared` entry is refused (409) while its target project has ports
on the network and no other entry or the `shared` flag still covers that project. The owner, the target and an admin list and show
the entries. Deleting a network removes its entries.

### QoS policies, subnet pools and address scopes

Only `access_as_shared` applies to these (`access_as_external` is for networks: 400). It is the targeted form of the `shared` flag:
the target project (or every project, for `*`) sees the object in its list and by id or name, and can use it, without the object
showing `"shared": true`.

| Object | What the target project can do with it |
|---|---|
| `qos_policy` | attach it to a port, a network, a floating IP or a router, and read its rules; not change the rules or delete it |
| `subnetpool` | create a subnet from it (`subnetpool_id`); not change or delete it |
| `address_scope` | put its own subnet pool in it; not change or delete it |

Changing a shared object stays with its owner and admins, as with the `shared` flag. Removing or moving an entry is refused (409)
while its target project still uses the object (a port, network, floating IP or router with the policy; a subnet from the pool; a
pool in the scope) and no other entry, `*` entry or the `shared` flag covers that project. Deleting the object removes its entries.

Limits: security groups have no sharing at all (no `shared` flag), so they are not offered. The subnets of a network shared this way
stay hidden from the other project, as with the `shared` flag (so a project cannot attach another project's subnet to its router).

## CLI

```
cloudx address-scope create scope-a --ip-version 4 --shared
cloudx subnet-pool create pool-a --prefix 10.0.0.0/8 --default-prefixlen 24 --address-scope scope-a
cloudx subnet-pool set-address-scope POOL_ID scope-a      # or unset-address-scope POOL_ID
cloudx network-segment create --network net1 --type vlan --physical-network physnet1 --segmentation-id 100
cloudx network-segment list --network net1
cloudx rbac create --network net1 --action access_as_shared --target-project '*'
cloudx rbac create --qos-policy gold --target-project PROJECT_ID      # also --subnet-pool, --address-scope
cloudx rbac list
```

`cloudx subnet-pool delete`, `network-segment delete` and `rbac delete` take the id of the object. Subnets are made from a pool with the
API (`subnetpool_id`); the dashboard and `cloudx subnet create` do not offer that yet.

