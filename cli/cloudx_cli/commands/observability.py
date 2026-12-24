import json
import sys

import click
import requests

from cloudx_cli.app import cli
from cloudx_cli.common import DEFAULT_URLS, _api, _get_token, _headers, _output


# ═══════════════════════════════════════════════════════════════════════════════
# TELEMETRY
# ═══════════════════════════════════════════════════════════════════════════════
@cli.group("telemetry")
@click.pass_context
def telemetry(ctx):
    """Observability metrics & Prometheus export"""


def _which(command):
    """The options that choose resources."""
    for option in (click.option("--resource-type", type=click.Choice(["server", "volume", "load_balancer"])),
                   click.option("--resource", "--instance", "resource_id", help="Id of a server, volume or load balancer"),
                   click.option("--project", "project_id", help="Project id (admins)")):
        command = option(command)
    return command


def _telemetry(ctx, path, **params):
    return _api("get", f"{DEFAULT_URLS['telemetry']}/telemetry/{path}", ctx.obj["profile"], params={k: v for k, v in params.items() if v is not None})


@telemetry.command("metric-type-list")
@click.pass_context
def telemetry_metric_type_list(ctx):
    """What is measured"""
    _output(_telemetry(ctx, "metric-types"), ctx.obj["fmt"], ["name", "resource_type", "unit", "description"])


@telemetry.command("metric-list")
@click.option("--type", "metric_type")
@_which
@click.option("--limit", type=int, default=50, show_default=True)
@click.pass_context
def telemetry_metric_list(ctx, **filters):
    """Single values, the newest first"""
    _output(_telemetry(ctx, "metrics", **filters), ctx.obj["fmt"], ["timestamp", "resource_type", "resource_id", "metric_type", "value", "unit"])


@telemetry.command("series")
@click.argument("metric_type")
@_which
@click.option("--hours", type=int, default=1, show_default=True)
@click.option("--granularity", type=click.Choice(["auto", "raw", "minute", "hour", "day"]), default="auto", show_default=True)
@click.pass_context
def telemetry_series(ctx, metric_type, **filters):
    """One metric over time; without --resource over all of them"""
    _output(_telemetry(ctx, "series", metric_type=metric_type, **filters), ctx.obj["fmt"], ["timestamp", "avg", "min", "max", "count"])


@telemetry.command("metric-create")
@click.option("--instance", "instance_id", required=True)
@click.option("--type", "metric_type", required=True)
@click.option("--value", type=float, required=True)
@click.option("--unit", default=None)
@click.option("--host", default=None)
@click.pass_context
def telemetry_metric_create(ctx, instance_id, metric_type, value, unit, host):
    payload = {"instance_id": instance_id, "metric_type": metric_type, "value": value}
    if unit: payload["unit"] = unit
    if host: payload["host"] = host
    data = _api("post", f"{DEFAULT_URLS['telemetry']}/telemetry/metrics", ctx.obj["profile"], json=payload)
    _output(data, ctx.obj["fmt"])


@telemetry.command("stats")
@click.option("--type", "metric_type")
@_which
@click.option("--hours", type=int, default=1, show_default=True)
@click.pass_context
def telemetry_stats(ctx, **filters):
    """Average, minimum, maximum and newest value of each metric"""
    _output(_telemetry(ctx, "stats", **filters), ctx.obj["fmt"], ["metric_type", "resource_type", "resource_id", "unit", "count", "avg", "min", "max", "last"])


@telemetry.command("server-stats")
@click.argument("instance_id")
@click.pass_context
def telemetry_server_stats(ctx, instance_id):
    data = _api("get", f"{DEFAULT_URLS['telemetry']}/telemetry/instances/{instance_id}/stats", ctx.obj["profile"])
    _output(data, ctx.obj["fmt"])


@telemetry.command("prometheus")
@click.pass_context
def telemetry_prometheus(ctx):
    """Dump Prometheus exposition format to stdout"""
    token = _get_token(ctx.obj["profile"])
    headers = {"X-Auth-Token": token} if token else {}
    r = requests.get(f"{DEFAULT_URLS['telemetry']}/metrics", headers=headers, timeout=30)
    if not r.ok:
        click.echo(f"❌ Prometheus export failed (HTTP {r.status_code}): {r.text}", err=True)
        sys.exit(1)
    click.echo(r.text)


