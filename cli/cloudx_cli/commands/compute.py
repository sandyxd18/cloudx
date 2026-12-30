import os
import secrets
import sys

import click

from cloudx_cli.app import cli
from cloudx_cli.common import DEFAULT_URLS, _api, _output


# ═══════════════════════════════════════════════════════════════════════════════
# SERVER (Compute)
# ═══════════════════════════════════════════════════════════════════════════════
@cli.group()
@click.pass_context
def server(ctx):
    """Manage compute instances"""


@server.command("create")
@click.argument("name")
@click.option("--image", required=True)
@click.option("--flavor", default="tiny")
@click.option("--network", "networks", multiple=True,
              help="Network to attach; repeat it for more NICs. The first one is the primary network")
@click.option("--port", "ports", multiple=True,
              help="Attach a port that is there already, with its addresses and security groups; repeatable, after the networks. It stays when the server is deleted")
@click.option("--key-name")
@click.option("--security-group", "security_groups", multiple=True)
@click.option("--user-data", type=click.Path())
@click.option("--volume-size", type=int, help="Root volume size GB (boot from volume)")
@click.option("--ipv6", is_flag=True, help="Also give the server an IPv6 address (the network needs an IPv6 subnet)")
@click.option("--volume-type", help="Volume type of the root volume (its backend: LVM, Ceph or NFS)")
@click.option("--encrypted-root", is_flag=True, help="LUKS-encrypt the root volume (key in key-manager)")
@click.option("--count", type=int, help="Create this many servers, named NAME-1 .. NAME-N, or none")
@click.option("--min-count", type=int, help="Create at least this many servers, or none")
@click.option("--max-count", type=int, help="Create up to this many servers, as many as the quota and the nodes allow (at most 20)")
@click.option("--lease", help="Reservation lease (name or ID) to take the place from; it has to run and to be for this flavor")
@click.option("--trusted-image-certificate", "trusted", multiple=True, metavar="CERT_ID",
              help="A key-manager certificate the image's signer must chain to, repeatable (the image must be signed)")
@click.pass_context
def server_create(ctx, name, image, flavor, networks, ports, key_name, security_groups, user_data, volume_size, ipv6, volume_type,
                  encrypted_root, count, min_count, max_count, lease, trusted):
    if count is not None:
        if min_count is not None or max_count is not None:
            raise click.UsageError("--count sets both limits; use it without --min-count and --max-count")
        min_count = max_count = count
    repeated = sorted({n for n in networks if networks.count(n) > 1})
    if repeated:
        # the API drops a repeated network without a word: the server would get fewer NICs than asked for
        raise click.UsageError(f"network {repeated[0]} is given twice; each --network adds one NIC on a different network")
    if not networks and not ports:
        raise click.UsageError("give a --network or a --port")
    payload = {"name": name, "image": image, "flavor": flavor}
    if networks:          payload["network"] = networks[0]
    if more := [*networks[1:], *({"port": p} for p in ports)]: payload["networks"] = more
    if key_name:          payload["key_name"] = key_name
    if security_groups:   payload["security_groups"] = list(security_groups)
    if volume_size:       payload["volume_size"] = volume_size
    if ipv6:              payload["ipv6"] = True
    if volume_type:       payload["volume_type"] = volume_type
    if encrypted_root:    payload["encrypted_root"] = True
    if lease:             payload["lease_id"] = lease
    if min_count is not None: payload["min_count"] = min_count
    if max_count is not None: payload["max_count"] = max_count
    if trusted:           payload["trusted_image_certificates"] = list(trusted)
    if user_data:
        with open(user_data) as f:
            payload["user_data"] = f.read()
    # several servers are made one after another before the API answers
    patience = {"timeout": 300} if max(min_count or 1, max_count or 1) > 1 else {}
    data = _api("post", f"{DEFAULT_URLS['compute']}/servers", ctx.obj["profile"], json=payload, **patience)
    if "servers" in data and ctx.obj["fmt"] != "json":
        click.echo(f"Reservation {data['reservation_id']}: {len(data['servers'])} server(s)")
        data = data["servers"]
        _output(data, ctx.obj["fmt"], ["id", "name", "status", "launch_index", "ip_address"])
    else:
        _output(data, ctx.obj["fmt"])


