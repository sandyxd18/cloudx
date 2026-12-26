import click

from cloudx_cli.app import cli
from cloudx_cli.common import DEFAULT_URLS, _api, _output

def _u(path: str) -> str:
    return f"{DEFAULT_URLS['reservation']}{path}"

@cli.group("reservation")
def reservation():
    """Capacity leases (Blazar-like): places for servers on the nodes, for a time"""

@reservation.command("list")
@click.pass_context
def reservation_list(ctx):
    _output(_api("get", _u("/leases"), ctx.obj["profile"])["items"], ctx.obj["fmt"], ["id", "name", "flavor", "amount", "held", "used", "start_at", "end_at", "status"])

@reservation.command("show")
@click.argument("ref")
@click.pass_context
def reservation_show(ctx, ref):
    _output(_api("get", _u(f"/leases/{ref}"), ctx.obj["profile"]), ctx.obj["fmt"])

@reservation.command("create")
@click.argument("name")
@click.option("--flavor", required=True)
@click.option("--amount", type=int, default=1)
@click.option("--start", "start_at", default=None, help="ISO time, UTC unless it carries an offset; now when left out")
@click.option("--end", "end_at", required=True)
@click.option("--on-end", type=click.Choice(["keep", "delete"]), default=None, help="What happens to its servers at the end; keep is the default. \"delete\" also deletes their root volumes")
@click.pass_context
def reservation_create(ctx, name, flavor, amount, start_at, end_at, on_end):
    body = {"name": name, "flavor": flavor, "amount": amount, "end_at": end_at, **{k: v for k, v in (("start_at", start_at), ("on_end", on_end)) if v}}
    _output(_api("post", _u("/leases"), ctx.obj["profile"], json=body), ctx.obj["fmt"])

@reservation.command("update")
@click.argument("ref")
@click.option("--name", default=None)
@click.option("--end", "end_at", default=None, help="ISO time, UTC unless it carries an offset; at most 30 days after the start")
@click.option("--amount", type=int, default=None)
@click.option("--on-end", type=click.Choice(["keep", "delete"]), default=None, help="What happens to its servers at the end")
@click.pass_context
def reservation_update(ctx, ref, **changes):
    """Rename a lease, move its end, or change how many servers it has places for"""
    body = {k: v for k, v in changes.items() if v is not None}
    if not body:
        raise click.UsageError("nothing to change: give --name, --end, --amount or --on-end")
    _output(_api("patch", _u(f"/leases/{ref}"), ctx.obj["profile"], json=body), ctx.obj["fmt"])

@reservation.command("delete")
@click.argument("ref")
@click.pass_context
def reservation_delete(ctx, ref):
    _api("delete", _u(f"/leases/{ref}"), ctx.obj["profile"])

@reservation.command("capacity")
@click.option("--start", "start_at", default=None)
@click.option("--end", "end_at", default=None)
@click.pass_context
def reservation_capacity(ctx, start_at, end_at):
    params = {k: v for k, v in (("start", start_at), ("end", end_at)) if v}
    _output(_api("get", _u("/capacity"), ctx.obj["profile"], params=params), ctx.obj["fmt"])
