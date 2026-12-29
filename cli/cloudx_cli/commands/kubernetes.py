import click

from cloudx_cli.app import cli
from cloudx_cli.common import DEFAULT_URLS, _api, _output

# ── Managed Kubernetes Engine Commands ─────────────────────────────────────────

@cli.group("k8s-template")
@click.pass_context
def k8s_template(ctx):
    """Manage Kubernetes Cluster Templates"""


@k8s_template.command("list")
@click.pass_context
def k8s_template_list(ctx):
    data = _api("get", f"{DEFAULT_URLS['k8s-engine']}/cluster-templates", ctx.obj["profile"])
    _output(data, ctx.obj["fmt"], ["id", "name", "k8s_version", "master_flavor", "worker_flavor", "image_id"])


@k8s_template.command("create")
@click.argument("name")
@click.option("--image", "image_id", required=True, help="Image ID for k8s nodes")
@click.option("--k8s-version", help="Left out: what the image says in its property k3s_version")
@click.option("--master-flavor", default="m1.medium")
@click.option("--worker-flavor", default="m1.small")
@click.option("--network-driver", default="ovn")
@click.option("--volume-driver", default="cloudx-csi")
@click.pass_context
def k8s_template_create(ctx, name, image_id, k8s_version, master_flavor, worker_flavor, network_driver, volume_driver):
    body = {
        "name": name,
        "image_id": image_id,
        "k8s_version": k8s_version,
        "master_flavor": master_flavor,
        "worker_flavor": worker_flavor,
        "network_driver": network_driver,
        "volume_driver": volume_driver
    }
    data = _api("post", f"{DEFAULT_URLS['k8s-engine']}/cluster-templates", ctx.obj["profile"], json=body)
    _output(data, ctx.obj["fmt"])


@k8s_template.command("show")
@click.argument("template_id")
@click.pass_context
def k8s_template_show(ctx, template_id):
    data = _api("get", f"{DEFAULT_URLS['k8s-engine']}/cluster-templates/{template_id}", ctx.obj["profile"])
    _output(data, ctx.obj["fmt"])


@k8s_template.command("delete")
@click.argument("template_id")
@click.pass_context
def k8s_template_delete(ctx, template_id):
    _api("delete", f"{DEFAULT_URLS['k8s-engine']}/cluster-templates/{template_id}", ctx.obj["profile"])
    click.echo(f"✓ Cluster Template {template_id} deleted")


@cli.group("cluster")
@click.pass_context
def k8s_cluster(ctx):
    """Manage Kubernetes Clusters"""


@k8s_cluster.command("list")
@click.pass_context
def k8s_cluster_list(ctx):
    data = _api("get", f"{DEFAULT_URLS['k8s-engine']}/clusters", ctx.obj["profile"])
    _output(data, ctx.obj["fmt"], ["id", "name", "template_id", "master_count", "worker_count", "status", "api_address", "public_address", "status_reason"])


@k8s_cluster.command("create")
@click.argument("name")
@click.option("--template", "template_id", required=True, help="Cluster Template ID")
@click.option("--network", "network_id", required=True, help="Network ID")
@click.option("--masters", "master_count", default="1", type=click.Choice(["1", "3"]), help="Of three, one can fail")
@click.option("--workers", "worker_count", default=2, type=int)
@click.option("--floating-network", help="External network: the API of the cluster gets a floating IP from it and is open to everybody")
@click.option("--min-workers", type=int, help="With --max-workers: the number of workers follows the pods  [default: 0]")
@click.option("--max-workers", type=int)
@click.pass_context
def k8s_cluster_create(ctx, name, template_id, network_id, master_count, worker_count, floating_network, min_workers, max_workers):
    body = {
        "name": name,
        "template_id": template_id,
        "network_id": network_id,
        "master_count": int(master_count),
        "worker_count": worker_count
    }
    given = {"floating_network": floating_network or None, "min_workers": min_workers, "max_workers": max_workers}
    body |= {k: v for k, v in given.items() if v is not None}
    data = _api("post", f"{DEFAULT_URLS['k8s-engine']}/clusters", ctx.obj["profile"], json=body)
    _output(data, ctx.obj["fmt"])


@k8s_cluster.command("show")
@click.argument("cluster_id")
@click.pass_context
def k8s_cluster_show(ctx, cluster_id):
    data = _api("get", f"{DEFAULT_URLS['k8s-engine']}/clusters/{cluster_id}", ctx.obj["profile"])
    _output(data, ctx.obj["fmt"])


@k8s_cluster.command("scale")
@click.argument("cluster_id")
@click.option("--workers", "worker_count", required=True, type=int)
@click.pass_context
def k8s_cluster_scale(ctx, cluster_id, worker_count):
    body = {"worker_count": worker_count}
    data = _api("post", f"{DEFAULT_URLS['k8s-engine']}/clusters/{cluster_id}/scale", ctx.obj["profile"], json=body)
    _output(data, ctx.obj["fmt"])


@k8s_cluster.group("autoscaler")
def k8s_cluster_autoscaler():
    """A number of workers that follows the pods"""


