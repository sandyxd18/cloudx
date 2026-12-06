# Metadata localport as the default

Date: 2026-12-06. Status: approach chosen by Sandy on 2026-12-06 (every cloud switches, upgraded ones included).

## Why

`metadata_mode = localport` (metadata answered on the compute node the guest runs on) shipped opt-in in 1.0.24, as
planned: one release opt-in, then the default. The `router` mode serves one host only; on a cloud with more than one
compute node guests time out on `169.254.169.254` and get their keys from the config drive alone.

## Approaches

1. **Default in the code becomes `localport`** (chosen): new and upgraded clouds switch when networking-api restarts,
   unless `metadata_mode = router` is set. One meaning of "default"; multi-node clouds get metadata without a step.
2. `metadata_mode = localport` only in `cloudx.conf.sample`, which is used on the first install: upgraded clouds keep
   `router` until an admin switches. Safer, but old clouds keep the broken path and the default depends on when a cloud
   was installed.

## Design

- `services/networking/app/config.py`: `metadata_mode()` returns `localport` when `METADATA_MODE` is unset or empty;
  `router` only when set to `router`. Any other value stays `router`, as today (no new validation).
- Nothing else in the code changes: `bootstrap_metadata_ports()` already gives every existing IPv4 subnet with DHCP its
  metadata port and DHCP route at start, and removes the route again in `router` mode. `cloudx-metadata-agent` already
  ships in `cloudx-metadata-proxy` and runs on every compute node.
- Tests: the router-mode tests set `METADATA_MODE=router` instead of unsetting it; a new test pins the default.
- Docs: `metadata-proxy.md` (on by default, how to keep or go back to `router`), and the lines that still call metadata
  single-host (`quickstart.md`, `troubleshooting.md`, `SECURITY.md`, the HA tutorial).
- What an upgrade does, written in `metadata-proxy.md` for the release notes: at the restart of networking-api each IPv4
  subnet with DHCP takes one address for its metadata port and gets DHCP option 121; guests use the new path from their
  next lease renewal (one hour at most). Compute nodes need `cloudx-metadata-proxy` 1.0.24 or newer, with
  `cloudx-metadata-agent` running, before the controllers (the 1.0.24 order already says compute first). A subnet with
  no free address gets no metadata port; networking-api logs it and the other networks go on. Routers made in `router`
  mode keep their `169.254.169.254` route; it does no harm.

## Tests

Unit: default is `localport`; `router` set explicitly still makes no port and keeps the router route.
Lab (the lab runs `router` with no `metadata_mode` line): install the branch packages without touching the conf;
existing networks get their metadata ports, vm-a and vm-lvm get their own instance id after a lease renewal, a new VM
gets metadata at boot; `metadata_mode = router` set and networking-api restarted removes the DHCP route; the line removed
again, the lab stays on the new default.