PAGE = 200


@server.command("list")
@click.pass_context
def server_list(ctx):
    """List servers"""
    items, page = [], None
    while page is None or len(page) == PAGE:   # the API gives them page by page
        params = {"limit": PAGE, **({"marker": items[-1]["id"]} if items else {})}
        page = _api("get", f"{DEFAULT_URLS['compute']}/servers", ctx.obj["profile"], params=params)["items"]
        items += page
    _output(items, ctx.obj["fmt"],
            ["id", "name", "status", "flavor", "ip_address", "floating_ip"])


@server.command("show")
@click.argument("ref")
@click.pass_context
def server_show(ctx, ref):
    data = _api("get", f"{DEFAULT_URLS['compute']}/servers/{ref}", ctx.obj["profile"])
    _output(data, ctx.obj["fmt"])


@server.command("delete")
@click.argument("ref")
@click.pass_context
def server_delete(ctx, ref):
    _api("delete", f"{DEFAULT_URLS['compute']}/servers/{ref}", ctx.obj["profile"])
    click.echo(f"✓ Server {ref} deleted")


@server.command("start")
@click.argument("ref")
@click.pass_context
def server_start(ctx, ref):
    _api("post", f"{DEFAULT_URLS['compute']}/servers/{ref}/start", ctx.obj["profile"])
    click.echo(f"✓ Server {ref} started")


@server.command("stop")
@click.argument("ref")
@click.option("--force", is_flag=True, help="Cut the power: the guest is not asked to shut down, and what it has not written is lost")
@click.pass_context
def server_stop(ctx, ref, force):
    _api("post", f"{DEFAULT_URLS['compute']}/servers/{ref}/stop", ctx.obj["profile"], **({"json": {"force": True}} if force else {}))
    click.echo(f"✓ Server {ref} stopped")


@server.command("reboot")
@click.argument("ref")
@click.option("--hard", is_flag=True)
@click.pass_context
def server_reboot(ctx, ref, hard):
    _api("post", f"{DEFAULT_URLS['compute']}/servers/{ref}/reboot",
         ctx.obj["profile"], json={"type": "hard" if hard else "soft"})
    click.echo(f"✓ Server {ref} rebooted")


@server.command("pause")
@click.argument("ref")
@click.pass_context
def server_pause(ctx, ref):
    _api("post", f"{DEFAULT_URLS['compute']}/servers/{ref}/pause", ctx.obj["profile"])
    click.echo(f"✓ Server {ref} paused")


@server.command("dump-create")
@click.argument("ref")
@click.pass_context
def server_dump_create(ctx, ref):
    """Send the guest an NMI, so that its kernel writes a crash dump

    The guest must be set up for it: kdump, and on Linux the sysctl kernel.unknown_nmi_panic=1. Without that Linux logs
    the NMI and runs on."""
    _api("post", f"{DEFAULT_URLS['compute']}/servers/{ref}/trigger-crash-dump", ctx.obj["profile"])
    click.echo(f"✓ Crash dump of server {ref} triggered")


@server.command("resume")
@click.argument("ref")
@click.pass_context
def server_resume(ctx, ref):
    _api("post", f"{DEFAULT_URLS['compute']}/servers/{ref}/resume", ctx.obj["profile"])
    click.echo(f"✓ Server {ref} resumed")


@server.command("suspend")
@click.argument("ref")
@click.pass_context
def server_suspend(ctx, ref):
    _api("post", f"{DEFAULT_URLS['compute']}/servers/{ref}/suspend", ctx.obj["profile"])
    click.echo(f"✓ Server {ref} suspended")


@server.command("unsuspend")
@click.argument("ref")
@click.pass_context
def server_unsuspend(ctx, ref):
    _api("post", f"{DEFAULT_URLS['compute']}/servers/{ref}/unsuspend", ctx.obj["profile"])
    click.echo(f"✓ Server {ref} unsuspended")