@k8s_cluster_autoscaler.command("set")
@click.argument("cluster_id")
@click.option("--min", "min_workers", default=0, show_default=True, type=int)
@click.option("--max", "max_workers", required=True, type=int)
@click.pass_context
def k8s_cluster_autoscaler_set(ctx, cluster_id, min_workers, max_workers):
    """More workers when pods have no room, fewer when a worker is hardly used"""
    body = {"min_workers": min_workers, "max_workers": max_workers}
    _output(_api("put", f"{DEFAULT_URLS['k8s-engine']}/clusters/{cluster_id}/autoscaler", ctx.obj["profile"], json=body), ctx.obj["fmt"])


@k8s_cluster_autoscaler.command("unset")
@click.argument("cluster_id")
@click.pass_context
def k8s_cluster_autoscaler_unset(ctx, cluster_id):
    """Keep the workers that there are now"""
    _output(_api("delete", f"{DEFAULT_URLS['k8s-engine']}/clusters/{cluster_id}/autoscaler", ctx.obj["profile"]), ctx.obj["fmt"])


@k8s_cluster.group("service")
def k8s_cluster_service():
    """Services of the type LoadBalancer"""


@k8s_cluster_service.command("list")
@click.argument("cluster_id")
@click.pass_context
def k8s_cluster_service_list(ctx, cluster_id):
    """The load balancers that the Services of the cluster have, and why one has none"""
    data = _api("get", f"{DEFAULT_URLS['k8s-engine']}/clusters/{cluster_id}/services", ctx.obj["profile"])
    if ctx.obj["fmt"] == "table":
        data = [{**s, "ports": ", ".join(f"{p['protocol']}/{p['port']}" for p in s["ports"])} for s in data]
    _output(data, ctx.obj["fmt"], ["namespace", "name", "status", "address", "ports", "load_balancer_id", "reason"])


@k8s_cluster.group("volume")
def k8s_cluster_volume():
    """Volumes that claims (PVC) in a cluster asked for"""


@k8s_cluster_volume.command("list")
@click.argument("cluster_id")
@click.pass_context
def k8s_cluster_volume_list(ctx, cluster_id):
    """The volumes, and the claim of each one"""
    _output(_api("get", f"{DEFAULT_URLS['k8s-engine']}/clusters/{cluster_id}/volumes", ctx.obj["profile"]), ctx.obj["fmt"], ["id", "claim", "size_gb", "name", "created_at"])


LOCAL = click.option("--delete-local-volumes", is_flag=True, help="Volumes on the disk of a node (storage class local-path) may go with it")


@k8s_cluster.command("upgrade")
@click.argument("cluster_id")
@click.option("--template", "template_id", required=True, help="Cluster Template ID, of the same or the next minor version")
@LOCAL
@click.pass_context
def k8s_cluster_upgrade(ctx, cluster_id, template_id, delete_local_volumes):
    """Replace every node by one of another template, one at a time, the masters first. After a failure, the same command goes on"""
    body = {"template_id": template_id, "delete_local_volumes": delete_local_volumes}
    _output(_api("post", f"{DEFAULT_URLS['k8s-engine']}/clusters/{cluster_id}/upgrade", ctx.obj["profile"], json=body), ctx.obj["fmt"])


@k8s_cluster.command("kubeconfig")
@click.argument("cluster_id")
@click.pass_context
def k8s_cluster_kubeconfig(ctx, cluster_id):
    data = _api("get", f"{DEFAULT_URLS['k8s-engine']}/clusters/{cluster_id}/kubeconfig", ctx.obj["profile"])
    click.echo(data.get("kubeconfig", ""))


@k8s_cluster.group("node")
def k8s_cluster_node():
    """The servers of a cluster"""


@k8s_cluster_node.command("list")
@click.argument("cluster_id")
@click.pass_context
def k8s_cluster_node_list(ctx, cluster_id):
    """How the nodes are: BUILDING, READY, NOT_READY, DRAINING, or UNKNOWN when the cluster has not said so for a minute"""
    data = _api("get", f"{DEFAULT_URLS['k8s-engine']}/clusters/{cluster_id}/nodes", ctx.obj["profile"])
    _output(data, ctx.obj["fmt"], ["name", "role", "status", "ip", "version", "server_id"])


@k8s_cluster_node.command("replace")
@click.argument("cluster_id")
@click.argument("node")
@LOCAL
@click.pass_context
def k8s_cluster_node_replace(ctx, cluster_id, node, delete_local_volumes):
    """A new server in place of NODE (name or id), such as one that is broken"""
    data = _api("post", f"{DEFAULT_URLS['k8s-engine']}/clusters/{cluster_id}/nodes/{node}/replace", ctx.obj["profile"], json={"delete_local_volumes": delete_local_volumes})
    _output(data, ctx.obj["fmt"])


@k8s_cluster.command("delete")
@click.argument("cluster_id")
@click.option("--volumes", is_flag=True, help="Delete the volumes of its claims too, with what is in them")
@click.pass_context
def k8s_cluster_delete(ctx, cluster_id, volumes):
    """Delete a cluster. The volumes of its claims stay, unless --volumes says otherwise"""
    _api("delete", f"{DEFAULT_URLS['k8s-engine']}/clusters/{cluster_id}", ctx.obj["profile"], **({"params": {"volumes": True}} if volumes else {}))
    click.echo(f"✓ Kubernetes Cluster {cluster_id} deleted" + ("" if volumes else "; the volumes of its claims stay"))
