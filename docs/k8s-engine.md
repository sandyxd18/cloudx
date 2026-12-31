# K8s Engine (K3s)

`k8s-engine` creates real K3s clusters on CloudX VMs. Parity with OpenStack Magnum is in features and behaviour only, not 1:1.

## Flow

1. `cloudx cluster create` checks that the image and the flavors of the template still exist, makes the tokens of the cluster, keeps them in key-manager, and creates a cluster row with status `CREATING`. The API only records the intent.
2. `cloudx-k8s-engine-worker` (controller, polls every 5 seconds) makes the address of the API (a load balancer, see below) and creates the first master VM through the compute API with cloud-config `user_data`.
3. On the master, systemd starts K3s, the agent, and a unit that reports. That one waits for `/readyz`, then calls `POST /internal/k8s-engine/clusters/{id}/ready` on the controller with the address of the master and the CA certificate of the cluster.
4. Once the first master is ready, the worker creates the other two when the cluster has three, and after them `worker_count` worker VMs. Each one waits until its own node is `Ready` in the cluster (it asks the master with the kubelet's credentials), and only then calls the same callback. A worker that cannot join never reports.
5. All nodes ready: status `ACTIVE`. The first master has `READY_TIMEOUT` (900 seconds) to report, and the nodes after it have the same time again. The time that compute needs to make a server does not count: the first volume of a new image is a copy of the image, which can take minutes. Past that: status `ERROR` with the `status_reason` `timeout waiting for nodes`. The nodes stay, and when all of them report ready after all, the cluster goes on by itself: to `ACTIVE`, or it makes the nodes that are still missing. The first cluster of a new image takes longer, because the image is copied to the storage once.

A service that does not answer for a moment (no connection, 502, 503, 504) does not end a cluster: the worker tries again every 5 seconds, until that timeout. What is refused, such as a quota, ends the creation at once, with the reason.

A callback is used because the controller and compute have no route to the tenant network. The VM must be able to reach `callback_url`.

## Masters and the address of the API

`--masters` is 1 or 3. Three masters keep the state of the cluster together (etcd), and the cluster goes on when one of them fails. With two of them away it stops until one is back. A cluster stays with the number it was made with. The masters are in a server group `k8s-<cluster id>` with the policy `soft-anti-affinity`: on different hosts where there is room for that, and otherwise not.

Every cluster has a network load balancer of its own, `k8s-<cluster id>`, in its project and its network. Its address does not change when masters are replaced; the nodes and the kubeconfig use it. Only masters that are ready are behind it. It counts against the quota of load balancers, and it is deleted with the cluster. Do not change it by hand.

`--floating-network <external network>` gives that address a floating IP, and the kubeconfig then has the public address. **The API is then open to everybody**, protected by the token in the kubeconfig. Without it, port 6443 is open only to the subnets of the network of the cluster.

## Upgrades

```bash
cloudx k8s-template create k3s-137 --image k3s-137 --master-flavor medium --worker-flavor small
cloudx cluster upgrade <cluster id> --template <id of the new template>
cloudx cluster node replace <cluster id> <node>      # one node, the same template
```

An upgrade replaces every node by a new server from another template: of a newer K3s, a newer build of the image, or other flavors. The masters go first. One new node is made, and when it is ready one old node is drained and deleted, so there is never less than before, and a master keeps its vote in etcd until its pods have moved. The project needs quota for one more server of each flavor. The cluster is `UPGRADING` in the meantime, and works.

- The version may go up by one minor version at a time (1.36 to 1.37), and never down.
- Every step (a node that is made, a node that goes) has `READY_TIMEOUT`, which starts when compute has made the server. When it is over the cluster is `ACTIVE` again, with the reason in `status_reason`, and has old and new nodes. The same command goes on where it stopped.
- **Volumes of the storage class `local-path` are on the disk of a node and are lost with it.** An upgrade or replacement that would lose some is refused, until you say `--delete-local-volumes`.
- It is also refused when a node is not `READY`. Replace that one first.

`node replace` does the same for one node, and is the way to repair a cluster whose master or worker is broken: that node may be away. The only master of a cluster can be replaced while it works, but not when it is broken, because the state of the cluster was on it.

## Services of the type LoadBalancer

```yaml
apiVersion: v1
kind: Service
metadata:
  name: web
  annotations:
    cloudx.io/floating-network: public      # optional: a public address from this external network
spec:
  type: LoadBalancer
  loadBalancerSourceRanges: [203.0.113.0/24]   # optional
  selector: {app: web}
  ports: [{port: 80, targetPort: 8080}]
```

Every Service of the type `LoadBalancer` gets a network load balancer in the project of the cluster, usually within half a minute. Its address is in the network of the cluster, or public with the annotation. The agent writes it into the Service, so `kubectl get service` shows it. The cluster itself has no credentials of CloudX.

- The load balancer passes the ports of the Service on to its node ports, on every node that is `READY`. A node that is drained gets no new connections.
- TCP ports are checked every 5 seconds. A UDP port is not: its nodes go when Kubernetes calls them `NOT_READY`.
- `externalTrafficPolicy: Local` keeps the address of the client. Connections then only go to nodes with a pod of the Service.
- `sessionAffinity: ClientIP` keeps a client on its node and pod.
- The node ports are opened in the security group `k8s-<cluster id>-services`, for everybody or for `loadBalancerSourceRanges` alone (IPv4). Do not add rules there, they are deleted; the group `k8s-<cluster id>` is the place for yours.
- Another network in the annotation makes another load balancer, with another address.
- `loadBalancerIP`, SCTP and `allocateLoadBalancerNodePorts: false` do not work. A Service with a `loadBalancerClass` is left alone.

`cloudx cluster service list <cluster id>` shows the load balancers, and why a Service has none, such as a quota. `kubectl describe service` says it too, as an event. What was refused is tried again every minute. Each Service counts against the quota of load balancers (10 for a project, together with the one of the cluster itself). They are deleted with the Service, and all of them with the cluster.

New clusters do not have the Traefik and the ServiceLB of K3s: Traefik would take a load balancer in every cluster. Install the ingress controller that you want; its Service gets a load balancer like any other. A cluster that was made with them keeps them, also after an upgrade, and gets no load balancers of CloudX.

## Autoscaler

```bash
cloudx cluster create demo --template <tpl-id> --network <net-id> --workers 1 --min-workers 1 --max-workers 5
cloudx cluster autoscaler set <cluster id> --min 1 --max 5
cloudx cluster autoscaler unset <cluster id>      # keep the workers that there are
```

- **More workers** when pods have waited 30 seconds because no node has enough processor, memory or pod slots for what they request. As many are made as the pods need. Pods without `resources.requests` always find room, so they never ask for one.
- **One worker fewer** when one had less than half of its processor and its memory requested for 10 minutes, its pods fit on the other nodes, and no pod waits. The least used goes first. It is drained like any other.

Pods that a new worker would not help ask for none: those that are larger than a worker, and those that still wait a minute after there was room for them, for example because their volume is on the disk of another node.

A worker stays when it has a pod without a controller, a pod with required affinity rules, a pod that does not fit elsewhere, a volume of `local-path`, a `PodDisruptionBudget` that allows no disruption, or a pod with the annotation `cluster-autoscaler.kubernetes.io/safe-to-evict: "false"`. Data in `emptyDir` is lost, as with every drain. Pods of `kube-system` move too: when CoreDNS does, names in the cluster do not resolve for some seconds, so give it a second replica if that matters.

`cluster scale` works within the limits. The autoscaler waits while the cluster is anything but `ACTIVE`, and for 10 minutes after a scale or an upgrade that failed. With `--min 0` the last worker can go too; the pods then have to fit on the masters, which run pods in K3s.

## Volumes

A claim (PVC) with the storage class `cloudx` gets a volume of CloudX, in the project of the cluster. It is attached to the server of the node where the pod runs, and follows the pod to another node.

```yaml
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: data
spec:
  storageClassName: cloudx
  accessModes: [ReadWriteOnce]
  resources:
    requests:
      storage: 5Gi
```

- **`local-path` stays the default class.** A claim that names no class gets a folder on the disk of a node, which is lost with that node.
- The class `cloudx` uses the default volume type. For another one, make a class of your own:

  ```yaml
  apiVersion: storage.k8s.io/v1
  kind: StorageClass
  metadata:
    name: fast
  provisioner: csi.cloudx.io
  parameters:
    type: ceph-rbd                             # a volume type, see `cloudx volume-type list`
    csi.storage.k8s.io/fstype: xfs             # ext4 without this line
  allowVolumeExpansion: true
  volumeBindingMode: WaitForFirstConsumer
  ```

- One node at a time (`ReadWriteOnce`, `ReadWriteOncePod`). For files that pods on several nodes share, use a share of the [file store](file-store.md). `volumeMode: Block` gives the pod the disk itself.
- Sizes are rounded up to whole GB. A claim can get larger, and only while no pod uses it: change the size, stop the pod (`kubectl scale --replicas 0`), wait until `kubectl describe pvc` shows `FileSystemResizePending`, and start it again. The wait is mostly under a minute, because Kubernetes tries again at growing intervals, up to 5 minutes. A pod that is started at once keeps the old size.
- A node takes at most 20 volumes.
- The volumes count in the quota of the project. A claim that is refused stays `Pending`, with the reason in `kubectl describe pvc`, and is tried again.
- A deleted claim deletes its volume, unless the class has `reclaimPolicy: Retain`.
- **When a node dies** and does not come back, its pods stay `Terminating`, and its volumes stay with it: Kubernetes cannot know that nothing writes to them any more. Replace the node (`cloudx cluster node replace`): once its server is deleted, the volumes go to the new pods at once.

`cloudx cluster volume list <cluster id>` shows the volumes and their claims. `cloudx volume list` shows them too, with the name of the cluster in front. Leave attaching, detaching and deleting them to Kubernetes.

**The volumes stay when the cluster is deleted**, and go on counting in the quota. `cloudx cluster delete <id> --volumes` deletes them too. One that you attached to another server stays in any case.

The driver is a service on every node, `cloudx-csi`; it comes from the API like the agent, and starts again by itself when the API has another version. Three helpers of Kubernetes run in the pods `cloudx-csi` on the masters. They are part of the K3s image, so a cluster needs an image that was built with this release: build one, and [upgrade](#upgrades) the cluster to a template with it. Clusters of an older image go on without volumes. Do not upgrade a cluster that has volumes to an image that was built before this release, also when its K3s is newer: CloudX does not notice, the new nodes have no driver, and pods with a claim stay `Pending`. The data is safe; upgrade once more, to a good image, and the pods start again.

## Agent

Every master runs a small program, `cloudx-k8s-agent`; one of them at a time has the work, and another takes over when it is silent for 30 seconds. Every 10 seconds it tells the API how the nodes are, which Services want a load balancer, and, with the autoscaler, whether pods wait. It asks what there is to do: drain a node, take a master out of etcd, delete the node object of a server that is gone, or write an address into a Service. It only makes connections to `callback_url`, with a token of its own, and nothing connects to it.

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

Before the first VM of a cluster, the worker creates a security group `k8s-<cluster id>` in the cluster's project and puts every node of the cluster in it (the default group is not used). It has these ingress rules: every port from the group's own members (the agents join at the master's port 6443; kubelet and flannel use more ports), ssh (tcp 22) from anywhere, and icmp from anywhere. Egress is open. The first rule names the group itself (`remote_group_id`), so only the cluster's nodes get in on every port; another server on the same network does not. (Release 1.0.15 named the network's IPv4 subnets instead, because a rule that named its own group did not work between compute nodes before that release's fix; a cluster made then keeps that rule until it is deleted.) The group is deleted with the cluster, after its VMs. Each cluster counts two security groups against the project's quota: this one, and `k8s-<cluster id>-services` for what its Services open.

Lab result (2026-11-29, 8-node lab, a cluster of one master and one worker on a network that also had two ordinary servers): the worker made the group with the three rules above, the worker node joined the master, and the cluster was `ACTIVE` after about 10 minutes. From an ordinary server of the same network, ssh to a node answered, while the master's port 6443 and the worker's port 10250 did not. Deleting the cluster removed its servers, the group and the cluster row. The tenant network's replies to the controller needed a route on the lab's controllers (`172.22.0.0/24` via the lab gateway); that is the lab's NAT and not part of CloudX.

Run again on 2026-11-30 with the 1.0.16 packages (one master `medium`, one worker `small`, the `k3s-ubuntu` image, `demo-net`, two ordinary servers on the same network): the group `k8s-<cluster id>` had three ingress rules (all ports from the group itself, tcp 22 and icmp from anywhere), and the cluster was `ACTIVE` 10 minutes after the create. `ovn-trace` of a new tcp connection gave: from an ordinary server to a node, port 22 allowed and the master's 6443 and the worker's 10250 dropped (both ordinary servers); between the two nodes 6443, 10250 and 22 allowed. Deleting the cluster removed its servers and the group. A first cluster ended in `ERROR` (`timeout waiting for nodes`) because the master's callback never reached the controllers: the lab's controllers had lost the route to `172.22.0.0/24` (see above), and with `ip route add 172.22.0.0/24 via <gateway>` on them the second cluster went `ACTIVE`. `cloudx cluster delete` takes the cluster id (`cls-...`), not the name, and the cluster commands read `CLOUDX_K8S_ENGINE_URL` (default `127.0.0.1:8015`), which on a controller of the HA lab has to point to the VIP.

A fourth rule opens the Kubernetes API (tcp 6443) to the subnets of the network of the cluster, or to everybody with `--floating-network`. For another network that reaches this one, add a rule yourself, for example `cloudx security-group rule add k8s-<cluster id> --direction ingress --protocol tcp --port 6443 --remote-ip <your network>`. A cluster created before this change keeps its VMs in the default group; its workers only join if you open the group yourself.

## K3s image

K3s is baked once into a Glance image, so VMs do not need internet.

```bash
# on a compute node, as root
sudo scripts/build-k3s-image.sh --base-image /var/lib/cloudx/images/ubuntu-24.04.img
sudo scripts/build-k3s-image.sh --base-image ubuntu.img --dry-run   # only prints the steps
```

The script copies the `k3s` binary, the airgap tarball and what volumes need (three images of `registry.k8s.io`, fetched with `skopeo`, and the Ubuntu package `python3-grpcio`) into a copy of the image, then uploads it as `k3s-ubuntu`. It needs `skopeo` (`apt install skopeo`) and a way to the internet. The base image is not changed. The default K3s version is `v1.36.8+k3s1`; `--k3s-version` and `--name` make others. The upload writes the version in the image property `k3s_version`. A template takes its `k8s_version` from there, and refuses another one. For an image without the property, `k8s_version` is what you say; without it a template cannot be the target of an upgrade.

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
cloudx cluster create demo --template <tpl-id> --network <net-id> --masters 3 --workers 1
cloudx cluster list            # columns status, api_address, public_address, status_reason
cloudx cluster scale <id> --workers 2
cloudx cluster node list <id>
cloudx cluster kubeconfig <id> > kubeconfig
cloudx cluster volume list <id>
cloudx cluster delete <id>     # status DELETING; the worker deletes all VMs and then the row. With --volumes, those of its claims too
```

The name of a cluster is part of the host names of its nodes: lower case letters, digits and `-` (not first or last), at most 40 characters. The template has to be one that you can see, and its image and flavors have to be there for you: this is checked when the template is made and again for every cluster. A master needs at least 2 GB of memory.

`scale` is only accepted when `ACTIVE` (409 otherwise), with 0 to 100 workers. A scale that is refused, for example by a quota, puts the cluster back to `ACTIVE` with the workers that are there and the reason in `status_reason`. So does a scale whose new workers did not join within `READY_TIMEOUT`; those workers are deleted. A smaller number deletes the newest workers first.

A cluster that gets smaller loses its newest workers. Each one is drained first, as `kubectl drain` does, for at most 5 minutes; then it is deleted with what still runs on it, and its node object goes too. Pods without a controller and data in `emptyDir` are lost.

Workers are numbered, and a number is never used again: K3s keeps the password of a node under its name, and refuses another server with the name of a deleted one. The workers that a cluster gets after the upgrade from a release before 1.0.42 start at 101. A template that a cluster uses cannot be deleted (409). `kubeconfig` only when `ACTIVE`, `SCALING`, `UPGRADING` or `REPLACING`.

## Quota, policy and events

`max_clusters` (5) is a quota of the project, and of the domain. The servers of a cluster also count as servers. The actions are `k8s:cluster:*` and `k8s:template:*`, see [policy.md](policy.md); a rule on `k8s:cluster:kubeconfig` decides who can be administrator of the clusters of a project. The events are `cluster.create`, `cluster.update`, `cluster.error` and `cluster.delete`.

## Clusters made before the agent

They go on, can be scaled, and their tokens go from the database to key-manager by themselves. They get no agent: their nodes show `UNKNOWN`, a worker is deleted without a drain and its node object stays (`kubectl delete node`), and their kubeconfig has `insecure-skip-tls-verify`. New workers follow the configuration of the worker service and not the template. Make a new cluster to get the rest.

Clusters made between that and the release with three masters have no load balancer: they go on and can be scaled, but not be upgraded, and none of their nodes can be replaced (409).

Upgrade `cloudx-compute-worker` on every compute node, and `cloudx-networking-api`, `cloudx-load-balancer-api`, `cloudx-block-store-api`, `cloudx-compute-api` and `cloudx-k8s-engine-api` on every controller before `cloudx-k8s-engine-worker`, and make or scale no clusters in between: a worker service of the release before cannot read the tokens.

## Troubleshooting

- A cluster stuck in `CREATING` that has fewer nodes than expected: a worker that cannot reach the master never reports ready, so the cluster ends in `ERROR` at the timeout instead of showing `ACTIVE`. Check the security group of the cluster, and `journalctl -u k3s` on the worker.
- A cluster stuck in `CREATING`: check `cloudx cluster show <id>` (`status_reason`), `journalctl -u cloudx-k8s-engine-worker`, and whether the VMs can reach `callback_url`.
- On the VM: `journalctl -u k3s -u cloudx-k3s-report -u cloudx-k8s-agent -u cloudx-csi`.
- A pod with a claim stays `ContainerCreating` or `Pending`: `kubectl describe pod` and `kubectl describe pvc` have what CloudX answered. No class `cloudx` in `kubectl get storageclass`: the image of the masters was built before there were volumes.
- Nodes stay `UNKNOWN`: the agent does not reach `callback_url`, or the cluster is older than the agent.
- **The nodes of a cluster made before 1.0.42 do not start K3s again after a reboot**, a stop or a move by instance HA, while CloudX still shows `ACTIVE`. The nodes have no login, so such a cluster has to be made again. Until then do not reboot or stop its servers.
- `ERROR`: the recorded VMs are cleaned up when the cluster is deleted; delete the cluster and create it again.

## Limitations

- The number of masters of a cluster cannot be changed.
- The autoscaler has one kind of worker, that of the template.
- The K3s image is built by hand; the K3s version is fixed by the image.
- An upgrade cannot be cancelled or taken back.
- The load balancer only checks that port 6443 of a master takes connections. While K3s on a master starts again, that master can answer some requests with 503, for up to a minute; `kubectl` and controllers try again.
- Three masters write every change to the disks of at least two of them. On slow storage etcd loses its leader, and K3s starts again on a master whose controllers cannot renew their leases for 40 seconds (`leader-elect-renew-deadline`; Kubernetes itself has 10). In return, about 60 seconds pass before the controllers of a master that died run on another one. Use fast storage for their volumes, and a flavor with 4 GB of memory or more for real work.
- Cluster VMs are created as a member of the cluster's project and count against its quota. VMs of clusters created by earlier versions stay in the `admin` project; the worker deletes them with the internal identity.
- Volumes of claims have no snapshots or clones through Kubernetes (`VolumeSnapshot`), and do not grow while a pod uses them.
- Lab size: 1 master + 1-2 small workers (compute with 8 GB).
- Depends on VMs being able to reach the k8s-engine API on the controller.
