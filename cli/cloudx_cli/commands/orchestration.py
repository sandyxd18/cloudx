import re
from urllib.parse import quote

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


def _url(ref: str = "", *more: str) -> str:
    """Of a group, by its id or name."""
    return "/".join([f"{DEFAULT_URLS['orchestration']}/scaling-groups", *([quote(ref, safe="")] if ref else []), *more])


_FROM = [
    click.option("--extra-network", "extra_network_ids", multiple=True, help="One more network of its servers (repeatable)"),
    click.option("--security-group", "security_groups", multiple=True, help="Repeatable"),
    click.option("--key", "key_name", help="Your key pair; the group keeps its public key"),
    click.option("--user-data", type=click.File(), help="A file for cloud-init"),
    click.option("--volume-size", type=int, help="GB of the root volume"),
    click.option("--volume-type"),
    click.option("--zone", "zones", multiple=True, help="Spread the servers over these availability zones (repeatable)"),
    click.option("--drain", "drain_seconds", type=int, help="Seconds that a server has to finish its connections before it leaves the pool"),
    click.option("--replace-broken/--no-replace-broken", default=None, help="Delete a broken server and make another one [new groups do]"),
    click.option("--health", "health_check", type=click.Choice(["server", "load-balancer"]), help="load-balancer: a server that fails the health check of the pool is broken too"),
    click.option("--grace", "grace_seconds", type=int, help="Seconds that a new server has to get ready [300]"),
]
_CLEAR = {"key": ("key_name", None), "user-data": ("user_data", None), "volume-size": ("volume_size", None), "volume-type": ("volume_type", None),
          "security-groups": ("security_groups", []), "extra-networks": ("extra_network_ids", []), "zones": ("zones", [])}


def _made_from(command):
    for option in reversed(_FROM):
        command = option(command)
    return command


def _given(options: dict) -> dict:
    """The body for the options that were used."""
    if options.get("user_data"):
        options["user_data"] = options["user_data"].read()
    return {k: list(v) if isinstance(v, tuple) else v for k, v in options.items() if v is not None and v != ()}


@scaling_group.command("list")
@click.pass_context
def scaling_group_list(ctx):
    data = _api("get", _url(), ctx.obj["profile"])
    _output(data, ctx.obj["fmt"], ["id", "name", "desired_instances", "server_count", "min_instances", "max_instances", "target_cpu_percent", "status", "problem"])


@scaling_group.command("show")
@click.argument("group")
@click.pass_context
def scaling_group_show(ctx, group):
    _output(_api("get", _url(group), ctx.obj["profile"]), ctx.obj["fmt"])


@scaling_group.command("create")
@click.argument("name")
@click.option("--image", "image_id", required=True)
@click.option("--flavor", "flavor_id", required=True)
@click.option("--network", "network_id", required=True)
@click.option("--min-instances", type=int, default=1, show_default=True, help="The group never has fewer")
@click.option("--max-instances", type=int, default=5, show_default=True)
@click.option("--desired", "desired_instances", type=int, help="The number to begin with [default: the minimum]")
@click.option("--target-cpu", "target_cpu_percent", type=int, default=70, show_default=True)
@click.option("--no-target-cpu", is_flag=True, help="Only alarms and users change its number")
@click.option("--cooldown", "cooldown_seconds", type=int, default=300, show_default=True)
@click.option("--scale-in-cooldown", "scale_in_cooldown_seconds", type=int, default=600, show_default=True)
@click.option("--pool", "load_balancer_pool_id", help="Id of the load balancer pool that its servers go into")
@click.option("--port", "load_balancer_port", type=int, help="Port of the servers in the pool [default: that of the pool]")
@click.option("--description")
@_made_from
@click.pass_context
def scaling_group_create(ctx, no_target_cpu, **options):
    """Create a group, and its first servers."""
    payload = {**_given(options), **({"target_cpu_percent": None} if no_target_cpu else {})}
    _output(_api("post", _url(), ctx.obj["profile"], json=payload), ctx.obj["fmt"])