@server.command("resize")
@click.argument("ref")
@click.option("--flavor", required=True)
@click.pass_context
def server_resize(ctx, ref, flavor):
    _api("post", f"{DEFAULT_URLS['compute']}/servers/{ref}/resize",
         ctx.obj["profile"], json={"flavor": flavor})
    click.echo(f"✓ Server {ref} is resizing to {flavor}. When it shows VERIFY_RESIZE, run "
               f"`cloudx server confirm-resize {ref}` to keep the new size or `cloudx server revert-resize {ref}` to go back.")


@server.command("confirm-resize")
@click.argument("ref")
@click.pass_context
def server_confirm_resize(ctx, ref):
    """Keep the new size of a server in VERIFY_RESIZE."""
    _api("post", f"{DEFAULT_URLS['compute']}/servers/{ref}/confirmResize", ctx.obj["profile"])
    click.echo(f"✓ Resize of {ref} confirmed")


@server.command("revert-resize")
@click.argument("ref")
@click.pass_context
def server_revert_resize(ctx, ref):
    """Go back to the size before the resize (also after a resize that failed)."""
    _api("post", f"{DEFAULT_URLS['compute']}/servers/{ref}/revertResize", ctx.obj["profile"])
    click.echo(f"✓ Resize of {ref} is being reverted")


@server.command("live-migrate")
@click.argument("ref")
@click.option("--host", "node", help="Compute node to move the server to (the scheduler picks one when left out)")
@click.pass_context
def server_live_migrate(ctx, ref, node):
    """Move a running server to another node without stopping it."""
    payload = {"host": node} if node else None
    data = _api("post", f"{DEFAULT_URLS['compute']}/servers/{ref}/live-migrate",
                ctx.obj["profile"], json=payload)
    click.echo(f"✓ Server {ref} is live-migrating from {data.get('from')} to {data.get('to')}. "
               f"Check `cloudx server show {ref}`: the status returns to ACTIVE when it is done.")


@server.command("migrate")
@click.argument("ref")
@click.option("--host", "node", help="Compute node to move the server to (the scheduler picks one when left out)")
@click.option("--move-volumes", is_flag=True,
              help="A SHUTOFF server: copy its LVM volumes on its node to --host as well (admin)")
@click.pass_context
def server_migrate(ctx, ref, node, move_volumes):
    """Move a server to another node cold: it is rebuilt there from its volumes and keeps its status (ACTIVE or SHUTOFF)."""
    if move_volumes and not node:
        raise click.UsageError("--move-volumes needs --host, the node the volumes go to")
    payload = ({"host": node} if node else {}) | ({"move_volumes": True} if move_volumes else {})
    data = _api("post", f"{DEFAULT_URLS['compute']}/servers/{ref}/migrate", ctx.obj["profile"], json=payload or None)
    click.echo(f"✓ Server {ref} is migrating from {data.get('from')} to {data.get('to')}. "
               f"Check `cloudx server show {ref}`: the status returns when it is done.")
    if data.get("moving_volumes"):
        click.echo(f"  volumes copied to {data.get('to')}: {', '.join(data['moving_volumes'])}")
    for staying in data.get("staying_volumes") or []:
        click.echo(f"  volume {staying['id']} stays where it is: {staying['reason']}")


@server.command("rebuild")
@click.argument("ref")
@click.option("--image", required=True)
@click.option("--trusted-image-certificate", "trusted", multiple=True, metavar="CERT_ID",
              help="Replace the server's trusted image certificates, repeatable (else the server keeps its own)")
@click.option("--no-trusted-image-certificates", "drop", is_flag=True,
              help="Drop the server's trusted image certificates (the cloud's default applies, if any)")
@click.pass_context
def server_rebuild(ctx, ref, image, trusted, drop):
    if trusted and drop:
        raise click.UsageError("use --trusted-image-certificate or --no-trusted-image-certificates, not both")
    body = {"image": image}
    if trusted or drop:
        body["trusted_image_certificates"] = list(trusted) or None
    _api("post", f"{DEFAULT_URLS['compute']}/servers/{ref}/rebuild", ctx.obj["profile"], json=body)
    click.echo(f"✓ Server {ref} rebuilding with image {image}")