# ═══════════════════════════════════════════════════════════════════════════════
# BILLING
# ═══════════════════════════════════════════════════════════════════════════════
@cli.group("billing")
@click.pass_context
def billing(ctx):
    """Usage rating, invoices, and PDF generation"""


@billing.command("rating-sheet-list")
@click.option("--all", "everything", is_flag=True, help="Also the inactive ones: types that are measured but not charged")
@click.pass_context
def billing_rating_sheet_list(ctx, everything):
    data = _api("get", f"{DEFAULT_URLS['billing']}/billing/rating-sheets", ctx.obj["profile"],
                params={"active_only": "false"} if everything else {})
    _output(data, ctx.obj["fmt"], ["id", "resource_type", "project_id", "volume_type", "tiers", "rate_per_unit", "unit", "currency", "is_active"])


def _tiers(ctx, param, values):
    """100:0 -> {"up_to": "100", "rate": "0"}"""
    if any(v.count(":") != 1 for v in values):
        raise click.BadParameter("write UP_TO:RATE, for example 100:0")
    return [dict(zip(("up_to", "rate"), v.split(":"))) for v in values]


TIER = click.option("--tier", "tiers", multiple=True, callback=_tiers, metavar="UP_TO:RATE",
                    help="Rate of the first amounts of a project each month, 100:0 = the first 100 are free; repeat it, the lowest first. --rate-per-unit is for the rest")
VALID_FROM = click.option("--valid-from", help="When the price begins, like 2027-02-01T00:00:00Z (now by default)")


@billing.command("rating-sheet-create")
@click.option("--resource-type", required=True)
@click.option("--unit", default="hour")
@click.option("--rate-per-unit", type=float, required=True)
@TIER
@click.option("--project", "project_id", help="Only for this project")
@click.option("--volume-type", help="Only for volumes of this type")
@VALID_FROM
@click.option("--currency", help="Has to be the currency of the cloud (settings-show)")
@click.option("--description", default=None)
@click.pass_context
def billing_rating_sheet_create(ctx, **options):
    payload = {k: v for k, v in options.items() if v not in (None, [])}
    data = _api("post", f"{DEFAULT_URLS['billing']}/billing/rating-sheets", ctx.obj["profile"], json=payload)
    _output(data, ctx.obj["fmt"])


@billing.command("rating-sheet-show")
@click.argument("sheet_id")
@click.pass_context
def billing_rating_sheet_show(ctx, sheet_id):
    data = _api("get", f"{DEFAULT_URLS['billing']}/billing/rating-sheets/{sheet_id}", ctx.obj["profile"])
    _output(data, ctx.obj["fmt"])


@billing.command("rating-sheet-update")
@click.argument("sheet_id")
@click.option("--resource-type")
@click.option("--unit")
@click.option("--rate-per-unit", type=float)
@TIER
@click.option("--no-tiers", is_flag=True, help="One rate for everything")
@VALID_FROM
@click.option("--currency")
@click.option("--description")
@click.option("--active/--inactive", "is_active", default=None)
@click.pass_context
def billing_rating_sheet_update(ctx, sheet_id, no_tiers, **options):
    """Partial update: only the flags you pass are changed. What was used before --valid-from keeps its price"""
    payload = {k: v for k, v in options.items() if v not in (None, [])} | ({"tiers": None} if no_tiers else {})
    if not payload:
        click.echo("❌ Nothing to update", err=True)
        sys.exit(1)
    data = _api("patch", f"{DEFAULT_URLS['billing']}/billing/rating-sheets/{sheet_id}", ctx.obj["profile"], json=payload)
    _output(data, ctx.obj["fmt"])


@billing.command("rate-list")
@click.argument("sheet_id")
@click.pass_context
def billing_rate_list(ctx, sheet_id):
    """What a rating sheet cost and will cost, the newest first"""
    data = _api("get", f"{DEFAULT_URLS['billing']}/billing/rating-sheets/{sheet_id}/rates", ctx.obj["profile"])
    _output(data, ctx.obj["fmt"], ["id", "valid_from", "tiers", "rate_per_unit", "is_active"])