@scaling_group.command("update")
@click.argument("group")
@click.option("--name")
@click.option("--description")
@click.option("--image", "image_id")
@click.option("--flavor", "flavor_id")
@click.option("--network", "network_id")
@click.option("--min-instances", type=int)
@click.option("--max-instances", type=int)
@click.option("--target-cpu", "target_cpu_percent", type=int)
@click.option("--no-target-cpu", is_flag=True, help="Only alarms and users change its number")
@click.option("--cooldown", "cooldown_seconds", type=int)
@click.option("--scale-in-cooldown", "scale_in_cooldown_seconds", type=int)
@click.option("--clear", multiple=True, type=click.Choice(list(_CLEAR)), help="Take this away from new servers (repeatable)")
@_made_from
@click.pass_context
def scaling_group_update(ctx, group, no_target_cpu, clear, **options):
    """Change a group. What its servers are made from (image, flavor, network, key and so on) holds for new servers."""
    payload = _given(options)
    for what in clear:
        field, empty = _CLEAR[what]
        if field in payload:
            raise click.UsageError(f"--clear {what} and a new value for it do not go together")
        payload[field] = empty
    if no_target_cpu:
        payload["target_cpu_percent"] = None
    if not payload:
        click.echo("Nothing to update.")
        return
    _output(_api("patch", _url(group), ctx.obj["profile"], json=payload), ctx.obj["fmt"])


@scaling_group.command("delete")
@click.argument("group")
@click.option("--keep-servers", is_flag=True, help="Its servers stay, and are ordinary servers from then on")
@click.option("--yes", "-y", is_flag=True, help="Do not ask")
@click.pass_context
def scaling_group_delete(ctx, group, keep_servers, yes):
    """Delete a group and its servers."""
    if not (yes or keep_servers):
        servers = len(_api("get", _url(group, "instances"), ctx.obj["profile"]))
        if servers:
            click.confirm(f"Its {servers} server{'s are' if servers > 1 else ' is'} deleted with it (--keep-servers leaves them). Go on?", abort=True, err=True)
    _api("delete", _url(group), ctx.obj["profile"], **({"params": {"keep_servers": "true"}} if keep_servers else {}))
    click.echo(f"✓ Scaling group {group} deleted")


@scaling_group.command("scale")
@click.argument("group")
@click.argument("servers", type=click.IntRange(min=0))
@click.pass_context
def scaling_group_scale(ctx, group, servers):
    """Give a group this number of servers. They are made or deleted one after the other; `show` names the problem if that does not work."""
    _output(_api("post", _url(group, "scale"), ctx.obj["profile"], json={"desired_instances": servers}), ctx.obj["fmt"])


@scaling_group.command("scale-out")
@click.argument("group")
@click.pass_context
def scaling_group_scale_out(ctx, group):
    """One server more."""
    _output(_api("post", _url(group, "scale-out"), ctx.obj["profile"]), ctx.obj["fmt"])


@scaling_group.command("scale-in")
@click.argument("group")
@click.pass_context
def scaling_group_scale_in(ctx, group):
    """One server less."""
    _output(_api("post", _url(group, "scale-in"), ctx.obj["profile"]), ctx.obj["fmt"])


@scaling_group.command("template-list")
@click.argument("group")
@click.pass_context
def scaling_group_template_list(ctx, group):
    """What the servers were made from, the newest version first. New servers get that one."""
    _output(_api("get", _url(group, "templates"), ctx.obj["profile"]), ctx.obj["fmt"],
            ["version", "image_id", "flavor_id", "network_id", "extra_network_ids", "security_group_ids", "key_name", "volume_size", "volume_type", "created_at"])


@scaling_group.command("instance-list")
@click.argument("group")
@click.pass_context
def scaling_group_instance_list(ctx, group):
    _output(_api("get", _url(group, "instances"), ctx.obj["profile"]), ctx.obj["fmt"],
            ["server_id", "server_name", "status", "ready", "ip_address", "zone", "template_version", "protected", "problem", "created_at"])


@scaling_group.command("refresh")
@click.argument("group")
@click.option("--at-once", type=click.IntRange(min=1), help="Servers that are renewed at the same time [a tenth of the group]")
@click.option("--cancel", is_flag=True, help="Stop; the servers stay as they are now")
@click.pass_context
def scaling_group_refresh(ctx, group, at_once, cancel):
    """Renew the servers that were not made from the newest template, some at a time. `show` says how far it is."""
    if cancel and at_once:
        raise click.UsageError("--cancel and --at-once do not go together")
    data = _api("delete", _url(group, "refresh"), ctx.obj["profile"]) if cancel else \
        _api("post", _url(group, "refresh"), ctx.obj["profile"], json={"at_once": at_once} if at_once else {})
    _output(data, ctx.obj["fmt"])


@scaling_group.command("protect")
@click.argument("group")
@click.argument("server")
@click.option("--off", is_flag=True, help="The group may delete it again")
@click.pass_context
def scaling_group_protect(ctx, group, server, off):
    """The group never deletes this server, not even when it is broken."""
    _output(_api("put", _url(group, "instances", quote(server, safe="")), ctx.obj["profile"], json={"protected": not off}), ctx.obj["fmt"])


