# CLI user guide

`cloudx` is the command line client for CloudX. It is installed with the `cloudx-cli` package (on its own, on any machine that can reach the auth API) and with every controller. This guide covers logging in, the commands you use most, and one end-to-end example. Every command below is checked against the CLI's own command tree by `scripts/check_doc_commands.py` (it runs in the test suite).

Use `-h` or `--help` on the root command or on any group to see the exact options:

```bash
cloudx --help
cloudx server --help
cloudx server create --help
```

Output is a table by default; `-o json` prints JSON (`cloudx -o json server list`). `-p/--profile` selects another set of credentials.

## 1. Logging in

Interactive login asks for the password, checks it against the auth API, and saves an access key in `~/.cloudx/credentials`:

```bash
cloudx auth login --username admin --auth-url http://<controller>:8005
```

For scripts, environment variables work without a saved login:

```bash
export CLOUDX_AUTH_URL=http://<controller>:8005
export CLOUDX_USERNAME=admin
export CLOUDX_PASSWORD='<password>'
```

If you have an access key (created in the dashboard or with `cloudx auth access-key create`), `cloudx auth configure` stores it, or set `CLOUDX_ACCESS_KEY_ID` and `CLOUDX_SECRET_ACCESS_KEY`.

`cloudx auth login --auth-url` also saves the address in `~/.cloudx/config`, so later commands find the auth API without `CLOUDX_AUTH_URL`; the variable wins when both are set.

After login the CLI learns every service URL from the service catalog. To force one service to another address, set `CLOUDX_<SERVICE>_URL`, for example `CLOUDX_COMPUTE_URL`.

## 2. Command cheat sheet

### Identity (`auth`)

```bash
cloudx auth project list
cloudx auth user list

# Domains: a domain admin manages only its own domain (the system admin creates the domain's projects)
cloudx auth project create web --domain d1
cloudx auth user create alice --email a@example.com --project web --role member
cloudx auth user create bob --email b@example.com --project web --domain-admin

cloudx auth user set alice --password 'NewPassword123!'
cloudx auth access-key create

cloudx auth appcred rotate alice ci --grace-seconds 300   # new secret, shown once; the old one works for 5 more minutes
```

`auth appcred` has only `rotate`. Creating, listing and deleting application credentials, tokens with a domain or system scope and trusts are API calls: see [identity.md](identity.md). There is no CLI group for quotas; they are managed through the APIs.

### Compute (`server`, `flavor`, `keypair`, `server-group`)

```bash
cloudx flavor list
cloudx keypair create my-key                    # writes the private key to my-key.pem
cloudx image list                             # 50 a page; when there are more it prints the command for the next page (--limit N --marker ID)

cloudx server create web-1 --image ubuntu --flavor small --network app-net --key-name my-key --security-group web-sg
cloudx server create web-2 --image ubuntu --flavor small --network app-net --network db-net   # one NIC per --network, the first is the primary (multi-network.md)
cloudx server create web-3 --image ubuntu --flavor small --network app-net --volume-type ceph --encrypted-root   # LUKS root disk (storage-backends.md)
cloudx server create web --image ubuntu --flavor small --network app-net --count 3   # web-1, web-2, web-3: all three or none
cloudx server create job --image ubuntu --flavor small --network app-net --min-count 2 --max-count 10   # as many as the quota and the nodes allow, at least 2
cloudx server dump-create web-1   # NMI to the guest, which must be set up to write a dump (libvirt.md#crash-dumps)
cloudx server list
cloudx server show web-1
cloudx server console web-1                     # serial console, Ctrl+] to leave
cloudx server console-url web-1                 # VNC info and the browser console link (console.md)
cloudx server logs web-1
cloudx server stop web-1                        # --force cuts the power
cloudx server start web-1
cloudx server reboot web-1
cloudx server resize web-1 --flavor medium       # the server then waits in VERIFY_RESIZE
cloudx server confirm-resize web-1              # keep the new size
cloudx server revert-resize web-1               # or go back to the old one
cloudx server live-migrate web-1 --host comp02  # admin: move a running server to another node (live-migration.md)
cloudx host drain comp01 --dry-run              # admin: plan for emptying a node; without --dry-run it moves the servers
cloudx host enable comp01                       # put a drained node back in service
cloudx server delete web-1
```

