from urllib.parse import quote

import click

from cloudx_cli.app import cli
from cloudx_cli.common import DEFAULT_URLS, _api, _output

def path_ref(ref: str) -> str:
    return quote(ref, safe="")

def _u(path: str) -> str:
    return f"{DEFAULT_URLS['file_store']}{path}"

@cli.group("file-store")
def file_store():
    """Manage file shares, NFS or SMB (Manila-like)"""

@file_store.group("network")
def network():
    """Share networks: the tenant-network port a share is mounted from"""

@network.command("list")
@click.pass_context
def network_list(ctx):
    _output(_api("get", _u("/share-networks"), ctx.obj["profile"])["items"], ctx.obj["fmt"], ["id", "name", "protocol", "share_type", "ip", "host", "status", "status_reason"])

@network.command("create")
@click.argument("name")
@click.option("--network", "network_id", required=True, help="Tenant network, name or id")
@click.option("--subnet", "subnet_id", default=None)
@click.option("--type", "share_type", type=click.Choice(["lvm", "ceph"]), help="Of its shares; see `file-store type list`")
@click.option("--protocol", type=click.Choice(["nfs", "smb"]), help="nfs without it. smb makes a name and a password, which are shown only now")
@click.pass_context
def network_create(ctx, name, network_id, subnet_id, share_type, protocol):
    body = {"name": name, "network_id": network_id, **({"subnet_id": subnet_id} if subnet_id else {}), **({"share_type": share_type} if share_type else {}),
            **({"protocol": protocol} if protocol else {})}
    _output(_api("post", _u("/share-networks"), ctx.obj["profile"], json=body), ctx.obj["fmt"])

@network.command("show")
@click.argument("ref")
@click.pass_context
def network_show(ctx, ref):
    _output(_api("get", _u(f"/share-networks/{path_ref(ref)}"), ctx.obj["profile"]), ctx.obj["fmt"])

@network.command("rename")
@click.argument("ref")
@click.argument("name")
@click.pass_context
def network_rename(ctx, ref, name):
    _output(_api("patch", _u(f"/share-networks/{path_ref(ref)}"), ctx.obj["profile"], json={"name": name}), ctx.obj["fmt"])

@network.command("password")
@click.argument("ref")
@click.pass_context
def network_password(ctx, ref):
    """A new password for a share network of SMB, shown only now. The connections of the old one end"""
    _output(_api("post", _u(f"/share-networks/{path_ref(ref)}/password"), ctx.obj["profile"]), ctx.obj["fmt"])

@network.command("move")
@click.argument("ref")
@click.option("--host", help="File store node; without it, any that can take it")
@click.pass_context
def network_move(ctx, ref, host):
    """To another node, with its shares and its address (admin; type ceph). Its clients wait for some seconds"""
    _output(_api("post", _u(f"/share-networks/{path_ref(ref)}/move"), ctx.obj["profile"], json={"host": host} if host else {}), ctx.obj["fmt"])

@network.command("delete")
@click.argument("ref")
@click.pass_context
def network_delete(ctx, ref):
    _api("delete", _u(f"/share-networks/{path_ref(ref)}"), ctx.obj["profile"])

@file_store.group("share")
def share():
    """File shares"""

@share.command("list")
@click.pass_context
def share_list(ctx):
    _output(_api("get", _u("/shares"), ctx.obj["profile"])["items"], ctx.obj["fmt"], ["id", "name", "size_gb", "status", "export_location", "status_reason"])

@share.command("show")
@click.argument("ref")
@click.pass_context
def share_show(ctx, ref):
    _output(_api("get", _u(f"/shares/{path_ref(ref)}"), ctx.obj["profile"]), ctx.obj["fmt"])

@share.command("create")
@click.argument("name")
@click.option("--size", "size_gb", type=int, help="GB; not needed with --snapshot")
@click.option("--network", "share_network_id", required=True, help="Share network, name or id")
@click.option("--snapshot", "snapshot_id", help="Start with the files of this snapshot, name or id")
@click.pass_context
def share_create(ctx, name, size_gb, share_network_id, snapshot_id):
    """A new share, empty or with the files of a snapshot"""
    if not (size_gb or snapshot_id):
        raise click.UsageError("--size is needed without --snapshot")
    body = {"name": name, "share_network_id": share_network_id, **({"size_gb": size_gb} if size_gb else {}), **({"snapshot_id": snapshot_id} if snapshot_id else {})}
    _output(_api("post", _u("/shares"), ctx.obj["profile"], json=body), ctx.obj["fmt"])

@share.command("extend")
@click.argument("ref")
@click.argument("size_gb", type=int)
@click.pass_context
def share_extend(ctx, ref, size_gb):
    _output(_api("post", _u(f"/shares/{path_ref(ref)}/extend"), ctx.obj["profile"], json={"size_gb": size_gb}), ctx.obj["fmt"])

@share.command("shrink")
@click.argument("ref")
@click.argument("size_gb", type=int)
@click.pass_context
def share_shrink(ctx, ref, size_gb):
    """Make a share smaller. Its clients wait meanwhile; it stays as it is when its files do not fit"""
    _output(_api("post", _u(f"/shares/{path_ref(ref)}/shrink"), ctx.obj["profile"], json={"size_gb": size_gb}), ctx.obj["fmt"])

