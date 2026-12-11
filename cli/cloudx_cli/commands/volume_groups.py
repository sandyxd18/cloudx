"""cloudx group-type, volume-group and group-snapshot: generic volume groups of block-store."""
import click

from cloudx_cli.app import cli
from cloudx_cli.common import DEFAULT_URLS, _api, _output


def _url(path: str) -> str:
    return f"{DEFAULT_URLS['volume']}{path}"


# ═══════════════════════════════════════════════════════════════════════════════
# GROUP TYPE
# ═══════════════════════════════════════════════════════════════════════════════
@cli.group("group-type")
@click.pass_context
def group_type(ctx):
    """Manage volume group types (admin); `default` and `consistency` come built in"""


@group_type.command("create")
@click.argument("name")
@click.option("--consistent-snapshot/--no-consistent-snapshot", default=False, show_default=True,
              help="Group snapshots pause the guests of the group's volumes so all are taken at one moment")
@click.option("--description", "-d", default=None)
@click.pass_context
def group_type_create(ctx, name, consistent_snapshot, description):
    payload = {"name": name, "description": description, "specs": {"consistent_snapshot": consistent_snapshot}}
    _output(_api("post", _url("/group-types"), ctx.obj["profile"], json=payload), ctx.obj["fmt"])


@group_type.command("list")
@click.pass_context
def group_type_list(ctx):
    data = _api("get", _url("/group-types"), ctx.obj["profile"])
    _output(data.get("group_types", []), ctx.obj["fmt"], ["id", "name", "consistent_snapshot", "description"])


@group_type.command("show")
@click.argument("ref")
@click.pass_context
def group_type_show(ctx, ref):
    _output(_api("get", _url(f"/group-types/{ref}"), ctx.obj["profile"]), ctx.obj["fmt"])


@group_type.command("set")
@click.argument("ref")
@click.option("--name", default=None)
@click.option("--description", "-d", default=None)
@click.option("--consistent-snapshot/--no-consistent-snapshot", default=None)
@click.pass_context
def group_type_set(ctx, ref, name, description, consistent_snapshot):
    payload: dict = {}
    if name is not None:                payload["name"] = name
    if description is not None:         payload["description"] = description
    if consistent_snapshot is not None: payload["specs"] = {"consistent_snapshot": consistent_snapshot}
    _output(_api("patch", _url(f"/group-types/{ref}"), ctx.obj["profile"], json=payload), ctx.obj["fmt"])


@group_type.command("delete")
@click.argument("ref")
@click.pass_context
def group_type_delete(ctx, ref):
    _api("delete", _url(f"/group-types/{ref}"), ctx.obj["profile"])
    click.echo(f"✓ Group type {ref} deleted")


# ═══════════════════════════════════════════════════════════════════════════════
# VOLUME GROUP
# ═══════════════════════════════════════════════════════════════════════════════
@cli.group("volume-group")
@click.pass_context
def volume_group(ctx):
    """Manage volume groups: volumes snapshotted together (a volume is in one group at most)"""


@volume_group.command("create")
@click.argument("name")
@click.option("--volume-type", "volume_types", multiple=True, help="A volume type the group allows (repeat for more)")
@click.option("--volume", "volumes", multiple=True, help="A volume to put in the group (repeat for more)")
@click.option("--group-type", default=None, help="Group type (default: `default`)")
@click.option("--from-group-snapshot", default=None, help="Make the group, with new volumes, from a group snapshot")
@click.option("--from-group", default=None, help="Make the group, with clones of its volumes, from another group")
@click.option("--description", "-d", default=None)
@click.pass_context
def volume_group_create(ctx, name, volume_types, volumes, group_type, from_group_snapshot, from_group, description):
    payload: dict = {"name": name}
    if volume_types:        payload["volume_types"] = list(volume_types)
    if volumes:             payload["volumes"] = list(volumes)
    if group_type:          payload["group_type"] = group_type
    if from_group_snapshot: payload["group_snapshot"] = from_group_snapshot
    if from_group:          payload["source_group"] = from_group
    if description:         payload["description"] = description
    _output(_api("post", _url("/groups"), ctx.obj["profile"], json=payload), ctx.obj["fmt"])