@billing.command("rate-delete")
@click.argument("sheet_id")
@click.argument("rate_id")
@click.pass_context
def billing_rate_delete(ctx, sheet_id, rate_id):
    """Take back a price that is planned"""
    _api("delete", f"{DEFAULT_URLS['billing']}/billing/rating-sheets/{sheet_id}/rates/{rate_id}", ctx.obj["profile"])
    click.echo(f"✓ Rate {rate_id} deleted")


@billing.command("settings-show")
@click.pass_context
def billing_settings_show(ctx):
    """Currency and tax of the cloud"""
    _output(_api("get", f"{DEFAULT_URLS['billing']}/billing/settings", ctx.obj["profile"]), ctx.obj["fmt"])


@billing.command("settings-update")
@click.option("--currency", help="Three letters. Converts nothing: the prices keep their numbers")
@click.option("--tax-rate", type=float, help="0.11 is 11%")
@click.pass_context
def billing_settings_update(ctx, **options):
    """For the invoices that are made from now on"""
    payload = {k: v for k, v in options.items() if v is not None}
    if not payload:
        click.echo("❌ Nothing to update", err=True)
        sys.exit(1)
    _output(_api("patch", f"{DEFAULT_URLS['billing']}/billing/settings", ctx.obj["profile"], json=payload), ctx.obj["fmt"])


@billing.command("usage-list")
@click.option("--project")
@click.option("--resource-type")
@click.option("--year", type=int)
@click.option("--month", type=int)
@click.option("--limit", type=int, default=100)
@click.pass_context
def billing_usage_list(ctx, project, resource_type, year, month, limit):
    """What each resource used this month, or in --year and --month, and what it costs. No rate: it is not charged"""
    if bool(year) != bool(month):
        click.echo("❌ --year and --month must be given together", err=True)
        sys.exit(1)
    q = {"project_id": project, "resource_type": resource_type, "year": year, "month": month, "limit": limit}
    data = _api("get", f"{DEFAULT_URLS['billing']}/billing/usage", ctx.obj["profile"], params={k: v for k, v in q.items() if v is not None})
    _output(data, ctx.obj["fmt"], ["project_id", "resource_type", "resource_name", "resource_id", "quantity", "unit", "rate_per_unit", "total_cost"])


@billing.command("usage-create")
@click.option("--project", "project_id", required=True)
@click.option("--resource-type", required=True)
@click.option("--resource-id", default=None)
@click.option("--quantity", type=float, required=True)
@click.option("--unit", default="hour")
@click.option("--rate-per-unit", type=float, required=True)
@click.option("--period-start", required=True)
@click.option("--period-end", required=True)
@click.pass_context
def billing_usage_create(ctx, project_id, resource_type, resource_id, quantity, unit, rate_per_unit, period_start, period_end):
    payload = {
        "project_id": project_id,
        "resource_type": resource_type,
        "quantity": quantity,
        "unit": unit,
        "rate_per_unit": rate_per_unit,
        "period_start": period_start,
        "period_end": period_end,
    }
    if resource_id: payload["resource_id"] = resource_id
    data = _api("post", f"{DEFAULT_URLS['billing']}/billing/usage-records", ctx.obj["profile"], json=payload)
    _output(data, ctx.obj["fmt"])


@billing.command("invoice-list")
@click.option("--project")
@click.option("--status")
@click.pass_context
def billing_invoice_list(ctx, project, status):
    params = "?"
    if project: params += f"project_id={project}&"
    if status:  params += f"status={status}&"
    data = _api("get", f"{DEFAULT_URLS['billing']}/billing/invoices{params}", ctx.obj["profile"])
    _output(data, ctx.obj["fmt"], ["id", "invoice_number", "project_id", "status", "currency", "subtotal", "tax_amount", "total", "created_at"])


@billing.command("invoice-create")
@click.option("--project", "project_id")
@click.option("--year", type=int)
@click.option("--month", type=int)
@click.option("--period-start")
@click.option("--period-end")
@click.option("--notes")
@click.pass_context
def billing_invoice_create(ctx, project_id, year, month, period_start, period_end, notes):
    """Create an invoice of a month that is over, the last one by default (409 if it already exists)."""
    if bool(year) != bool(month):
        click.echo("❌ --year and --month must be given together", err=True)
        sys.exit(1)
    q = {"project_id": project_id, "year": year, "month": month,
         "period_start": period_start, "period_end": period_end, "notes": notes}
    data = _api("post", f"{DEFAULT_URLS['billing']}/billing/invoices", ctx.obj["profile"],
                params={k: v for k, v in q.items() if v is not None})
    _output(data, ctx.obj["fmt"])