@scaling_group.command("attach")
@click.argument("group")
@click.argument("server")
@click.option("--no-protect", is_flag=True, help="The group may delete it like its other servers")
@click.pass_context
def scaling_group_attach(ctx, group, server, no_protect):
    """Bring in a server that is there already. The group has one more from then on, and does not delete this one."""
    _output(_api("post", _url(group, "attach"), ctx.obj["profile"], json={"server": server, "protected": not no_protect}), ctx.obj["fmt"])


@scaling_group.command("detach")
@click.argument("group")
@click.argument("server")
@click.option("--replace", is_flag=True, help="Make another one in its place")
@click.pass_context
def scaling_group_detach(ctx, group, server, replace):
    """Take a server out of the group and its pool. It is not deleted."""
    _output(_api("post", _url(group, "detach"), ctx.obj["profile"], json={"server": server, "replace": replace}), ctx.obj["fmt"])


@scaling_group.group("schedule")
def scaling_group_schedule():
    """Other limits at certain times"""


@scaling_group_schedule.command("add")
@click.argument("group")
@click.option("--cron", required=True, help='Minute, hour, day of the month, month, day of the week: "0 8 * * 1-5" is 8:00 from Monday to Friday')
@click.option("--timezone", default="UTC", show_default=True, help="Such as Asia/Jakarta")
@click.option("--min", "min_instances", type=click.IntRange(min=0), help="The minimum from then on")
@click.option("--max", "max_instances", type=click.IntRange(min=1), help="The maximum from then on")
@click.option("--desired", "desired_instances", type=click.IntRange(min=0), help="The number of servers at that time")
@click.pass_context
def scaling_group_schedule_add(ctx, group, **options):
    """Give a group other limits, or another number of servers, every time that it is due. A second schedule takes them back."""
    _output(_api("post", _url(group, "schedules"), ctx.obj["profile"], json=_given(options)), ctx.obj["fmt"])


@scaling_group_schedule.command("list")
@click.argument("group")
@click.pass_context
def scaling_group_schedule_list(ctx, group):
    _output(_api("get", _url(group, "schedules"), ctx.obj["profile"]), ctx.obj["fmt"],
            ["id", "cron", "timezone", "min_instances", "max_instances", "desired_instances", "next_at", "last_at", "problem"])


@scaling_group_schedule.command("delete")
@click.argument("group")
@click.argument("schedule_id")
@click.pass_context
def scaling_group_schedule_delete(ctx, group, schedule_id):
    """The limits that it set last stay."""
    _api("delete", _url(group, "schedules", quote(schedule_id, safe="")), ctx.obj["profile"])
    click.echo(f"✓ Schedule {schedule_id} deleted")


@scaling_group.group("webhook")
def scaling_group_webhook():
    """Addresses that change a group without a login"""


def _change(ctx, param, value):
    m = re.fullmatch(r"([+-])([1-9][0-9]{0,2}|1000)(%?)", value)
    if not m or (m[1] == "-" and m[3] and int(m[2]) > 100):
        raise click.BadParameter(f"{value!r} is not a change such as +2, -1, +50% or -25%")
    return {"change": "add" if m[1] == "+" else "remove", "amount": int(m[2]), "unit": "percent" if m[3] else "servers"}


@scaling_group_webhook.command("create")
@click.argument("group")
@click.option("--change", required=True, callback=_change, help="+2, -1, +50% or -25%: what a call does")
@click.option("--name", help="For you, and for the history of the group")
@click.pass_context
def scaling_group_webhook_create(ctx, group, change, name):
    """Make an address that changes the group when a program sends a POST to it. It is a secret, and shown only now."""
    _output(_api("post", _url(group, "webhooks"), ctx.obj["profile"], json={**({"name": name} if name else {}), **change}), ctx.obj["fmt"])


@scaling_group_webhook.command("list")
@click.argument("group")
@click.pass_context
def scaling_group_webhook_list(ctx, group):
    _output(_api("get", _url(group, "webhooks"), ctx.obj["profile"]), ctx.obj["fmt"], ["id", "name", "change", "amount", "unit", "last_called_at", "last_result", "created_at"])


@scaling_group_webhook.command("delete")
@click.argument("group")
@click.argument("webhook_id")
@click.pass_context
def scaling_group_webhook_delete(ctx, group, webhook_id):
    """The address does nothing from then on."""
    _api("delete", _url(group, "webhooks", quote(webhook_id, safe="")), ctx.obj["profile"])
    click.echo(f"✓ Webhook {webhook_id} deleted")


@scaling_group.command("history")
@click.argument("group")
@click.pass_context
def scaling_group_history(ctx, group):
    """The newest first."""
    _output(_api("get", _url(group, "history"), ctx.obj["profile"]), ctx.obj["fmt"],
            ["id", "action", "reason", "server_id", "avg_cpu_before", "instance_count_after", "created_at"])
