import click

from cloudx_cli.app import cli
from cloudx_cli.common import DEFAULT_URLS, _api, _output

def _u(path: str) -> str:
    return f"{DEFAULT_URLS['ha']}{path}"

@cli.group("ha")
def ha():
    """Instance high availability: host monitor, iSCSI fencing, evacuate (Masakari-like)"""

@ha.command("hosts")
@click.pass_context
def ha_hosts(ctx):
    _output(_api("get", _u("/hosts"), ctx.obj["profile"])["items"], ctx.obj["fmt"], ["host", "state", "segment", "reserved", "maintenance", "held", "faults", "watchdog", "last_seen", "fails", "has_iqn", "address"])

@ha.command("reset")
@click.argument("host")
@click.pass_context
def ha_reset(ctx, host):
    """Return a fenced host to service, once its old guests are gone; it takes servers again"""
    _output(_api("post", _u(f"/hosts/{host}/reset"), ctx.obj["profile"]), ctx.obj["fmt"])

@ha.command("protected")
@click.pass_context
def ha_protected(ctx):
    _output(_api("get", _u("/protected"), ctx.obj["profile"])["items"], ctx.obj["fmt"], ["server_id", "project_id", "created_at"])

@ha.command("protect")
@click.argument("server")
@click.pass_context
def ha_protect(ctx, server):
    _output(_api("put", _u(f"/protected/{server}"), ctx.obj["profile"]), ctx.obj["fmt"])

@ha.command("unprotect")
@click.argument("server")
@click.pass_context
def ha_unprotect(ctx, server):
    _api("delete", _u(f"/protected/{server}"), ctx.obj["profile"])

@ha.command("recoveries")
@click.pass_context
def ha_recoveries(ctx):
    _output(_api("get", _u("/recoveries"), ctx.obj["profile"])["items"], ctx.obj["fmt"], ["id", "host", "server_id", "status", "attempts", "message", "started_at"])

@ha.group("recovery")
def ha_recovery():
    """One server that was moved off a host"""

@ha_recovery.command("retry")
@click.argument("recovery")
@click.pass_context
def ha_recovery_retry(ctx, recovery):
    """Try a server once more whose recovery had failed"""
    _output(_api("post", _u(f"/recoveries/{recovery}/retry"), ctx.obj["profile"]), ctx.obj["fmt"])

@ha.command("notifications")
@click.pass_context
def ha_notifications(ctx):
    """The reports that a host is down, and what came of them"""
    _output(_api("get", _u("/notifications"), ctx.obj["profile"])["items"], ctx.obj["fmt"], ["created_at", "host", "source", "status", "message", "finished_at"])

@ha.command("notify")
@click.argument("host")
@click.option("--source", default="admin", show_default=True, help="Who says so, for example the name of a monitoring tool")
@click.option("--payload", default=None, help="What it says")
@click.pass_context
def ha_notify(ctx, host, source, payload):
    """Say that a host is down, so that its servers are moved at once and not after 90 seconds of silence"""
    _output(_api("post", _u("/notifications"), ctx.obj["profile"], json={"host": host, "source": source, "payload": payload}), ctx.obj["fmt"])

@ha.group("host")
def ha_host():
    """What ha-api does with one compute node"""

@ha_host.command("set")
@click.argument("host")
@click.option("--segment", help="Put it into this segment")
@click.option("--no-segment", is_flag=True, help="Take it out of its segment")
@click.option("--reserved/--not-reserved", default=None, help="Keep it empty, for the servers of its segment that lose their node")
@click.option("--maintenance/--no-maintenance", default=None, help="Leave it alone when it is silent; its servers are not moved")
@click.pass_context
def ha_host_set(ctx, host, segment, no_segment, reserved, maintenance):
    """Change the segment, reservation or maintenance of a node"""
    if segment and no_segment:
        raise click.UsageError("--segment and --no-segment exclude each other")
    body = {k: v for k, v in (("reserved", reserved), ("maintenance", maintenance)) if v is not None}
    if segment or no_segment:
        body["segment"] = segment or None
    if not body:
        raise click.UsageError("nothing to change")
    _output(_api("patch", _u(f"/hosts/{host}"), ctx.obj["profile"], json=body), ctx.obj["fmt"])

@ha.group("segment")
def ha_segment():
    """Nodes that stand in for each other, for example those of a rack"""

METHODS = click.Choice(["auto", "reserved_host", "auto_priority", "rh_priority"])

def _segment_options(f):
    for option in (
        click.option("--protect-all/--protect-chosen", default=None, help="Protect every server on its nodes, or only those of `ha protect`"),
        click.option("--max-down", type=click.IntRange(1, 100), help="Percent of its nodes; when more are silent at once nothing is moved (default 50, from 3 nodes on)"),
        click.option("--method", type=METHODS, help="Where servers go: other nodes of the segment (auto, the default), its reserved ones, or one before the other"),
        click.option("--description"),
    ):
        f = option(f)
    return f

def _segment_body(description, method, max_down, protect_all) -> dict:
    return {k: v for k, v in (("description", description), ("recovery_method", method), ("max_down_percent", max_down), ("protect_all", protect_all)) if v is not None}

@ha_segment.command("list")
@click.pass_context
def ha_segment_list(ctx):
    _output(_api("get", _u("/segments"), ctx.obj["profile"])["items"], ctx.obj["fmt"], ["name", "recovery_method", "max_down_percent", "protect_all", "hosts", "description"])

@ha_segment.command("show")
@click.argument("segment")
@click.pass_context
def ha_segment_show(ctx, segment):
    _output(_api("get", _u(f"/segments/{segment}"), ctx.obj["profile"]), ctx.obj["fmt"])

@ha_segment.command("create")
@click.argument("name")
@_segment_options
@click.pass_context
def ha_segment_create(ctx, name, **options):
    _output(_api("post", _u("/segments"), ctx.obj["profile"], json={"name": name, **_segment_body(**options)}), ctx.obj["fmt"])

@ha_segment.command("update")
@click.argument("segment")
@click.option("--name", help="A new name")
@_segment_options
@click.pass_context
def ha_segment_update(ctx, segment, name, **options):
    body = _segment_body(**options) | ({"name": name} if name else {})
    if not body:
        raise click.UsageError("nothing to change")
    _output(_api("patch", _u(f"/segments/{segment}"), ctx.obj["profile"], json=body), ctx.obj["fmt"])

@ha_segment.command("delete")
@click.argument("segment")
@click.pass_context
def ha_segment_delete(ctx, segment):
    _api("delete", _u(f"/segments/{segment}"), ctx.obj["profile"])
