import re

import click

from cloudx_cli.app import cli
from cloudx_cli.common import DEFAULT_URLS, _api, _output


def _step(change):
    """GROUP, GROUP:2 or GROUP:50%"""
    def action(value):
        group, colon, amount = value.partition(":")
        m = re.fullmatch(r"([1-9][0-9]{0,3})(%?)", amount)
        if not group or (colon and not m):
            raise ValueError
        return {"type": "scaling_group", "group_id": group, "change": change, **({"amount": int(m[1]), "unit": "percent" if m[2] else "servers"} if m else {})}
    return action


ACTIONS = {"webhook": lambda v: {"type": "webhook", "url": v}, "topic": lambda v: {"type": "topic", "topic": v},
           "scale-out": _step("add"), "scale-in": _step("remove")}


def _alarms(ctx, method, path="", **kw):
    return _api(method, f"{DEFAULT_URLS['telemetry']}/telemetry/alarms{path}", ctx.obj["profile"], **kw)


@cli.group("alarm")
@click.pass_context
def alarm(ctx):
    """Alarms on metrics, and what they do"""


@alarm.command("list")
@click.pass_context
def alarm_list(ctx):
    rows = [{**a, "rule": f"{a['combine']} of {len(a['alarms'])} alarms" if a.get("combine") else
             f"{a['statistic']} {a['metric_type']} {a['comparison']} {a['threshold']:g} for {a['evaluation_periods']} x {a['period']} s"} for a in _alarms(ctx, "get")]
    _output(rows, ctx.obj["fmt"], ["id", "name", "rule", "target", "enabled", "state", "state_reason"])


@alarm.command("show")
@click.argument("alarm_id")
@click.pass_context
def alarm_show(ctx, alarm_id):
    _output(_alarms(ctx, "get", f"/{alarm_id}"), ctx.obj["fmt"])


def _action(ctx, param, values):
    out = []
    for value in values:
        state, _, what = value.partition("=")
        kind, _, target = what.partition(":")
        try:
            if state not in ("alarm", "ok", "insufficient_data") or kind not in ACTIONS or not target:
                raise ValueError
            out.append({"on": state, **ACTIONS[kind](target)})
        except ValueError:
            raise click.BadParameter(f"{value!r} is not STATE=webhook:URL, STATE=topic:NAME, STATE=scale-out:GROUP or STATE=scale-in:GROUP; "
                                     "GROUP:2 is two servers, GROUP:50% half as many as there are") from None
    return out


def _settings(command):
    for option in reversed((
            click.option("--metric", "metric_type", help="Such as cpu_percent; see cloudx telemetry metric-type-list"),
            click.option("--comparison", type=click.Choice([">", ">=", "<", "<="])),
            click.option("--threshold", type=float),
            click.option("--period", type=int, help="Seconds, at least 60  [default: 300]"),
            click.option("--evaluation-periods", type=int, help="So many periods in a row  [default: 1]"),
            click.option("--statistic", type=click.Choice(["avg", "min", "max", "sum", "count"]), help="Over a period  [default: avg]"),
            click.option("--target", type=click.Choice(["project", "each", "resource", "group"]),
                         help="The average of the project (default), or each server, volume or load balancer by itself"),
            click.option("--resource", "--instance", "resource_id", help="Only this server, volume or load balancer"),
            click.option("--group", "group_id", help="The average of the servers of this scaling group"),
            click.option("--combine", type=click.Choice(["and", "or"]), help="Of other alarms, instead of a metric"),
            click.option("--alarm", "alarms", multiple=True, help="Id of an alarm to combine; repeat it"),
            click.option("--action", "actions", multiple=True, callback=_action, metavar="STATE=WHAT:TARGET",
                         help="On alarm, ok or insufficient_data: webhook:URL, topic:NAME, scale-out:GROUP or scale-in:GROUP, with :2 or :50% behind it for more than one server. Up to 5"))):
        command = option(command)
    return command


def _given(settings):
    return {k: list(v) if isinstance(v, tuple) else v for k, v in settings.items() if v is not None and v != () and v != []}


@alarm.command("create")
@click.argument("name")
@_settings
@click.pass_context
def alarm_create(ctx, name, **settings):
    """Shows the secret of each webhook, once"""
    _output(_alarms(ctx, "post", json={"name": name, **_given(settings)}), ctx.obj["fmt"])


@alarm.command("update")
@click.argument("alarm_id")
@click.option("--name")
@_settings
@click.option("--no-actions", is_flag=True)
@click.pass_context
def alarm_update(ctx, alarm_id, no_actions, **settings):
    """Changes what is given; --action replaces all actions"""
    body = _given(settings) | ({"actions": []} if no_actions else {})
    if not body:
        raise click.UsageError("Nothing to change")
    _output(_alarms(ctx, "patch", f"/{alarm_id}", json=body), ctx.obj["fmt"])


@alarm.command("enable")
@click.argument("alarm_id")
@click.pass_context
def alarm_enable(ctx, alarm_id):
    _alarms(ctx, "patch", f"/{alarm_id}", json={"enabled": True})
    click.echo(f"Alarm {alarm_id} is on")


@alarm.command("disable")
@click.argument("alarm_id")
@click.pass_context
def alarm_disable(ctx, alarm_id):
    _alarms(ctx, "patch", f"/{alarm_id}", json={"enabled": False})
    click.echo(f"Alarm {alarm_id} is off")


@alarm.command("history")
@click.argument("alarm_id")
@click.pass_context
def alarm_history(ctx, alarm_id):
    _output(_alarms(ctx, "get", f"/{alarm_id}/history"), ctx.obj["fmt"], ["at", "old_state", "new_state", "value", "reason"])


@alarm.command("delivery-list")
@click.argument("alarm_id")
@click.pass_context
def alarm_delivery_list(ctx, alarm_id):
    """What the actions did"""
    _output(_alarms(ctx, "get", f"/{alarm_id}/deliveries"), ctx.obj["fmt"], ["created_at", "type", "state", "status", "attempts", "response_code", "error"])


@alarm.command("delete")
@click.argument("alarm_id")
@click.pass_context
def alarm_delete(ctx, alarm_id):
    _alarms(ctx, "delete", f"/{alarm_id}")
    click.echo(f"Alarm {alarm_id} deleted")