@billing.command("invoice-show")
@click.argument("invoice_id")
@click.pass_context
def billing_invoice_show(ctx, invoice_id):
    """Show an invoice with its line items"""
    data = _api("get", f"{DEFAULT_URLS['billing']}/billing/invoices/{invoice_id}", ctx.obj["profile"])
    if ctx.obj["fmt"] == "json":
        return _output(data, "json")
    items = data.pop("items", [])
    _output(data, ctx.obj["fmt"])
    click.echo("\nItems:")
    _output(items, ctx.obj["fmt"], ["resource_type", "description", "resource_id", "quantity", "unit", "rate_per_unit", "total"])


def _invoice_step(ctx, invoice_id, step):
    data = _api("post", f"{DEFAULT_URLS['billing']}/billing/invoices/{invoice_id}/{step}", ctx.obj["profile"])
    data.pop("items", None)
    _output(data, ctx.obj["fmt"])


@billing.command("invoice-issue")
@click.argument("invoice_id")
@click.pass_context
def billing_invoice_issue(ctx, invoice_id):
    """Issue a draft; from then on it does not change"""
    _invoice_step(ctx, invoice_id, "issue")


@billing.command("invoice-pay")
@click.argument("invoice_id")
@click.pass_context
def billing_invoice_pay(ctx, invoice_id):
    """Note that an issued invoice was paid"""
    _invoice_step(ctx, invoice_id, "pay")


@billing.command("invoice-void")
@click.argument("invoice_id")
@click.pass_context
def billing_invoice_void(ctx, invoice_id):
    """Void an invoice; its period gets a new one only with invoice-create"""
    _invoice_step(ctx, invoice_id, "void")


@billing.command("invoice-csv")
@click.argument("invoice_id")
@click.option("--out", default=None, help="Output file path (invoice-<id>.csv by default)")
@click.pass_context
def billing_invoice_csv(ctx, invoice_id, out):
    """Save the lines of an invoice as CSV"""
    r = requests.get(f"{DEFAULT_URLS['billing']}/billing/invoices/{invoice_id}/csv", headers=_headers(ctx.obj["profile"]), timeout=60)
    if not r.ok:
        click.echo(f"❌ HTTP {r.status_code}: {r.text}", err=True)
        sys.exit(1)
    out = out or f"invoice-{invoice_id}.csv"
    with open(out, "w", newline="", encoding="utf-8") as f:
        f.write(r.text)
    click.echo(f"✓ Invoice CSV saved to {out}")


@billing.command("invoice-pdf")
@click.argument("invoice_id")
@click.option("--out", default=None, help="Output file path (.pdf or .html)")
@click.pass_context
def billing_invoice_pdf(ctx, invoice_id, out):
    data = _api("post", f"{DEFAULT_URLS['billing']}/billing/invoices/{invoice_id}/pdf", ctx.obj["profile"])
    if "pdf_base64" in data:
        import base64
        out_file = out or f"invoice-{invoice_id}.pdf"
        with open(out_file, "wb") as f:
            f.write(base64.b64decode(data["pdf_base64"]))
        click.echo(f"✓ Invoice PDF saved to {out_file}")
    elif "html" in data:
        out_file = out or f"invoice-{invoice_id}.html"
        with open(out_file, "w") as f:
            f.write(data["html"])
        click.echo(f"✓ Invoice HTML saved to {out_file} (WeasyPrint not installed on server)")
    else:
        _output(data, ctx.obj["fmt"])


