import json

import click

from cloudx_cli.app import cli
from cloudx_cli.common import DEFAULT_URLS, _api, _output


def _template(path):
    with open(path, encoding="utf-8") as f:
        return f.read()  # the server parses JSON/YAML text itself


def _params(pairs):
    return dict(p.split("=", 1) for p in pairs)


@cli.group("stack")
@click.pass_context
def stack(ctx):
    """Manage orchestration stacks (Heat-like templates)"""


@stack.command("list")
@click.option("--status", default=None)
@click.pass_context
def stack_list(ctx, status):
    q = f"?status={status}" if status else ""
    data = _api("get", f"{DEFAULT_URLS['orchestration']}/stacks{q}", ctx.obj["profile"])
    _output(data.get("stacks", data), ctx.obj["fmt"], ["id", "stack_name", "stack_status", "stack_status_reason", "creation_time"])


@stack.command("show")
@click.argument("ref")
@click.pass_context
def stack_show(ctx, ref):
    _output(_api("get", f"{DEFAULT_URLS['orchestration']}/stacks/{ref}", ctx.obj["profile"]), ctx.obj["fmt"])


@stack.command("create")
@click.argument("name")
@click.option("--template", "-t", "template", required=True, type=click.Path(exists=True, dir_okay=False))
@click.option("--parameter", "-p", "params", multiple=True, metavar="KEY=VALUE")
@click.option("--no-rollback", is_flag=True)
@click.pass_context
def stack_create(ctx, name, template, params, no_rollback):
    payload = {"name": name, "template": _template(template), "parameters": _params(params), "disable_rollback": no_rollback}
    _output(_api("post", f"{DEFAULT_URLS['orchestration']}/stacks", ctx.obj["profile"], json=payload), ctx.obj["fmt"])


@stack.command("update")
@click.argument("ref")
@click.option("--template", "-t", "template", required=True, type=click.Path(exists=True, dir_okay=False))
@click.option("--parameter", "-p", "params", multiple=True, metavar="KEY=VALUE")
@click.option("--no-rollback", is_flag=True, help="Stop where it fails, instead of taking the update back")
@click.option("--dry-run", is_flag=True, help="Only show what would happen to every resource")
@click.pass_context
def stack_update(ctx, ref, template, params, no_rollback, dry_run):
    payload = {"template": _template(template), "parameters": _params(params), "rollback": not no_rollback}
    if dry_run:
        data = _api("post", f"{DEFAULT_URLS['orchestration']}/stacks/{ref}/preview", ctx.obj["profile"], json=payload)
        return _output(data["changes"], ctx.obj["fmt"], ["resource_name", "resource_type", "action", "properties"])
    _api("put", f"{DEFAULT_URLS['orchestration']}/stacks/{ref}", ctx.obj["profile"], json=payload)
    click.echo(f"Stack {ref} update started")


@stack.command("delete")
@click.argument("ref")
@click.pass_context
def stack_delete(ctx, ref):
    _api("delete", f"{DEFAULT_URLS['orchestration']}/stacks/{ref}", ctx.obj["profile"])
    click.echo(f"Stack {ref} delete started")


@stack.command("resources")
@click.argument("ref")
@click.pass_context
def stack_resources(ctx, ref):
    data = _api("get", f"{DEFAULT_URLS['orchestration']}/stacks/{ref}/resources", ctx.obj["profile"])
    _output(data.get("resources", data), ctx.obj["fmt"], ["resource_name", "resource_type", "resource_status", "physical_resource_id", "resource_status_reason"])


@stack.command("events")
@click.argument("ref")
@click.pass_context
def stack_events(ctx, ref):
    data = _api("get", f"{DEFAULT_URLS['orchestration']}/stacks/{ref}/events", ctx.obj["profile"])
    _output(data.get("events", data), ctx.obj["fmt"], ["event_time", "resource_name", "resource_status", "resource_status_reason"])


@stack.command("outputs")
@click.argument("ref")
@click.pass_context
def stack_outputs(ctx, ref):
    click.echo(json.dumps(_api("get", f"{DEFAULT_URLS['orchestration']}/stacks/{ref}/outputs", ctx.obj["profile"]), indent=2))


@stack.command("suspend")
@click.argument("ref")
@click.pass_context
def stack_suspend(ctx, ref):
    _api("post", f"{DEFAULT_URLS['orchestration']}/stacks/{ref}/actions", ctx.obj["profile"], json={"suspend": None})
    click.echo(f"Stack {ref} suspend started")


@stack.command("resume")
@click.argument("ref")
@click.pass_context
def stack_resume(ctx, ref):
    _api("post", f"{DEFAULT_URLS['orchestration']}/stacks/{ref}/actions", ctx.obj["profile"], json={"resume": None})
    click.echo(f"Stack {ref} resume started")


@stack.command("check")
@click.argument("ref")
@click.pass_context
def stack_check(ctx, ref):
    """Compare every resource with what the stack gave it. One that is gone is made again by the next update."""
    data = _api("post", f"{DEFAULT_URLS['orchestration']}/stacks/{ref}/check", ctx.obj["profile"])
    rows = [{**r, "differences": "; ".join(f"{d['property']}: {d['expected']} -> {d['actual']}" for d in r["differences"])} for r in data["resources"]]
    _output(data["resources"] if ctx.obj["fmt"] == "json" else rows, ctx.obj["fmt"], ["resource_name", "resource_type", "drift", "differences"])


@stack.command("cancel")
@click.argument("ref")
@click.pass_context
def stack_cancel(ctx, ref):
    """End a creation or an update that is running: it is taken back."""
    _api("post", f"{DEFAULT_URLS['orchestration']}/stacks/{ref}/actions", ctx.obj["profile"], json={"cancel": None})
    click.echo(f"Stack {ref} is being cancelled")