@share.command("revert")
@click.argument("ref")
@click.argument("snapshot")
@click.option("--yes", is_flag=True, help="Do not ask")
@click.pass_context
def share_revert(ctx, ref, snapshot, yes):
    """Put a share back to a snapshot. What was written since is lost, and it gets the size it had then"""
    if not yes:
        click.confirm(f"Everything written to {ref} since the snapshot is lost. Go on?", abort=True, err=True)
    _output(_api("post", _u(f"/shares/{path_ref(ref)}/revert"), ctx.obj["profile"], json={"snapshot_id": snapshot}), ctx.obj["fmt"])

@share.command("rename")
@click.argument("ref")
@click.argument("name")
@click.pass_context
def share_rename(ctx, ref, name):
    _output(_api("patch", _u(f"/shares/{path_ref(ref)}"), ctx.obj["profile"], json={"name": name}), ctx.obj["fmt"])

@share.command("delete")
@click.argument("ref")
@click.pass_context
def share_delete(ctx, ref):
    _api("delete", _u(f"/shares/{path_ref(ref)}"), ctx.obj["profile"])

@file_store.group("snapshot")
def snapshot():
    """Snapshots: the files of a share at one moment"""

@snapshot.command("list")
@click.option("--share", help="Only of this share, name or id")
@click.pass_context
def snapshot_list(ctx, share):
    q = f"?share_id={path_ref(share)}" if share else ""
    _output(_api("get", _u(f"/snapshots{q}"), ctx.obj["profile"])["items"], ctx.obj["fmt"], ["id", "name", "share_id", "size_gb", "status", "status_reason", "created_at"])

@snapshot.command("show")
@click.argument("ref")
@click.pass_context
def snapshot_show(ctx, ref):
    _output(_api("get", _u(f"/snapshots/{path_ref(ref)}"), ctx.obj["profile"]), ctx.obj["fmt"])

@snapshot.command("create")
@click.argument("share")
@click.argument("name")
@click.pass_context
def snapshot_create(ctx, share, name):
    _output(_api("post", _u("/snapshots"), ctx.obj["profile"], json={"share_id": share, "name": name}), ctx.obj["fmt"])

@snapshot.command("rename")
@click.argument("ref")
@click.argument("name")
@click.pass_context
def snapshot_rename(ctx, ref, name):
    _output(_api("patch", _u(f"/snapshots/{path_ref(ref)}"), ctx.obj["profile"], json={"name": name}), ctx.obj["fmt"])

@snapshot.command("delete")
@click.argument("ref")
@click.pass_context
def snapshot_delete(ctx, ref):
    _api("delete", _u(f"/snapshots/{path_ref(ref)}"), ctx.obj["profile"])

@file_store.group("type")
def share_type():
    """Types of shares: where their disks are"""

@share_type.command("list")
@click.pass_context
def type_list(ctx):
    _output(_api("get", _u("/share-types"), ctx.obj["profile"])["items"], ctx.obj["fmt"], ["name", "default", "available", "protocols", "description"])

@file_store.group("node")
def node():
    """File store nodes (admin)"""

@node.command("list")
@click.pass_context
def node_list(ctx):
    _output(_api("get", _u("/nodes"), ctx.obj["profile"])["items"], ctx.obj["fmt"], ["host", "status", "enabled", "room_gb", "protocols", "share_networks", "last_seen"])

@node.command("disable")
@click.argument("host")
@click.pass_context
def node_disable(ctx, host):
    """Nothing new comes to this node. What it has stays until you move it"""
    _output(_api("patch", _u(f"/nodes/{path_ref(host)}"), ctx.obj["profile"], json={"enabled": False}), ctx.obj["fmt"])

@node.command("enable")
@click.argument("host")
@click.pass_context
def node_enable(ctx, host):
    _output(_api("patch", _u(f"/nodes/{path_ref(host)}"), ctx.obj["profile"], json={"enabled": True}), ctx.obj["fmt"])

@file_store.group("access")
def access():
    """Who may mount a share (no rule means nobody)"""

@access.command("list")
@click.argument("share")
@click.pass_context
def access_list(ctx, share):
    _output(_api("get", _u(f"/shares/{path_ref(share)}/access"), ctx.obj["profile"])["items"], ctx.obj["fmt"], ["id", "to", "level"])

@access.command("add")
@click.argument("share")
@click.argument("to")
@click.option("--level", type=click.Choice(["rw", "ro"]), default="rw")
@click.pass_context
def access_add(ctx, share, to, level):
    _output(_api("post", _u(f"/shares/{path_ref(share)}/access"), ctx.obj["profile"], json={"to": to, "level": level}), ctx.obj["fmt"])

@access.command("remove")
@click.argument("share")
@click.argument("rule")
@click.pass_context
def access_remove(ctx, share, rule):
    _api("delete", _u(f"/shares/{path_ref(share)}/access/{path_ref(rule)}"), ctx.obj["profile"])
