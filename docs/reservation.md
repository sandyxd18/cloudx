# Reservation (Blazar-like)

A lease keeps places for servers of one flavor on the nodes, for a time. While it runs nobody else gets these places, and a server of the project takes one by naming the lease.

## How it works

- `reservation-api` (controller, port 8023), table `rsv_leases`. One of its processes, the leader, looks after the leases: every 5 seconds it starts and ends those that are due, every 30 seconds it looks at the ones that run. Another process takes over when the leader is gone.
- A lease is flavor x `amount`; `vcpus` and `ram_mb` are computed at creation and stored, so a flavor that changes later does not change the lease.
- **At the start** `placement-api` makes one slot for each server of the lease: an allocation on a node, chosen as for a server (most free memory, nodes that are enabled and that the flavor may use). The scheduler sees a slot as room in use.
- **A server with `lease_id`** takes over a slot, node included, in one transaction. It has to belong to the project of the lease and have its flavor. Without a free slot the answer is 409, even when there is room elsewhere. The quota of the project counts as for any server.
- **A server that is deleted or shelved** gives its slot back to the lease. Unshelve takes a slot again if there is one, else an ordinary place. A server that moves to another node takes the room along; when that node is full it changes places with a slot there.
- **At the end** the free slots go. Servers that run stay, as ordinary servers, unless the lease has `on_end: delete`: see [The end](#the-end).
- A slot on a node that is disabled or down is moved to another node, if one has room.

### Status

| Status | Meaning |
|---|---|
| `pending` | not started |
| `starting` | due; the slots are made within seconds, or when placement and compute answer again |
| `active` | room for all servers is kept |
| `partial` | the nodes have room for some only; `held` and `reason` say how many. Tried again every 30 seconds. Servers of others are not touched |
| `expired` | ended |

### Admission

A new lease is accepted when the nodes, one by one, can hold its servers together with all other leases of the same time. Two nodes with 12 GB free do not hold a server of 16 GB. The check rehearses what placement does: each server goes to the node with most free memory when its lease starts.

- A lease that starts **within 24 hours** is counted beside the servers that run now. For a later one only leases count, because nobody knows which servers will still be there. So a later lease can turn out `partial`.
- Nodes that are disabled or down now do not count.
- Limits: at most 30 days, `start_at` not in the past (now when left out), `amount` 1 to 100. A time without an offset is UTC.
- Quotas of a project, and of a domain: `max_leases` (10) and `max_lease_instances` (20), the servers of all its leases together. Leases that ended do not count. The servers themselves count for the quotas of compute.
- On PostgreSQL an advisory lock admits one lease at a time.

### Changes

`PATCH /leases/{id|name}` changes `name`, `end_at`, `amount` and `on_end`, also while the lease runs. The start and the flavor stay.

- A later end or more places are checked like a new lease: 409 when the nodes have no room, or when a lease that comes after it would lose its place.
- Fewer places drop free slots. The answer is 409 when more servers have a place than would be left.
- A lease that ended cannot be changed.
- A `partial` lease can only be made longer with an `amount` that the nodes have room for.

### The end

| `on_end` | What happens to the servers that have a place |
|---|---|
| `keep` (default) | They run on as ordinary servers |
| `delete` | They are deleted **with their root volumes**, as when a member of the project runs `cloudx server delete` |

- The event `lease.before_end` comes an hour before the end, and says which of the two it will be.
- Only servers with a place at that moment are deleted. A server that is shelved, or left the lease through a resize, stays.
- A locked server, or one that is being moved, is tried again for 10 minutes and then stays as an ordinary server.
- When compute does not answer, the lease ends later: it is tried again until it works.
- Deleting a lease never deletes servers.

### Events

`lease.create`, `lease.update`, `lease.start`, `lease.error`, `lease.before_end`, `lease.end`, `lease.delete` ([telemetry-billing-events.md](telemetry-billing-events.md)). Webhooks and topics can use them. The leader sends the ones of the clock after it has done the work; one that dies in between leaves the event out.

### Billing

Places without a server are charged as `vcpu` and `ram`, at the price of a running server of that size, from the start of the lease to its end. Nobody else can use them. A place with a server is not charged: the server is.

## API

```
POST   /leases   {"name","flavor","amount","start_at","end_at","on_end"}      GET /leases   GET /leases/{id|name}
PATCH  /leases/{id|name}   {"name","end_at","amount","on_end"}
DELETE /leases/{id|name}          (also while it runs: its free slots go, its servers stay)
GET    /capacity?start=&end=      (total, used by servers outside leases, peak reserved, free; of the whole cloud)
```

Policy: `reservation:lease:*` and `reservation:capacity:show` ([policy.md](policy.md)).

A lease has `held` (places on the nodes) and `used` (those with a server); `servers` lists the servers while it runs.

`POST /servers` of compute takes `lease_id` (id or name). In a stack: `lease_id` of `OS::Nova::Server`, or `scheduler_hints: {reservation: ...}`; the lease itself is `OS::Blazar::Lease` ([orchestration-vpc-bgp.md](orchestration-vpc-bgp.md)).

## CLI

```
cloudx reservation create weekend --flavor small --amount 3 --start 2026-11-01T08:00 --end 2026-11-03T08:00
cloudx server create web --image ubuntu --flavor small --network net --lease weekend
cloudx reservation update weekend --end 2026-11-04T08:00 --amount 4 --on-end delete
cloudx reservation list | show | delete | capacity
```

Dashboard: the Reservations page (Compute), and the Reservation field of the launch form when a lease for the chosen flavor runs.

## Configuration

`reservation_api_url`, `compute_api_url`, `placement_api_url` and `auth_api_url` in `cloudx.conf`. compute-api, orchestration-api and billing-worker need `reservation_api_url` too. Events go over RabbitMQ (`rabbitmq_url`).

## Upgrading

Schema changes in `reservation`, `placement`, `compute` and `auth`. Update `placement-api` before `reservation-api`, and `billing-api` before `billing-worker`. A lease that runs during the upgrade gets its room from then on, as far as there is any.

**Leases cost something from the upgrade on**: their places without a server are charged at the active prices of `vcpu` and `ram`. Tell the projects that have leases, or give them a price of their own first. A project with more than 10 leases, or leases for more than 20 servers, keeps them and cannot add.

## Limits

- The start and the flavor of a lease cannot be changed.
- No reservation of physical hosts or floating IPs, and no server is stopped to make room for a lease.
- A server of a lease that is resized leaves the lease: it needs an ordinary place on its node beside its slot, which stays with the lease. A revert takes it back; a confirm ends it.