@volume_group.command("list")
@click.pass_context
def volume_group_list(ctx):
    data = _api("get", _url("/groups"), ctx.obj["profile"])
    _output(data.get("groups", []), ctx.obj["fmt"], ["id", "name", "status", "group_type", "volume_types", "volumes"])


@volume_group.command("show")
@click.argument("ref")
@click.pass_context
def volume_group_show(ctx, ref):
    _output(_api("get", _url(f"/groups/{ref}"), ctx.obj["profile"]), ctx.obj["fmt"])


@volume_group.command("add-volume")
@click.argument("ref")
@click.argument("volumes", nargs=-1, required=True)
@click.pass_context
def volume_group_add(ctx, ref, volumes):
    payload = {"add_volumes": {"volumes": list(volumes)}}
    _output(_api("post", _url(f"/groups/{ref}/action"), ctx.obj["profile"], json=payload), ctx.obj["fmt"])


@volume_group.command("remove-volume")
@click.argument("ref")
@click.argument("volumes", nargs=-1, required=True)
@click.pass_context
def volume_group_remove(ctx, ref, volumes):
    payload = {"remove_volumes": {"volumes": list(volumes)}}
    _output(_api("post", _url(f"/groups/{ref}/action"), ctx.obj["profile"], json=payload), ctx.obj["fmt"])


@volume_group.command("set")
@click.argument("ref")
@click.option("--name", default=None)
@click.option("--description", "-d", default=None)
@click.pass_context
def volume_group_set(ctx, ref, name, description):
    payload: dict = {}
    if name is not None:        payload["name"] = name
    if description is not None: payload["description"] = description
    _output(_api("patch", _url(f"/groups/{ref}"), ctx.obj["profile"], json=payload), ctx.obj["fmt"])


@volume_group.command("delete")
@click.argument("ref")
@click.option("--delete-volumes", is_flag=True,
              help="Delete the group's volumes too (refused when one is attached or has snapshots)")
@click.pass_context
def volume_group_delete(ctx, ref, delete_volumes):
    kwargs = {"params": {"delete_volumes": "true"}} if delete_volumes else {}
    _api("delete", _url(f"/groups/{ref}"), ctx.obj["profile"], **kwargs)
    click.echo(f"✓ Volume group {ref} deleted" + (" with its volumes" if delete_volumes else ""))


# ═══════════════════════════════════════════════════════════════════════════════
# GROUP SNAPSHOT
# ═══════════════════════════════════════════════════════════════════════════════
@cli.group("group-snapshot")
@click.pass_context
def group_snapshot(ctx):
    """Manage group snapshots: a snapshot of every volume of a group"""


@group_snapshot.command("create")
@click.argument("group")
@click.option("--name", required=True)
@click.option("--description", "-d", default=None)
@click.pass_context
def group_snapshot_create(ctx, group, name, description):
    payload: dict = {"name": name, "group": group}
    if description: payload["description"] = description
    _output(_api("post", _url("/group-snapshots"), ctx.obj["profile"], json=payload), ctx.obj["fmt"])


@group_snapshot.command("list")
@click.pass_context
def group_snapshot_list(ctx):
    data = _api("get", _url("/group-snapshots"), ctx.obj["profile"])
    _output(data.get("group_snapshots", []), ctx.obj["fmt"], ["id", "name", "status", "group_id", "snapshots"])


@group_snapshot.command("show")
@click.argument("ref")
@click.pass_context
def group_snapshot_show(ctx, ref):
    _output(_api("get", _url(f"/group-snapshots/{ref}"), ctx.obj["profile"]), ctx.obj["fmt"])


@group_snapshot.command("delete")
@click.argument("ref")
@click.pass_context
def group_snapshot_delete(ctx, ref):
    _api("delete", _url(f"/group-snapshots/{ref}"), ctx.obj["profile"])
    click.echo(f"✓ Group snapshot {ref} deleted")
