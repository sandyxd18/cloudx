# Container service (Zun-like) - design

Phase 2 of 4. Single containers on compute nodes, not clusters (k8s-engine covers those). Docker runtime.

## Components

- `container-api` (controller, port 8018): table `ct_containers`, migration `container_0001`, registry entry `container`. Config keys `container_api_url`. Unit `cloudx-container-api`.
- `container-worker` (every compute node, root): polls `GET /internal/ct-agent/<host>` every 5 s, reconciles with Docker idempotently, reports state and logs to `POST /internal/ct-agent/<host>/report`. Also posts a heartbeat. Unit `cloudx-container-worker`, `KillMode=process`. `install-systemd.sh` installs `docker.io` only on nodes that run the worker and writes `/etc/docker/daemon.json` with `iptables:false`, `bridge:none`.
- Host choice at create: the live host (heartbeat within 30 s) with the fewest containers. No live host: 503.

## Network

Container runs with `--network none`. The API creates an OVN port on the tenant network through networking-api (with security groups, default group if none). The worker adds an OVS internal port on `br-int` (iface-id = that port), moves it into the container netns (`docker inspect` PID, `ip netns attach`), sets MAC, IP, gateway. Re-plumbed after every start (PID changes). No NAT: tenant security groups apply like for a VM. DNS from the subnet `dns_nameservers`, written to a generated resolv.conf mounted read-only.

## API

`POST /containers`, `GET /containers`, `GET /containers/{id}`, `DELETE /containers/{id}` (202), `POST /containers/{id}/start|stop|restart`, `GET /containers/{id}/logs`.
Create body: `name`, `image`, `network_id`, optional `subnet_id`, `command` (list of args), `env` (map), `cpu` (0.1-4), `memory_mb` (64-4096), `security_group_ids`.
Status: `creating`, `running`, `stopped`, `error`, `deleting`. Name unique per project (409). Visibility and ownership via `shared.domain` like file store.
Logs: the worker attaches the last 200 lines (max 16 KB) to each report; the API serves the last stored copy.

## Security

No `--privileged`, no host mounts, no host network or PID, always `--security-opt no-new-privileges`, `--pids-limit 256`, `--cap-drop ALL`, mandatory CPU and memory limits. Image matched by an anchored regex (`\Z`), env names by `[A-Za-z_][A-Za-z0-9_]*`, command passed as an argv list, never via a shell. Only the API sets the container name (`ct-<id>`); user text never reaches a command line unquoted.

## Deferred (listed in release notes)

Exec, block-store volumes, published ports and floating IPs, image build, private registries, restart policy, resize, interactive console, image pull progress. Pull needs internet from the node.

## Tests

Pure: validation (`shared/ct_validate.py`), reconcile plan (`container_worker/app/plan.py`). API with a fake networking client. CLI. Lab proof: nginx container with a tenant IP reachable from a VM; the same blocked by a security group; restart keeps the IP; delete leaves no netns, OVS port, OVN port or docker container.