@server.command("rescue")
@click.argument("ref")
@click.option("--image", help="Rescue image (defaults to server's original image)")
@click.pass_context
def server_rescue(ctx, ref, image):
    payload = {}
    if image: payload["image"] = image
    _api("post", f"{DEFAULT_URLS['compute']}/servers/{ref}/rescue",
         ctx.obj["profile"], json=payload)
    click.echo(f"✓ Server {ref} in rescue mode")


@server.command("unrescue")
@click.argument("ref")
@click.pass_context
def server_unrescue(ctx, ref):
    _api("post", f"{DEFAULT_URLS['compute']}/servers/{ref}/unrescue", ctx.obj["profile"])
    click.echo(f"✓ Server {ref} unrescued")


@server.command("console")
@click.argument("ref")
@click.pass_context
def server_console(ctx, ref):
    """Open serial console (Ctrl+] to exit)"""
    data = _api("get", f"{DEFAULT_URLS['compute']}/servers/{ref}/console", ctx.obj["profile"])
    import shutil
    virsh_uri = "qemu:///system"
    domain = data.get("domain_name", ref)
    if shutil.which("virsh") is None:
        click.echo(f"❌ 'virsh' is not installed on this host.", err=True)
        click.echo(f"To access the console, either install libvirt-clients, or run from the compute-worker container:", err=True)
        click.echo(f"  sudo virsh -c qemu:///system console {domain}", err=True)
        sys.exit(1)
    os.execvp("virsh", ["virsh", "-c", virsh_uri, "console", domain])


@server.command("console-url")
@click.argument("ref")
@click.pass_context
def server_console_url(ctx, ref):
    data = _api("get", f"{DEFAULT_URLS['compute']}/servers/{ref}/console-url", ctx.obj["profile"])
    _output(data, ctx.obj["fmt"])


@server.command("logs")
@click.argument("ref")
@click.option("--lines", "-n", default=50)
@click.pass_context
def server_logs(ctx, ref, lines):
    data = _api("get", f"{DEFAULT_URLS['compute']}/servers/{ref}/logs?lines={lines}", ctx.obj["profile"])
    click.echo(data.get("output", ""))


@server.command("ssh-info")
@click.argument("ref")
@click.pass_context
def server_ssh_info(ctx, ref):
    data = _api("get", f"{DEFAULT_URLS['compute']}/servers/{ref}/ssh-info", ctx.obj["profile"])
    _output(data, ctx.obj["fmt"])


@server.command("metadata")
@click.argument("ref")
@click.pass_context
def server_metadata(ctx, ref):
    data = _api("get", f"{DEFAULT_URLS['compute']}/servers/{ref}/metadata", ctx.obj["profile"])
    _output(data, ctx.obj["fmt"])


@server.command("set-password")
@click.argument("ref")
@click.option("--password", prompt=True, hide_input=True)
@click.pass_context
def server_set_password(ctx, ref, password):
    _api("post", f"{DEFAULT_URLS['compute']}/servers/{ref}/password",
         ctx.obj["profile"], json={"password": password})
    click.echo(f"✓ Password updated for {ref}")


@server.command("snapshot")
@click.argument("ref")
@click.option("--name", required=True)
@click.pass_context
def server_snapshot(ctx, ref, name):
    data = _api("post", f"{DEFAULT_URLS['compute']}/servers/{ref}/snapshots",
                ctx.obj["profile"], json={"name": name})
    _output(data, ctx.obj["fmt"])


@server.group("port")
def server_port():
    """Manage server network ports"""


