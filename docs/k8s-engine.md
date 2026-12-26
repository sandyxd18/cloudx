# K8s Engine (K3s)

`k8s-engine` creates real K3s clusters on CloudX VMs. Parity with OpenStack Magnum is in features and behaviour only, not 1:1.

## Flow

1. `cloudx cluster create` checks that the image and the flavors of the template still exist, makes the tokens of the cluster, keeps them in key-manager, and creates a cluster row with status `CREATING`. The API only records the intent.
2. `cloudx-k8s-engine-worker` (controller, polls every 5 seconds) creates the master VM through the compute API with cloud-config `user_data`.
3. On the master, systemd starts K3s, the agent, and a unit that reports. That one waits for `/readyz`, then calls `POST /internal/k8s-engine/clusters/{id}/ready` on the controller with the address of the master and the CA certificate of the cluster.
4. Once the master is ready, the worker creates `worker_count` worker VMs. Each one waits until its own node is `Ready` in the cluster (it asks the master with the kubelet's credentials), and only then calls the same callback. A worker that cannot join never reports.
5. All nodes ready: status `ACTIVE`. Past `READY_TIMEOUT` (900 seconds): status `ERROR` with the `status_reason` `timeout waiting for nodes`. The nodes stay, and when all of them report ready after all, the cluster goes on by itself: to `ACTIVE`, or to `SCALING` when workers were not made yet.

A service that does not answer for a moment (no connection, 502, 503, 504) does not end a cluster: the worker tries again every 5 seconds, until that timeout. What is refused, such as a quota, ends the creation at once, with the reason.

A callback is used because the controller and compute have no route to the tenant network. The VM must be able to reach `callback_url`.

## Agent

The master runs a small program, `cloudx-k8s-agent`. Every 10 seconds it tells the API how the nodes are and asks what there is to do: drain a node, or delete the node object of a server that is gone. It only makes connections to `callback_url`, with a token of its own, and nothing connects to it.

The master gets the program from the API at every start of the agent, and the agent starts again by itself when the API has another version. So an upgrade of CloudX also upgrades the agents.

`cloudx cluster node list <id>` shows what it sees:

| Status | Meaning |
|---|---|
| `BUILDING` | the server exists, its node did not join yet |
| `READY`, `NOT_READY` | what Kubernetes says |
| `DRAINING` | its pods are moved to other nodes, and then it is deleted |
| `UNKNOWN` | the agent has said nothing for a minute, or the cluster has none |

## Tokens

A cluster has three tokens: one to join, one of the administrator (it is in the kubeconfig), one of the agent. They are one secret in key-manager, which belongs to the service and not to the project; the database has only hashes of the first and the last. Without key-manager no cluster can be made and no kubeconfig be read; clusters that run are not affected. The secret is deleted with the cluster.

The servers get the tokens in their user data. Pods cannot read that: the nodes drop what pods send to `169.254.169.254`. A pod with `hostNetwork: true` still can.

The kubeconfig has the CA of the cluster, and `tls-server-name: kubernetes.default.svc`. With that name it also works through a floating IP: change only the address in `server`.

## Security group

Before the first VM of a cluster, the worker creates a security group `k8s-<cluster id>` in the cluster's project and puts every node of the cluster in it (the default group is not used). It has these ingress rules: every port from the group's own members (the agents join at the master's port 6443; kubelet and flannel use more ports), ssh (tcp 22) from anywhere, and icmp from anywhere. Egress is open. The first rule names the group itself (`remote_group_id`), so only the cluster's nodes get in on every port; another server on the same network does not. (Release 1.0.15 named the network's IPv4 subnets instead, because a rule that named its own group did not work between compute nodes before that release's fix; a cluster made then keeps that rule until it is deleted.) The group is deleted with the cluster, after its VMs. Each cluster counts one security group against the project's quota.

Lab result (2026-11-29, 8-node lab, a cluster of one master and one worker on a network that also had two ordinary servers): the worker made the group with the three rules above, the worker node joined the master, and the cluster was `ACTIVE` after about 10 minutes. From an ordinary server of the same network, ssh to a node answered, while the master's port 6443 and the worker's port 10250 did not. Deleting the cluster removed its servers, the group and the cluster row. The tenant network's replies to the controller needed a route on the lab's controllers (`172.22.0.0/24` via the lab gateway); that is the lab's NAT and not part of CloudX.

Run again on 2026-11-30 with the 1.0.16 packages (one master `medium`, one worker `small`, the `k3s-ubuntu` image, `demo-net`, two ordinary servers on the same network): the group `k8s-<cluster id>` had three ingress rules (all ports from the group itself, tcp 22 and icmp from anywhere), and the cluster was `ACTIVE` 10 minutes after the create. `ovn-trace` of a new tcp connection gave: from an ordinary server to a node, port 22 allowed and the master's 6443 and the worker's 10250 dropped (both ordinary servers); between the two nodes 6443, 10250 and 22 allowed. Deleting the cluster removed its servers and the group. A first cluster ended in `ERROR` (`timeout waiting for nodes`) because the master's callback never reached the controllers: the lab's controllers had lost the route to `172.22.0.0/24` (see above), and with `ip route add 172.22.0.0/24 via <gateway>` on them the second cluster went `ACTIVE`. `cloudx cluster delete` takes the cluster id (`cls-...`), not the name, and the cluster commands read `CLOUDX_K8S_ENGINE_URL` (default `127.0.0.1:8015`), which on a controller of the HA lab has to point to the VIP.

Reaching the Kubernetes API from outside the group (for `kubectl`) is not opened: add a rule yourself, for example `cloudx security-group rule add k8s-<cluster id> --direction ingress --protocol tcp --port 6443 --remote-ip <your network>`. A cluster created before this change keeps its VMs in the default group; its workers only join if you open the group yourself.

## K3s image

K3s is baked once into a Glance image, so VMs do not need internet.

```bash
# on a compute node, as root
sudo scripts/build-k3s-image.sh --base-image /var/lib/cloudx/images/ubuntu-24.04.img
sudo scripts/build-k3s-image.sh --base-image ubuntu.img --dry-run   # only prints the steps
```

The script copies the `k3s` binary and the airgap tarball into a copy of the image, then uploads it as `k3s-ubuntu`. The base image is not changed. The default K3s version is `v1.30.2+k3s1`. The `k8s_version` of a template is a label: the image decides which version runs, and `cloudx cluster node list` shows it.

## Worker configuration

`/etc/cloudx/k8s-engine-worker/k8s-engine-worker.conf`:

```ini
[DEFAULT]
k8s_engine_api_url = http://127.0.0.1:8015
compute_api_url = http://127.0.0.1:8003
callback_url = http://<controller-ip-reachable-from-the-vms>:8015
vm_image = k3s-ubuntu
master_flavor = m1.medium
worker_flavor = m1.small
ready_timeout = 900
```

`vm_image`, `master_flavor` and `worker_flavor` are only for new workers of clusters that were made before the agent existed; every other cluster follows its template. `internal_token` is taken from `/etc/cloudx/cloudx.conf`.

## Usage

```bash
cloudx k8s-template create tpl-k3s --image k3s-ubuntu --master-flavor medium --worker-flavor small
cloudx cluster create demo --template <tpl-id> --network <net-id> --workers 1
cloudx cluster list            # columns status, master_ip, status_reason
cloudx cluster scale <id> --workers 2
cloudx cluster node list <id>
cloudx cluster kubeconfig <id> > kubeconfig
cloudx cluster delete <id>     # status DELETING; the worker deletes all VMs and then the row
```

The name of a cluster is part of the host names of its nodes: lower case letters, digits and `-` (not first or last), at most 40 characters. The template has to be one that you can see, and its image and flavors have to be there for you: this is checked when the template is made and again for every cluster. A master needs at least 2 GB of memory.

`scale` is only accepted when `ACTIVE` (409 otherwise), with 0 to 100 workers. A scale that is refused, for example by a quota, puts the cluster back to `ACTIVE` with the workers that are there and the reason in `status_reason`. So does a scale whose new workers did not join within `READY_TIMEOUT`; those workers are deleted. A smaller number deletes the newest workers first.

A cluster that gets smaller loses its newest workers. Each one is drained first, as `kubectl drain` does, for at most 5 minutes; then it is deleted with what still runs on it, and its node object goes too. Pods without a controller and data in `emptyDir` are lost.

Workers are numbered, and a number is never used again: K3s keeps the password of a node under its name, and refuses another server with the name of a deleted one. The workers that a cluster gets after the upgrade from a release before 1.0.42 start at 101. A template that a cluster uses cannot be deleted (409). `kubeconfig` only when `ACTIVE` or `SCALING` and once `master_ip` is set.

## Quota, policy and events

`max_clusters` (5) is a quota of the project, and of the domain. The servers of a cluster also count as servers. The actions are `k8s:cluster:*` and `k8s:template:*`, see [policy.md](policy.md); a rule on `k8s:cluster:kubeconfig` decides who can be administrator of the clusters of a project. The events are `cluster.create`, `cluster.update`, `cluster.error` and `cluster.delete`.

## Clusters made before the agent

They go on, can be scaled, and their tokens go from the database to key-manager by themselves. They get no agent: their nodes show `UNKNOWN`, a worker is deleted without a drain and its node object stays (`kubectl delete node`), and their kubeconfig has `insecure-skip-tls-verify`. New workers follow the configuration of the worker service and not the template. Make a new cluster to get the rest.

Upgrade `cloudx-k8s-engine-api` on every controller before `cloudx-k8s-engine-worker`, and make or scale no clusters in between: a worker service of the release before cannot read the tokens.

## Troubleshooting

- A cluster stuck in `CREATING` that has fewer nodes than expected: a worker that cannot reach the master never reports ready, so the cluster ends in `ERROR` at the timeout instead of showing `ACTIVE`. Check the security group of the cluster, and `journalctl -u k3s` on the worker.
- A cluster stuck in `CREATING`: check `cloudx cluster show <id>` (`status_reason`), `journalctl -u cloudx-k8s-engine-worker`, and whether the VMs can reach `callback_url`.
- On the VM: `journalctl -u k3s -u cloudx-k3s-report -u cloudx-k8s-agent`.
- Nodes stay `UNKNOWN`: the agent does not reach `callback_url`, or the cluster is older than the agent.
- **The nodes of a cluster made before 1.0.42 do not start K3s again after a reboot**, a stop or a move by instance HA, while CloudX still shows `ACTIVE`. The nodes have no login, so such a cluster has to be made again. Until then do not reboot or stop its servers.
- `ERROR`: the recorded VMs are cleaned up when the cluster is deleted; delete the cluster and create it again.

## Limitations

- No control plane HA (`master_count` other than 1 is refused), no version upgrades, no autoscaler.
- The K3s image is built by hand; the K3s version is fixed by the image.
- Cluster VMs are created as a member of the cluster's project and count against its quota. VMs of clusters created by earlier versions stay in the `admin` project; the worker deletes them with the internal identity.
- The existing CSI/CCM are not yet connected to a real cluster.
- Lab size: 1 master + 1-2 small workers (compute with 8 GB).
- Depends on VMs being able to reach the k8s-engine API on the controller.