A server that nobody confirms or reverts is confirmed by `cloudx-reaper` (it runs on the controller) once it has been in `VERIFY_RESIZE` for `RESIZE_CONFIRM_WINDOW_SECONDS`, 86400 (24 hours) by default. The reaper calls `confirmResize` as the admin, once per pass, so the confirmation can come up to `reaper_interval` (600 seconds by default) after the window. Set `resize_confirm_window_seconds` in `/etc/cloudx/reaper/reaper.conf` (`[DEFAULT]`) to change the window; `0` turns the sweep off, and `reaper_dry_run = true` only logs `would confirm resize <id>`. A server that is already in `VERIFY_RESIZE` when the compute schema is upgraded (`cloudx-manage db sync`) gets a full window from the upgrade. A server that an older version left `ACTIVE` with a rollback snapshot is not touched.

`cloudx server live-migrate` and `cloudx host drain` need the ssh setup between the compute nodes and are explained in [live-migration.md](live-migration.md). `drain` disables the node, moves its servers one at a time (live for running ones, cold for stopped ones), skips what cannot move (also a server with a local LVM volume on that node), exits non-zero when anything was skipped, and leaves the node disabled until `cloudx host enable`.

Server names are unique within a project; another project may use the same name. A command that takes a server name
looks in your own project first, then in the other projects you may see, and answers 409 `several servers are named
'X'; use the id` when that leaves more than one.

A keypair belongs to the user who made it, as in OpenStack: other users, in your project or another, do not see it
and cannot use or delete it, and each user may have their own `my-key`. An admin works on another user's keypairs
with `--user USER_ID` (`keypair list|show|delete`, and `keypair create|import --user USER_ID --project PROJECT_ID`);
a domain admin may do the same for keypairs made in its domain's projects. See [keypair.md](keypair.md).