@server_port.command("add")
@click.argument("server_ref")
@click.option("--network", help="Create a new port on this network and attach it")
@click.option("--port", "port_ref", help="Attach an existing port")
@click.option("--subnet", help="With --network: the subnet of the new port (a routed network needs it)")
@click.pass_context
def server_port_add(ctx, server_ref, network, port_ref, subnet):
    if bool(network) == bool(port_ref):
        raise click.UsageError("give exactly one of --network or --port")
    if subnet and not network:
        raise click.UsageError("--subnet goes with --network")
    if network:
        # a name of its own, so a server can get more than one; not "...-port", which floating-ip association by server
        # name takes for a port compute-api made
        body = {"name": f"{server_ref}-port-{secrets.token_hex(4)}", "network": network}
        if subnet:  # by ID: the API skips a subnet of fixed_ips it does not find
            found = _api("get", f"{DEFAULT_URLS['network']}/subnets/{subnet}", ctx.obj["profile"])
            body["fixed_ips"] = [{"subnet_id": found["id"]}]
        port_ref = _api("post", f"{DEFAULT_URLS['network']}/ports", ctx.obj["profile"], json=body)["id"]
    try:
        data = _api("post", f"{DEFAULT_URLS['compute']}/servers/{server_ref}/ports",
                    ctx.obj["profile"], json={"port": port_ref, **({"keep": False} if network else {})})   # one made here goes with the server
    except SystemExit:
        if network:  # not deleted here: a failed answer does not prove the server did not take it; `port delete` checks
            click.echo(f"Port {port_ref} was made but the attach failed. Remove it with: cloudx port delete {port_ref}",
                       err=True)
        raise
    _output(data, ctx.obj["fmt"])


@server_port.command("remove")
@click.argument("server_ref")
@click.argument("port_ref")
@click.pass_context
def server_port_remove(ctx, server_ref, port_ref):
    _api("delete", f"{DEFAULT_URLS['compute']}/servers/{server_ref}/ports/{port_ref}",
         ctx.obj["profile"])
    click.echo(f"✓ Port {port_ref} detached")


@server.group("volume")
def server_volume():
    """Manage server volumes"""


@server_volume.command("attach")
@click.argument("server_ref")
@click.option("--volume", required=True)
@click.pass_context
def server_volume_attach(ctx, server_ref, volume):
    # block-store resolves the volume's path and host and then calls compute; the compute endpoint alone needs both
    data = _api("post", f"{DEFAULT_URLS['volume']}/volumes/{volume}/attach",
                ctx.obj["profile"], json={"server": server_ref, "server_id": server_ref})
    _output(data, ctx.obj["fmt"])


@server_volume.command("detach")
@click.argument("server_ref")
@click.option("--volume", required=True)
@click.pass_context
def server_volume_detach(ctx, server_ref, volume):
    _api("post", f"{DEFAULT_URLS['volume']}/volumes/{volume}/detach", ctx.obj["profile"])
    click.echo(f"✓ Volume {volume} detached")


# ═══════════════════════════════════════════════════════════════════════════════
# FLAVOR
# ═══════════════════════════════════════════════════════════════════════════════
@cli.group()
@click.pass_context
def flavor(ctx):
    """Manage compute flavors"""


@flavor.command("list")
@click.pass_context
def flavor_list(ctx):
    data = _api("get", f"{DEFAULT_URLS['compute']}/flavors", ctx.obj["profile"])
    _output(data.get("items", data), ctx.obj["fmt"], ["id", "name", "vcpus", "ram_mb", "disk_gb"])


@flavor.command("show")
@click.argument("ref")
@click.pass_context
def flavor_show(ctx, ref):
    data = _api("get", f"{DEFAULT_URLS['compute']}/flavors/{ref}", ctx.obj["profile"])
    _output(data, ctx.obj["fmt"])


@flavor.command("create")
@click.argument("name")
@click.option("--vcpus", type=int, required=True)
@click.option("--ram", type=int, required=True, help="RAM in MB")
@click.option("--disk", type=int, required=True, help="Disk in GB")
@click.pass_context
def flavor_create(ctx, name, vcpus, ram, disk):
    data = _api("post", f"{DEFAULT_URLS['compute']}/flavors", ctx.obj["profile"],
                json={"name": name, "vcpus": vcpus, "ram": ram, "disk": disk})
    _output(data, ctx.obj["fmt"])