@billing.command("cost-show")
@click.option("--project", "project_id")
@click.option("--domain", "domain_id", help="All projects of a domain")
@click.option("--year", type=int)
@click.option("--month", type=int)
@click.option("--by", type=click.Choice(["day", "type", "project", "resource"]), help="Where the costs come from; without it the totals")
@click.pass_context
def billing_cost_show(ctx, by, **filters):
    """The costs of this month, or of --year and --month, without tax: until now, the forecast, and the month before"""
    data = _api("get", f"{DEFAULT_URLS['billing']}/billing/costs", ctx.obj["profile"], params={k: v for k, v in filters.items() if v is not None})
    if ctx.obj["fmt"] == "json":
        return _output(data, "json")
    if by:
        rows, columns = {"day": ("days", ["date", "total", "by_type"]), "type": ("by_type", ["resource_type", "quantity", "unit", "cost"]),
                         "project": ("by_project", ["project_id", "cost"]), "resource": ("resources", ["project_id", "resource_name", "resource_id", "types", "cost"])}[by]
        return _output(data[rows], ctx.obj["fmt"], columns)
    before = data["previous"]
    _output({"month": data["period_start"][:7], "until": data["until"], "currency": data["currency"], "total": data["total"], "forecast": data["forecast"],
             "month before": before["total"], "month before, same time": before["same_time"]}, ctx.obj["fmt"])


def _notify(ctx, param, values):
    """webhook:https://... -> {"type": "webhook", "url": "https://..."}"""
    out = []
    for v in values:
        kind, _, target = v.partition(":")
        if kind not in ("webhook", "topic") or not target:
            raise click.BadParameter("it is webhook:URL or topic:NAME")
        out.append({"type": kind, "url" if kind == "webhook" else "topic": target})
    return out


def _budget_options(command):
    for option in (click.option("--notify", "notifications", multiple=True, callback=_notify, metavar="WHAT:TARGET", help="webhook:URL or topic:NAME; repeat it for more"),
                   click.option("--threshold", "thresholds", type=int, multiple=True, help="Percent of the amount; repeat it (default 50, 80 and 100)"),
                   click.option("--basis", type=click.Choice(["actual", "forecast"]), help="Compare the costs until now (default), or the forecast of the month")):
        command = option(command)
    return command


def _budget_body(options):
    return {k: list(v) if isinstance(v, tuple) else v for k, v in options.items() if v not in (None, (), [])}


@billing.command("budget-list")
@click.option("--project", "project_id")
@click.pass_context
def billing_budget_list(ctx, project_id):
    data = _api("get", f"{DEFAULT_URLS['billing']}/billing/budgets", ctx.obj["profile"], params={"project_id": project_id} if project_id else {})
    _output(data, ctx.obj["fmt"], ["id", "name", "project_id", "domain_id", "amount", "currency", "basis", "cost", "forecast", "percent"])


@billing.command("budget-show")
@click.argument("budget_id")
@click.pass_context
def billing_budget_show(ctx, budget_id):
    _output(_api("get", f"{DEFAULT_URLS['billing']}/billing/budgets/{budget_id}", ctx.obj["profile"]), ctx.obj["fmt"])


@billing.command("budget-create")
@click.argument("name")
@click.option("--amount", type=float, required=True, help="For a month, in the currency of the cloud, without tax")
@_budget_options
@click.option("--project", "project_id", help="Another project than that of the token")
@click.option("--domain", "domain_id", help="All projects of a domain together")
@click.pass_context
def billing_budget_create(ctx, **options):
    """A warning when the costs of a month reach a part of an amount. The secrets of webhooks are shown only here"""
    if options["project_id"] and options["domain_id"]:
        raise click.UsageError("--project or --domain, not both")
    _output(_api("post", f"{DEFAULT_URLS['billing']}/billing/budgets", ctx.obj["profile"], json=_budget_body(options)), ctx.obj["fmt"])


@billing.command("budget-update")
@click.argument("budget_id")
@click.option("--name")
@click.option("--amount", type=float)
@_budget_options
@click.option("--no-notifications", is_flag=True)
@click.pass_context
def billing_budget_update(ctx, budget_id, no_notifications, **options):
    """Changes what is given; --notify and --threshold replace all there are"""
    url, body = f"{DEFAULT_URLS['billing']}/billing/budgets/{budget_id}", _budget_body(options)
    if no_notifications:
        body["notifications"] = []
    if not body:
        raise click.UsageError("nothing to change")
    if body.get("notifications"):   # one that stays keeps its secret
        have = {n.get("url") or n["topic"]: n["id"] for n in _api("get", url, ctx.obj["profile"])["notifications"]}
        for n in body["notifications"]:
            if known := have.pop(n.get("url") or n["topic"], None):
                n["id"] = known
    _output(_api("patch", url, ctx.obj["profile"], json=body), ctx.obj["fmt"])


