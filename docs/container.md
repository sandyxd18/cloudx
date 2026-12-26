# Container (Zun-like)

Single containers on compute nodes, each with its own IP on a tenant network. Clusters are in `k8s-engine`.

## Architecture

- `container-api` (controller, port 8018): tables `ct_containers` and `ct_hosts`.
- `container-worker` (every compute node, root): polls `GET /internal/ct-agent/<host>` every 5 seconds, reconciles with Docker, then reports to `POST /internal/ct-agent/<host>/report` (status, error, the last 200 log lines).
- The host is chosen at create: a live node (heartbeat < 30 seconds), the one with the most memory left for containers. None alive: 503; none with enough memory: 409. A node gives half of its memory to containers, or `container_memory_mb`. On a [routed network](networking-rbac-scopes-segments.md#routed-provider-networks-subnets-bound-to-segments) only nodes that reach a segment of it count (with `subnet_id`, the segment of that subnet), and the container takes its address from the segment of the node it runs on; when no live node reaches one, the create is refused (409) before anything is made. When networking-api cannot say which nodes reach the network, the create is refused (503).
- Networking: containers run with `--network none`. The API creates an OVN port through networking-api (security groups apply), and the worker plugs an OVS internal port on `br-int` into the container's netns. After a restart the plumbing is redone because the PID changes. No NAT.
- Every action and every image pull runs beside the loop, so a large image or a slow stop holds up only its own container. A container whose image is still on the way can be deleted.
- A container that ends is started again, unless its restart policy says no: at once when it ran for 10 minutes, else after 10, 20, 40 seconds and so on, up to 5 minutes. Until then its status is `stopped` (exit code 0) or `error`, with the code and the time in `error`. `start` does not wait, and it also tries again what failed, such as a pull.
- Docker keeps at most 20 MB of the output of a container. Containers made before 1.0.39 keep all of it until they are made again.
- Docker is forced to `iptables:false`, `bridge:none` (`/etc/docker/daemon.json`) so the router NAT is not touched.

- An image is used from the node without asking its registry only when the worker pulled it there before without a login. Every other image is pulled again for each new container; layers that are there are not loaded twice.

## Lifecycle

- `restart_policy`: `always` (when left out), `on-failure` (only when the exit code is not 0) or `no`. A container that stays down has the status `stopped` after exit code 0, else `error`; `exit_code` has the code. `start` runs it again.
- `cloudx container update` changes the name, the CPU and memory limits and the restart policy without a restart. A limit that Docker refuses, for example less memory than the container uses, is said in `error`; the container runs on with the old one.
- When the node of a container does not answer, its status is `unknown`. `delete` then waits for the node. After 5 minutes `delete --force` removes the container without it. If the node comes back, it stops the container, takes it off the network and keeps it with its data for the operator, who removes it with `docker rm ct-<id>`.
- Quotas of a project, and of a domain: `max_containers` (20), `max_container_vcpus` (20), `max_container_ram_mb` (20480). A stopped container counts, one that is being deleted does not. `cloudx auth project quota set <project> max_containers=50`.
- Events: `container.create`, `container.error`, `container.exec`, `container.delete` ([telemetry-billing-events.md](telemetry-billing-events.md)). Policy: `container:container:*` and `container:registry:*` ([policy.md](policy.md#container)).
- In a stack: `OS::Zun::Container` ([orchestration-vpc-bgp.md](orchestration-vpc-bgp.md)).

## Private images

A registry login has a name, the address of the registry as it is in image names, a username and a password or token. The password is kept in key-manager, is never shown again, and only the node that pulls the image reads it, for as long as the pull takes.

```
cloudx container registry create work --domain ghcr.io --username bob          # asks for the password
cloudx container create app --image ghcr.io/shop/app:1 --registry work --network <net>
cloudx container registry login work --username bob                            # another password
```

- The login has to be one for the registry in the name of the image (422 otherwise), so that it goes nowhere else. For Docker Hub the address is `docker.io`.
- A login that a container uses cannot be deleted (409).
- An image that was pulled with a login is not given to a container without one: the registry decides again for each container.
- A registry whose name leads to an address that is not public is refused. For a registry in your own network, set `outbound_allowed_networks` on the nodes that run containers.
- Images that the worker pulled and that no container has used for 24 hours are removed from the node (`container_image_keep_hours`; 0 keeps them). Images that you put there yourself stay.

## Commands in a container

`cloudx container exec web` opens a shell, `cloudx container exec web -- ls -l /` runs one command and ends with its exit code. The dashboard has a Shell button. The command runs inside the limits, the capabilities and the network of the container, as the user of the image.

1. `POST /containers/{id}/exec` with `command` (`["sh"]` when left out) and `tty` answers a WebSocket link. It works once, and only within 60 seconds.
2. The link leads to port 6081 of the node, or to the dashboard when `console_base_url` is set for `container-api`, in the same way as [the console of servers](console.md#one-address-for-all-consoles-through-the-dashboard). The Shell button always goes through the dashboard, so the dashboard host has to reach port 6081 of the nodes.
3. The node hands the token to `container-api`, which says what to run and forgets the token.

- Messages are binary. The first byte says what follows: 0 input (nothing after it: the input is over), 1 output, 2 errors, 3 the end as `{"exit_code": 0}`, 4 the size of the terminal as `{"cols": 80, "rows": 24}`.
- When the connection ends, the command is ended too (SIGHUP, then SIGKILL). What it started in the background can go on.
- A node has at most 64 sessions at a time. What runs in a session counts in the memory limit of the container, its start included (a few MB each).
- `console_proxy_host`, `console_proxy_cert` and `console_proxy_key` of the node hold here too: with a certificate, port 6081 serves only `wss://`.
- Every session sends the event `container.exec`, without the command. To forbid it, narrow the action `container:container:exec`.

## Security

No `--privileged`, host mounts or host network. Always `--cap-drop ALL` (only CHOWN, DAC_OVERRIDE, FOWNER, SETUID, SETGID, NET_BIND_SERVICE are added back), `no-new-privileges`, `--pids-limit 256`, and CPU (0.1-4) and memory (64-4096 MB) limits are required. The image is validated with a regex, and the command is passed as an argument list (no shell).

## Configuration

Controller: `container_api_url`. Every worker node, in `/etc/cloudx/container-worker/container-worker.conf` (with `[DEFAULT]`): `container_api_url`, `container_host` (the same as `node_name`), and if you want `container_memory_mb` (half of the node's memory when left out) and `container_image_keep_hours` (24). `install-systemd.sh` installs Docker only on nodes that have `container_host`.

## CLI

```
cloudx container create web --image nginx:1.27 --network <net> --cpu 0.5 --memory 128 --env A=1 --command sleep --command 10
cloudx container create job --image busybox:1.36 --network <net> --restart-policy no --command echo --command hi
cloudx container update web --cpu 1 --memory 512
cloudx container list | show | start | stop | restart | logs | delete
```

## Limits

Block-store volumes, published ports and floating IPs, and image builds do not exist yet. Pulling an image needs internet from the node. A new container has no network for a few seconds until the worker plugs it in, so a process that uses the network right at start can fail.