@flavor.command("delete")
@click.argument("ref")
@click.pass_context
def flavor_delete(ctx, ref):
    _api("delete", f"{DEFAULT_URLS['compute']}/flavors/{ref}", ctx.obj["profile"])
    click.echo(f"✓ Flavor {ref} deleted")


# ═══════════════════════════════════════════════════════════════════════════════
# KEYPAIR
# ═══════════════════════════════════════════════════════════════════════════════
@cli.group()
@click.pass_context
def keypair(ctx):
    """Manage SSH keypairs"""


_USER_HELP = "another user's keypairs (admin, or domain admin inside its domain)"


def _owner(user):
    return {"user_id": user} if user else None


def _for_user(body, user, project):
    """`body` plus, when an admin makes the keypair for someone else, that user and the project it is made in."""
    return {**body, **({"user_id": user} if user else {}), **({"project_id": project} if project else {})}


@keypair.command("create")
@click.argument("name")
@click.option("--user", default=None, help="make it for this user (admin)")
@click.option("--project", default=None, help="with --user: the project it is made in")
@click.pass_context
def keypair_create(ctx, name, user, project):
    data = _api("post", f"{DEFAULT_URLS['compute']}/keypairs", ctx.obj["profile"],
                json=_for_user({"name": name}, user, project))
    if "private_key" in data:
        fname = f"{name}.pem"
        with open(fname, "w") as f:
            f.write(data["private_key"])
        os.chmod(fname, 0o600)
        click.echo(f"✓ Keypair {name} created. Private key saved to {fname}")
    else:
        _output(data, ctx.obj["fmt"])


@keypair.command("import")
@click.argument("name")
@click.option("--public-key-file", type=click.Path(exists=True), required=True)
@click.option("--user", default=None, help="import it for this user (admin)")
@click.option("--project", default=None, help="with --user: the project it is made in")
@click.pass_context
def keypair_import(ctx, name, public_key_file, user, project):
    with open(public_key_file) as f:
        pub_key = f.read().strip()
    data = _api("post", f"{DEFAULT_URLS['compute']}/keypairs/import", ctx.obj["profile"],
                json=_for_user({"name": name, "public_key": pub_key}, user, project))
    _output(data, ctx.obj["fmt"])


@keypair.command("list")
@click.option("--user", default=None, help=_USER_HELP)
@click.pass_context
def keypair_list(ctx, user):
    data = _api("get", f"{DEFAULT_URLS['compute']}/keypairs", ctx.obj["profile"], params=_owner(user))
    _output(data.get("items", data), ctx.obj["fmt"], ["name", "fingerprint", "user_id", "created_at"])


@keypair.command("show")
@click.argument("name")
@click.option("--user", default=None, help=_USER_HELP)
@click.pass_context
def keypair_show(ctx, name, user):
    data = _api("get", f"{DEFAULT_URLS['compute']}/keypairs/{name}", ctx.obj["profile"], params=_owner(user))
    _output(data, ctx.obj["fmt"])


@keypair.command("delete")
@click.argument("name")
@click.option("--user", default=None, help=_USER_HELP)
@click.pass_context
def keypair_delete(ctx, name, user):
    _api("delete", f"{DEFAULT_URLS['compute']}/keypairs/{name}", ctx.obj["profile"], params=_owner(user))
    click.echo(f"✓ Keypair {name} deleted")


# ═══════════════════════════════════════════════════════════════════════════════
# SERVER GROUP
# ═══════════════════════════════════════════════════════════════════════════════
@cli.group("server-group")
@click.pass_context
def server_group(ctx):
    """Manage server groups (anti-affinity)"""


@server_group.command("create")
@click.argument("name")
@click.option("--policy", type=click.Choice(["anti-affinity", "affinity", "soft-anti-affinity", "soft-affinity"]), default="anti-affinity")
@click.pass_context
def sg_create(ctx, name, policy):
    data = _api("post", f"{DEFAULT_URLS['compute']}/server-groups", ctx.obj["profile"],
                json={"name": name, "policy": policy})
    _output(data, ctx.obj["fmt"])


