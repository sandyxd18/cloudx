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
    _output(_api("get", _u("/hosts"), ctx.obj["profile"])["items"], ctx.obj["fmt"], ["host", "state", "last_seen", "fails", "has_iqn", "address"])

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
