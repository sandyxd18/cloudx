# Metadata: who the VM is comes from compute's port records

Date: 2026-12-06. Status: approved by Sandy on 2026-12-06 (with point 4), built on branch `feat/metadata-extra-ports`.

## Why

- A port added to a running server (`cloudx server port add`) has no `device_id`, so metadata through that interface
  is answered 404 in both modes.
- Both proxies (router mode on the controller, the localport agent on compute nodes) send `X-Instance-ID` taken from the
  port's `device_id`, and metadata-api believes it first. A user can set `device_id` and `device_owner` when creating a
  port, so the instance a request is answered for must not come from those fields.
- A user can create ports with `device_owner = network:distributed`, which the port quota does not count.

## Approaches

1. **Compute decides from its own records** (chosen): the proxies send the ids of the ports that may have sent the
   request; compute answers only when exactly one live server has one of them as its first or an added port. Fixes the
   trust problem and serves added ports in one change.
2. Compute sets `device_id` on an added port: still trusts a field users can set, and changes the port delete guard and
   the orphan purge.

## Design

- **networking-api** `GET /internal/ports/by-address?ip=[&network=]` answers `{"ports": [ids]}` (404 when empty): every
  port of the network (every network, when none is given: router mode has no network context) that holds the address,
  metadata ports left out, plus every port with an allowed address pair covering the address, when the address lies in
  a subnet of that port's network. The subnet condition keeps a wide pair (0.0.0.0/0) from blocking other networks.
- **Port create**: a `device_owner` starting with `network:` only for an admin or a service call (403 otherwise).
- **Agent and router-mode proxy** send `X-Port-ID` with the comma-separated ids, never `X-Instance-ID`; no port, no
  request upstream (404). The router-mode proxy uses the endpoint above instead of reading the whole port list.
- **metadata-api**: when the trusted proxy names ports, the lookup is by those ports only, no fallback to an address or
  an instance id.
- **compute** `metadata-lookup?port_id=a,b`: the live servers whose `port_id` or `extra_port_ids` holds one of them;
  exactly one, or 404. Unattached ports drop out, so they do not make an address ambiguous.

Rolling upgrade: upgrade compute-api and metadata-api together with networking-api; an old compute-api gets a list it
does not match and answers 404 (no wrong answer). Agents still go first, as documented.

## Tests

Unit: added port served (localport and router); a port created with another server's `device_id` gets nothing; same
address in two networks (router) 404; a pair covering an address in its own subnet makes it ambiguous, a wide pair
outside does not; unattached port does not make an address ambiguous; `network:` owner refused for users. Lab: a guest's
added NIC reads its own instance-id in both modes; a spoofed `device_id` port gets 404.
