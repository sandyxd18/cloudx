import click

from cloudx_cli.app import cli
from cloudx_cli.common import DEFAULT_URLS, _api, _output


# ═══════════════════════════════════════════════════════════════════════════════
# ORCHESTRATION / AUTO-SCALING
# ═══════════════════════════════════════════════════════════════════════════════
@cli.group("scaling-group")
@click.pass_context
def scaling_group(ctx):
    """Auto-scaling group orchestration"""


@scaling_group.command("list")
@click.pass_context
def scaling_group_list(ctx):
    data = _api("get", f"{DEFAULT_URLS['orchestration']}/scaling-groups", ctx.obj["profile"])
    _output(data, ctx.obj["fmt"], ["id", "name", "min_instances", "max_instances", "target_cpu_percent", "status"])


@scaling_group.command("show")
@click.argument("group_id")
@click.pass_context
def scaling_group_show(ctx, group_id):
    data = _api("get", f"{DEFAULT_URLS['orchestration']}/scaling-groups/{group_id}", ctx.obj["profile"])
    _output(data, ctx.obj["fmt"])


@scaling_group.command("create")
@click.argument("name")
@click.option("--image", "image_id", required=True)
@click.option("--flavor", "flavor_id", required=True)
@click.option("--network", "network_id", required=True)
@click.option("--min-instances", type=int, default=1, show_default=True, help="The group makes these by itself")
@click.option("--max-instances", type=int, default=5, show_default=True)
@click.option("--target-cpu", "target_cpu_percent", type=int, default=70, show_default=True)
@click.option("--no-target-cpu", is_flag=True, help="Only alarms and scale-out/scale-in change it")
@click.option("--cooldown", "cooldown_seconds", type=int, default=300)
@click.option("--scale-in-cooldown", "scale_in_cooldown_seconds", type=int, default=600)
@click.option("--description", default=None)
@click.pass_context
def scaling_group_create(ctx, name, image_id, flavor_id, network_id, min_instances,
                         max_instances, target_cpu_percent, no_target_cpu, cooldown_seconds, scale_in_cooldown_seconds, description):
    payload = {
        "name": name,
        "image_id": image_id,
        "flavor_id": flavor_id,
        "network_id": network_id,
        "min_instances": min_instances,
        "max_instances": max_instances,
        "target_cpu_percent": None if no_target_cpu else target_cpu_percent,
        "cooldown_seconds": cooldown_seconds,
        "scale_in_cooldown_seconds": scale_in_cooldown_seconds,
    }
    if description: payload["description"] = description
    data = _api("post", f"{DEFAULT_URLS['orchestration']}/scaling-groups", ctx.obj["profile"], json=payload)
    _output(data, ctx.obj["fmt"])


@scaling_group.command("update")
@click.argument("group_id")
@click.option("--min-instances", type=int, default=None)
@click.option("--max-instances", type=int, default=None)
@click.option("--target-cpu", "target_cpu_percent", type=int, default=None)
@click.option("--no-target-cpu", is_flag=True, help="Only alarms and scale-out/scale-in change it")
@click.option("--cooldown", "cooldown_seconds", type=int, default=None)
@click.option("--scale-in-cooldown", "scale_in_cooldown_seconds", type=int, default=None)
@click.pass_context
def scaling_group_update(ctx, group_id, min_instances, max_instances, target_cpu_percent, no_target_cpu, cooldown_seconds, scale_in_cooldown_seconds):
    payload = {}
    if min_instances is not None:      payload["min_instances"] = min_instances
    if max_instances is not None:      payload["max_instances"] = max_instances
    if target_cpu_percent is not None: payload["target_cpu_percent"] = target_cpu_percent
    if no_target_cpu:                  payload["target_cpu_percent"] = None
    if cooldown_seconds is not None:   payload["cooldown_seconds"] = cooldown_seconds
    if scale_in_cooldown_seconds is not None: payload["scale_in_cooldown_seconds"] = scale_in_cooldown_seconds
    if not payload:
        click.echo("Nothing to update.")
        return
    data = _api("patch", f"{DEFAULT_URLS['orchestration']}/scaling-groups/{group_id}", ctx.obj["profile"], json=payload)
    _output(data, ctx.obj["fmt"])


@scaling_group.command("delete")
@click.argument("group_id")
@click.option("--keep-servers", is_flag=True, help="Its servers stay, and are ordinary servers from then on")
@click.option("--yes", "-y", is_flag=True, help="Do not ask")
@click.pass_context
def scaling_group_delete(ctx, group_id, keep_servers, yes):
    """Delete a group and its servers."""
    url = f"{DEFAULT_URLS['orchestration']}/scaling-groups/{group_id}"
    if not (yes or keep_servers):
        servers = len(_api("get", f"{url}/instances", ctx.obj["profile"]))
        if servers:
            click.confirm(f"Its {servers} server{'s are' if servers > 1 else ' is'} deleted with it (--keep-servers leaves them). Go on?", abort=True, err=True)
    _api("delete", url, ctx.obj["profile"], **({"params": {"keep_servers": "true"}} if keep_servers else {}))
    click.echo(f"✓ Scaling group {group_id} deleted")


@scaling_group.command("scale-out")
@click.argument("group_id")
@click.pass_context
def scaling_group_scale_out(ctx, group_id):
    data = _api("post", f"{DEFAULT_URLS['orchestration']}/scaling-groups/{group_id}/scale-out", ctx.obj["profile"])
    _output(data, ctx.obj["fmt"])


@scaling_group.command("scale-in")
@click.argument("group_id")
@click.pass_context
def scaling_group_scale_in(ctx, group_id):
    data = _api("post", f"{DEFAULT_URLS['orchestration']}/scaling-groups/{group_id}/scale-in", ctx.obj["profile"])
    _output(data, ctx.obj["fmt"])


@scaling_group.command("instance-list")
@click.argument("group_id")
@click.pass_context
def scaling_group_instance_list(ctx, group_id):
    data = _api("get", f"{DEFAULT_URLS['orchestration']}/scaling-groups/{group_id}/instances", ctx.obj["profile"])
    _output(data, ctx.obj["fmt"], ["id", "server_id", "server_name", "status", "created_at"])


@scaling_group.command("history")
@click.argument("group_id")
@click.pass_context
def scaling_group_history(ctx, group_id):
    data = _api("get", f"{DEFAULT_URLS['orchestration']}/scaling-groups/{group_id}/history", ctx.obj["profile"])
    _output(data, ctx.obj["fmt"], ["id", "action", "reason", "server_id", "avg_cpu_before", "instance_count_after", "created_at"])