@billing.command("budget-delete")
@click.argument("budget_id")
@click.pass_context
def billing_budget_delete(ctx, budget_id):
    _api("delete", f"{DEFAULT_URLS['billing']}/billing/budgets/{budget_id}", ctx.obj["profile"])
    click.echo(f"✓ Budget {budget_id} deleted")


@billing.command("budget-delivery-list")
@click.argument("budget_id")
@click.pass_context
def billing_budget_delivery_list(ctx, budget_id):
    """The warnings that were sent"""
    _output(_api("get", f"{DEFAULT_URLS['billing']}/billing/budgets/{budget_id}/deliveries", ctx.obj["profile"]), ctx.obj["fmt"],
            ["created_at", "month", "threshold", "type", "status", "attempts", "response_code", "error", "next_retry_at"])


@billing.command("summary")
@click.argument("project_id", required=False)
@click.pass_context
def billing_summary(ctx, project_id):
    url = f"{DEFAULT_URLS['billing']}/billing/summary"
    if project_id:
        url += f"/{project_id}"
    data = _api("get", url, ctx.obj["profile"])
    _output(data, ctx.obj["fmt"])


# ═══════════════════════════════════════════════════════════════════════════════
# EVENT
# ═══════════════════════════════════════════════════════════════════════════════
@cli.group("event")
@click.pass_context
def event(ctx):
    """Event log and webhook subscription management"""


@event.command("emit")
@click.option("--type", "event_type", required=True)
@click.option("--resource-type", default="instance")
@click.option("--resource-id")
@click.option("--payload", default="{}")
@click.pass_context
def event_emit(ctx, event_type, resource_type, resource_id, payload):
    try:
        body = json.loads(payload)
    except Exception as exc:
        click.echo(f"❌ Invalid JSON payload: {exc}", err=True)
        sys.exit(1)
    data = {"event_type": event_type, "resource_type": resource_type, "payload": body}
    if resource_id: data["resource_id"] = resource_id
    out = _api("post", f"{DEFAULT_URLS['event']}/events/emit", ctx.obj["profile"], json=data)
    _output(out, ctx.obj["fmt"])


@event.command("type-list")
@click.pass_context
def event_type_list(ctx):
    data = _api("get", f"{DEFAULT_URLS['event']}/events/types", ctx.obj["profile"])
    items = data.get("event_types", data) if isinstance(data, dict) else data
    _output(items, ctx.obj["fmt"], ["event_type", "resource_type", "description"])


@event.command("log-list")
@click.option("--type", "event_type", multiple=True, help="Event type, or the start of one followed by *, such as 'volume.*'. Repeatable.")
@click.option("--resource-type")
@click.option("--resource-id")
@click.option("--project", "project_id", help="Project id (admins)")
@click.option("--user", "user_id", help="Id of the user who acted")
@click.option("--source", type=click.Choice(["system", "user"]), help="system: sent by CloudX; user: sent with 'event emit'")
@click.option("--since", help="Time, such as 2026-12-01T00:00:00Z")
@click.option("--until")
@click.option("--marker", type=int, help="Id of the last event of the page before")
@click.option("--limit", type=int, default=50, show_default=True)
@click.pass_context
def event_log_list(ctx, event_type, **filters):
    """List events, the newest first"""
    params = {k: v for k, v in {"event_type": list(event_type), **filters}.items() if v}
    data = _api("get", f"{DEFAULT_URLS['event']}/events/logs", ctx.obj["profile"], params=params)
    _output(data, ctx.obj["fmt"], ["id", "timestamp", "event_type", "resource_type", "resource_id", "user_id"])


@event.command("log-show")
@click.argument("event_id", type=int)
@click.pass_context
def event_log_show(ctx, event_id):
    """Show an event with its payload"""
    _output(_api("get", f"{DEFAULT_URLS['event']}/events/logs/{event_id}", ctx.obj["profile"]), ctx.obj["fmt"])


@event.group("subscription")
@click.pass_context
def event_subscription(ctx):
    """Manage webhook subscriptions"""