@server_group.command("list")
@click.pass_context
def sg_list(ctx):
    data = _api("get", f"{DEFAULT_URLS['compute']}/server-groups", ctx.obj["profile"])
    _output(data.get("items", []), ctx.obj["fmt"], ["id", "name", "policy", "members"])


@server_group.command("show")
@click.argument("ref")
@click.pass_context
def sg_show(ctx, ref):
    data = _api("get", f"{DEFAULT_URLS['compute']}/server-groups/{ref}", ctx.obj["profile"])
    _output(data, ctx.obj["fmt"])


@server_group.command("delete")
@click.argument("ref")
@click.pass_context
def sg_delete(ctx, ref):
    _api("delete", f"{DEFAULT_URLS['compute']}/server-groups/{ref}", ctx.obj["profile"])
    click.echo(f"✓ Server group {ref} deleted")


# ═══════════════════════════════════════════════════════════════════════════════
# HYPERVISOR (Compute nodes & physical host status)
# ═══════════════════════════════════════════════════════════════════════════════
@cli.group("hypervisor")
@click.pass_context
def hypervisor(ctx):
    """Manage and inspect hypervisors and compute nodes"""


@hypervisor.command("list")
@click.pass_context
def hypervisor_list(ctx):
    """List all compute hypervisor nodes"""
    data = _api("get", f"{DEFAULT_URLS['placement']}/compute_nodes", ctx.obj["profile"])
    nodes = data.get("compute_nodes", [])
    _output(nodes, ctx.obj["fmt"], ["host", "name", "status", "running_vms", "cpu_percent_used", "memory_mb_used", "memory_mb_total"])


@hypervisor.command("show")
@click.argument("host")
@click.pass_context
def hypervisor_show(ctx, host):
    """Show details of a specific hypervisor compute node"""
    data = _api("get", f"{DEFAULT_URLS['placement']}/compute_nodes", ctx.obj["profile"])
    nodes = data.get("compute_nodes", [])
    target = next((n for n in nodes if n.get("host") == host or n.get("name") == host or n.get("resource_provider_uuid") == host), None)
    if not target:
        click.echo(f"❌ Hypervisor node '{host}' not found", err=True)
        ctx.exit(1)
    _output(target, ctx.obj["fmt"])


# ═══════════════════════════════════════════════════════════════════════════════
# PLACEMENT
# ═══════════════════════════════════════════════════════════════════════════════
@cli.group()
@click.pass_context
def placement(ctx):
    """View resource placement and usage"""


@placement.command("usage")
@click.pass_context
def placement_usage(ctx):
    data = _api("get", f"{DEFAULT_URLS['placement']}/usages", ctx.obj["profile"])
    _output(data, ctx.obj["fmt"])


@placement.command("provider-list")
@click.pass_context
def provider_list(ctx):
    data = _api("get", f"{DEFAULT_URLS['placement']}/resource_providers", ctx.obj["profile"])
    _output(data.get("resource_providers", []), ctx.obj["fmt"],
            ["uuid", "name", "generation"])


@placement.command("provider-show")
@click.argument("uuid")
@click.pass_context
def provider_show(ctx, uuid):
    data = _api("get", f"{DEFAULT_URLS['placement']}/resource_providers/{uuid}", ctx.obj["profile"])
    _output(data, ctx.obj["fmt"])


# ═══════════════════════════════════════════════════════════════════════════════
# HOST
# ═══════════════════════════════════════════════════════════════════════════════
@cli.group()
@click.pass_context
def host(ctx):
    """Host / hypervisor management"""


@host.command("check")
@click.pass_context
def host_check(ctx):
    data = _api("get", f"{DEFAULT_URLS['compute']}/host/check", ctx.obj["profile"])
    _output(data, ctx.obj["fmt"])


@host.command("show")
@click.pass_context
def host_show(ctx):
    data = _api("get", f"{DEFAULT_URLS['compute']}/host", ctx.obj["profile"])
    _output(data, ctx.obj["fmt"])