Every server boots from a root volume; `--volume-size` sets its size in GB. `--ipv6` also gives the server an IPv6 address (see [IPAM](ipam.md#ipv6)). `cloudx hypervisor list` shows the compute nodes and `cloudx placement provider-list` their capacity.

### Networking (`network`, `subnet`, `router`, `floating-ip`, `security-group`)

```bash
cloudx network create app-net
cloudx subnet create app-subnet --network app-net --cidr 10.10.0.0/24 --gateway 10.10.0.1 --dhcp
cloudx router create app-router
cloudx router add-interface app-router --subnet app-subnet
cloudx router set-gateway app-router public-net

cloudx floating-ip create public-net
cloudx floating-ip associate <floating-ip> --server web-1 --router app-router
cloudx floating-ip disassociate <floating-ip>

cloudx security-group create web-sg -d "web and ssh"
cloudx security-group rule add web-sg --direction ingress --protocol tcp --port 22 --remote-ip 0.0.0.0/0
cloudx security-group rule add web-sg --direction ingress --protocol tcp --port-range-min 80 --port-range-max 443 --remote-ip 0.0.0.0/0
cloudx security-group show web-sg
```

The external network is created once by the admin: [../SETUP.md](../SETUP.md) section 6.

Connecting networks:

```bash
cloudx vpc-peering create dev-to-prod --requester router-dev --accepter router-prod
cloudx bgp-peer list                            # see bgp-dynamic-routing.md
cloudx vpn ikepolicy create ike-1 --auth-algo sha256 --enc-algo aes-256
cloudx vpn ipsecpolicy create ipsec-1 --auth-algo sha256 --enc-algo aes-256
cloudx vpn connection create branch1 \
    --router app-router \
    --peer-address 198.51.100.20 --peer-id 198.51.100.20 \
    --peer-cidr 10.200.0.0/16 \
    --psk 'a-long-shared-secret' \
    --ikepolicy ike-1 --ipsecpolicy ipsec-1
```

### Block storage (`volume`, `volume-type`, `snapshot`, `backup`)

```bash
cloudx volume-type list
cloudx volume create data-1 --size 20 --type gp2
cloudx volume attach data-1 --server web-1
cloudx volume detach data-1
cloudx volume extend data-1 --size 40
cloudx volume create secret-1 --size 20 --encrypted               # LUKS, key in key-manager
cloudx volume retype data-1 gp3 --encrypt                          # detached, no snapshots: copied into an encrypted volume
cloudx volume snapshot data-1 --name data-1-snap
cloudx snapshot list
cloudx volume backup data-1 --name data-1-backup   # full backup to object storage

# A replica on the LVM of another node, on Ceph or on NFS (docs/storage-backends.md#volume-replication)
cloudx volume enable-replication data-1 --target-type gp2 --target storage-02 --interval 15
cloudx volume enable-replication data-2 --target-type ceph-rbd
cloudx volume set-replication data-1 --no-interval
cloudx volume sync-replication data-1              # only the chunks that changed; --full for all
cloudx volume failover data-1                      # detached volumes; --force after a failed sync
cloudx volume disable-replication data-1
```

Volume types are created by the admin; see `cloudx volume-type create --help` for the examples.

Volume groups snapshot several volumes together (see docs/storage-backends.md):

```bash
cloudx volume-group create db --volume-type gp2 --volume data-1 --group-type consistency
cloudx volume create data-2 --size 20 --type gp2 --group db
cloudx group-snapshot create db --name db-nightly            # every volume of the group, at one moment
cloudx volume-group create db-copy --from-group-snapshot db-nightly
cloudx group-snapshot delete db-nightly
cloudx volume-group delete db-copy --delete-volumes
cloudx group-type list                                       # admins: group-type create|set|delete
```

Names of volumes, snapshots, volume groups and group snapshots are unique within a project. Another project may
use the same name. A command that takes a name looks in your own project first, then in the other projects you may
see (a domain admin sees the domain's projects, the admin sees all). When that leaves more than one, the command
answers 409 `several volumes are named 'X'; use the id`. Volume type names are unique in the whole cloud.

### Images and objects (`image`, `object-store`)

```bash
cloudx image upload ubuntu --file ./ubuntu.qcow2 --disk-format qcow2
cloudx image set ubuntu --property os_distro=ubuntu    # --unset KEY removes one
# signed images: --property img_signature*=... at upload, trusted certificates at server create (image-signing.md)
cloudx object-store list
cloudx object-store --help                        # buckets, objects, sharing, signed URLs, limits (object-store.md)
```

Image names are unique within a project. A name looks in your own project first, then at public images, then at
images shared with you. Two images of the same name at the same step give 409 (`use the id`).

### Secrets (`secret`, `secret-container`)

```bash
cloudx secret create luks-key --payload 'my-passphrase' --type passphrase
cloudx secret create image-ca --type certificate --payload-file ca.crt
cloudx secret list
cloudx secret show luks-key
cloudx secret-container create cert-bundle --type certificate --secret <secret-id>
```

### Kubernetes (`k8s-template`, `cluster`)

```bash
cloudx k8s-template create k3s-default --image k3s-ubuntu \
    --master-flavor medium --worker-flavor small
cloudx cluster create prod --template <template-id> --network app-net --masters 3 --workers 3
cloudx cluster scale <cluster-id> --workers 5
cloudx cluster autoscaler set <cluster-id> --min 2 --max 8     # the number of workers follows the pods
cloudx cluster service list <cluster-id>                       # load balancers of its Services
cloudx cluster volume list <cluster-id>                        # volumes of its claims (PVC); they stay, unless: cluster delete --volumes
cloudx cluster upgrade <cluster-id> --template <id of a newer template>
cloudx cluster node replace <cluster-id> <node>
cloudx cluster kubeconfig <cluster-id> > ~/.kube/config
```

The K3s image has to be built first: [k8s-engine.md](k8s-engine.md).

### Auto-scaling and load balancing (`scaling-group`, `load-balancer`, `stack`)

```bash
cloudx scaling-group create web-asg --image ubuntu --flavor small --network app-net \
    --min-instances 2 --max-instances 10 --target-cpu 75 --key laptop --security-group web
cloudx scaling-group scale web-asg 5
cloudx scaling-group instance-list web-asg
cloudx scaling-group update web-asg --image ubuntu-new   # for new servers
cloudx scaling-group refresh web-asg                     # and now for the others, step by step
cloudx scaling-group schedule add web-asg --cron "0 8 * * 1-5" --timezone Asia/Jakarta --min 4
cloudx scaling-group webhook create web-asg --change +2  # an address that a program without a login can call

cloudx load-balancer create web-lb --network app-net --type alb --wait
cloudx load-balancer listener create web-lb --name http --port 80
cloudx load-balancer pool create http --name app --port 8080 --member 10.0.0.11 --member 10.0.0.12
cloudx load-balancer monitor create app --type HTTP --url-path /health
cloudx load-balancer list
cloudx load-balancer stats web-lb               # connections, requests, errors, bytes
# L7 (ALB, HTTP/HTTPS listener): a policy is the action, its rules are AND-ed conditions
cloudx load-balancer l7policy create LISTENER --name api --redirect-pool POOL --position 1
cloudx load-balancer l7rule create POLICY --type HEADER --key X-Env --compare-type EQUAL_TO --value prod
```

All options: [load-balancer.md](load-balancer.md) and [orchestration-vpc-bgp.md](orchestration-vpc-bgp.md#2-auto-scaling-group-orchestration-orchestration-api---port-8013).

`cloudx stack --help` shows the orchestration (Heat-like) commands; the templates are in [orchestration-vpc-bgp.md](orchestration-vpc-bgp.md#stacks-cloudx-stack).

### Platform services

```bash
cloudx dns zone create example.com                          # dns.md
cloudx file-store share create data --size 5 --network <share-network-id>   # file-store.md
cloudx database create pg --engine postgresql --backend vm --network app-net --image ubuntu --flavor small --storage block --size 5   # database.md
cloudx database db create <instance-id> shop
cloudx database user create <instance-id> ana --database shop
cloudx container create web --image nginx:1.27 --network app-net --cpu 0.5 --memory 128   # container.md
cloudx queue create jobs                                    # messaging.md
cloudx topic create news
cloudx topic subscribe news --queue jobs
cloudx topic publish news '{"task": "resize"}'
cloudx reservation create weekend --flavor small --amount 3 --start 2026-11-01T08:00 --end 2026-11-03T08:00   # reservation.md
cloudx ha hosts                                             # ha.md
```

### Operations (`telemetry`, `alarm`, `billing`, `event`, `service`)

```bash
cloudx telemetry stats
cloudx alarm list
cloudx alarm create busy --metric cpu_percent --target each --comparison '>' --threshold 90 --action alarm=webhook:https://example.org/hook
cloudx billing summary
cloudx event log-list --type compute.instance.create.end             # the audit trail
cloudx service list                                        # CloudX systemd units on this host
cloudx service status compute-api
cloudx service logs compute-api -f
```

## 3. Example: a web server with storage and a public address

```bash
# Network and firewall
cloudx network create app-net
cloudx subnet create app-subnet --network app-net --cidr 10.10.0.0/24 --gateway 10.10.0.1 --dhcp
cloudx router create app-router
cloudx router add-interface app-router --subnet app-subnet
cloudx router set-gateway app-router public-net
cloudx security-group create web-sg -d "ssh and http"
cloudx security-group rule add web-sg --direction ingress --protocol tcp --port 22 --remote-ip 0.0.0.0/0
cloudx security-group rule add web-sg --direction ingress --protocol tcp --port 80 --remote-ip 0.0.0.0/0

# A VM with a data volume
cloudx keypair create app-key && chmod 600 app-key.pem
cloudx server create app-1 --image ubuntu --flavor small --network app-net --key-name app-key --security-group web-sg
cloudx volume create db-1 --size 50
cloudx volume attach db-1 --server app-1

# A public address
cloudx floating-ip create public-net
cloudx floating-ip associate <floating-ip> --server app-1 --router app-router
ssh -i app-key.pem ubuntu@<floating-ip>
```

A first run with a tiny image on a fresh install is in [quickstart.md](quickstart.md).