TYPES_HELP = "Event type, the start of one followed by * such as 'volume.*', or '*'. Repeatable."


@event_subscription.command("create")
@click.argument("name")
@click.option("--endpoint-url", required=True)
@click.option("--event-type", "event_types", multiple=True, required=True, help=TYPES_HELP)
@click.option("--secret", help="Signs the requests. Without it CloudX makes one and shows it once.")
@click.option("--all-projects", is_flag=True, help="Events of the whole cloud (system admins)")
@click.pass_context
def event_subscription_create(ctx, name, endpoint_url, event_types, secret, all_projects):
    """Send events to a URL"""
    payload = {"name": name, "endpoint_url": endpoint_url, "event_types": list(event_types)}
    if secret: payload["secret"] = secret
    if all_projects: payload["all_projects"] = True
    data = _api("post", f"{DEFAULT_URLS['event']}/events/subscriptions", ctx.obj["profile"], json=payload)
    _output(data, ctx.obj["fmt"])


@event_subscription.command("set")
@click.argument("sub_id")
@click.option("--name")
@click.option("--endpoint-url")
@click.option("--event-type", "event_types", multiple=True, help=TYPES_HELP + " Replaces all of them.")
@click.option("--secret", help="A secret of your own")
@click.option("--new-secret", is_flag=True, help="Make a new secret and show it once")
@click.option("--enable/--disable", "is_active", default=None, help="Turned off, new events are not kept for it")
@click.pass_context
def event_subscription_set(ctx, sub_id, name, endpoint_url, event_types, secret, new_secret, is_active):
    """Change a webhook subscription"""
    if secret and new_secret:
        raise click.UsageError("--secret and --new-secret exclude each other")
    body = {k: v for k, v in {"name": name, "endpoint_url": endpoint_url, "event_types": list(event_types) or None, "secret": secret,
                              "is_active": is_active}.items() if v is not None}
    if new_secret:
        body["secret"] = None
    if not body:
        raise click.UsageError("nothing to change")
    _output(_api("patch", f"{DEFAULT_URLS['event']}/events/subscriptions/{sub_id}", ctx.obj["profile"], json=body), ctx.obj["fmt"])


@event_subscription.command("list")
@click.pass_context
def event_subscription_list(ctx):
    data = _api("get", f"{DEFAULT_URLS['event']}/events/subscriptions", ctx.obj["profile"])
    _output(data, ctx.obj["fmt"], ["id", "name", "endpoint_url", "event_types", "is_active", "all_projects"])


@event_subscription.command("show")
@click.argument("sub_id")
@click.pass_context
def event_subscription_show(ctx, sub_id):
    data = _api("get", f"{DEFAULT_URLS['event']}/events/subscriptions/{sub_id}", ctx.obj["profile"])
    _output(data, ctx.obj["fmt"])


@event_subscription.command("delete")
@click.argument("sub_id")
@click.pass_context
def event_subscription_delete(ctx, sub_id):
    _api("delete", f"{DEFAULT_URLS['event']}/events/subscriptions/{sub_id}", ctx.obj["profile"])
    click.echo(f"✓ Subscription {sub_id} deleted")


@event.command("delivery-list")
@click.option("--subscription", "subscription_id", type=int)
@click.option("--status", type=click.Choice(["pending", "success", "failed"]))
@click.option("--marker", type=int, help="Id of the last delivery of the page before")
@click.option("--limit", type=int, default=50, show_default=True)
@click.pass_context
def event_delivery_list(ctx, **filters):
    """What came of the events sent to webhooks, the newest first (kept for 7 days)"""
    data = _api("get", f"{DEFAULT_URLS['event']}/events/deliveries", ctx.obj["profile"], params={k: v for k, v in filters.items() if v})
    _output(data, ctx.obj["fmt"], ["id", "subscription_id", "event_type", "status", "response_code", "attempts", "last_error", "created_at"])


@event.command("delivery-retry")
@click.argument("delivery_id")
@click.pass_context
def event_delivery_retry(ctx, delivery_id):
    data = _api("post", f"{DEFAULT_URLS['event']}/events/deliveries/{delivery_id}/retry", ctx.obj["profile"])
    _output(data, ctx.obj["fmt"])
