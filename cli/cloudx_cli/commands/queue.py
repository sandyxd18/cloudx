import json

import click

from cloudx_cli.app import cli
from cloudx_cli.common import DEFAULT_URLS, _api, _output

SETTINGS = {"description": "description", "ttl": "default_ttl", "delay": "default_delay", "max_bytes": "max_message_bytes", "dead_letter": "dead_letter_queue",
            "max_claims": "max_claims"}
MESSAGE = ["id", "body", "state", "ttl", "deliveries"]


def _u(path: str) -> str:
    return f"{DEFAULT_URLS['messaging']}{path}"


def _call(ctx, method: str, path: str, **kw):
    return _api(method, _u(path), ctx.obj["profile"], **kw)


def _settings(f):
    for option in reversed([
        click.option("--description"),
        click.option("--metadata", multiple=True, metavar="KEY=VALUE", help="can be given several times; with `set` it replaces all metadata"),
        click.option("--ttl", type=int, help="how long a message is kept when it does not say so itself: 60 to 1209600 seconds"),
        click.option("--delay", type=int, help="how long a new message is hidden when it does not say so itself: 0 to 900 seconds"),
        click.option("--max-bytes", type=int, help="largest message, up to 65536"),
        click.option("--dead-letter", metavar="QUEUE", help="where messages go that were claimed --max-claims times without an ack"),
        click.option("--max-claims", type=int, help="1 to 100, together with --dead-letter"),
    ]):
        f = option(f)
    return f


def _body(options: dict) -> dict:
    body = {SETTINGS[k]: v for k, v in options.items() if k in SETTINGS and v is not None}
    return {**body, **_metadata(options["metadata"])}


def _metadata(pairs) -> dict:
    if bad := [m for m in pairs if "=" not in m]:
        raise click.BadParameter(f"{bad[0]!r}: use KEY=VALUE", param_hint="--metadata")
    return {"metadata": dict(m.split("=", 1) for m in pairs)} if pairs else {}


def _json_or_text(body: str):
    try:
        return json.loads(body)
    except ValueError:
        return body


@cli.group("queue")
def queue():
    """Message queues (Zaqar-like)"""


@queue.command("list")
@click.pass_context
def queue_list(ctx):
    _output(_call(ctx, "get", "/queues")["items"], ctx.obj["fmt"], ["id", "name", "project_id", "messages", "bytes", "dead_letter_queue"])


@queue.command("create")
@click.argument("name")
@_settings
@click.pass_context
def queue_create(ctx, name, **options):
    _output(_call(ctx, "put", f"/queues/{name}", json=_body(options)), ctx.obj["fmt"])


@queue.command("show")
@click.argument("name")
@click.pass_context
def queue_show(ctx, name):
    """Settings of a queue; NAME may be its id"""
    _output(_call(ctx, "get", f"/queues/{name}"), ctx.obj["fmt"])


@queue.command("set")
@click.argument("name")
@_settings
@click.option("--no-dead-letter", is_flag=True, help="messages come back until their time is over")
@click.pass_context
def queue_set(ctx, name, no_dead_letter, **options):
    """Change settings; those that are not given stay"""
    body = _body(options)
    if no_dead_letter:
        if "dead_letter_queue" in body or "max_claims" in body:
            raise click.UsageError("--no-dead-letter does not go with --dead-letter or --max-claims")
        body.update(dead_letter_queue=None, max_claims=None)
    if not body:
        raise click.UsageError("nothing to change")
    _output(_call(ctx, "patch", f"/queues/{name}", json=body), ctx.obj["fmt"])


@queue.command("delete")
@click.argument("name")
@click.pass_context
def queue_delete(ctx, name):
    _call(ctx, "delete", f"/queues/{name}")


@queue.command("purge")
@click.argument("name")
@click.option("--yes", is_flag=True, help="do not ask")
@click.pass_context
def queue_purge(ctx, name, yes):
    """Delete every message of a queue, also claimed ones"""
    if not yes:
        click.confirm(f"Delete all messages of {name}?", abort=True)
    _output(_call(ctx, "post", f"/queues/{name}/purge"), ctx.obj["fmt"])


@queue.command("stats")
@click.argument("name")
@click.pass_context
def queue_stats(ctx, name):
    _output(_call(ctx, "get", f"/queues/{name}/stats"), ctx.obj["fmt"])


@queue.command("usage")
@click.pass_context
def queue_usage(ctx):
    """What the project uses of its quota"""
    _output(_call(ctx, "get", "/usage"), ctx.obj["fmt"])


@queue.command("post")
@click.argument("name")
@click.argument("body")
@click.option("--ttl", type=int, help="seconds, 60 to 1209600 (default: that of the queue)")
@click.option("--delay", type=int, help="hide the message for so many seconds, 0 to 900 (default: that of the queue)")
@click.pass_context
def queue_post(ctx, name, body, ttl, delay):
    """BODY is JSON, or plain text if it does not parse."""
    message = {"body": _json_or_text(body), "ttl": ttl, "delay": delay}
    message = {k: v for k, v in message.items() if k == "body" or v is not None}
    _output(_call(ctx, "post", f"/queues/{name}/messages", json={"messages": [message]}), ctx.obj["fmt"])


@queue.command("peek")
@click.argument("name")
@click.option("--limit", type=int, default=10, help="up to 50")
@click.option("--marker", type=int, help="the id after which to go on")
@click.pass_context
def queue_peek(ctx, name, limit, marker):
    """Look at messages without claiming them"""
    r = _call(ctx, "get", f"/queues/{name}/messages?limit={limit}" + (f"&marker={marker}" if marker is not None else ""))
    _output(r["items"], ctx.obj["fmt"], MESSAGE)
    if r.get("next"):
        click.echo(f"more: --marker {r['next']}", err=True)


@queue.command("message")
@click.argument("name")
@click.argument("message_id")
@click.pass_context
def queue_message(ctx, name, message_id):
    """One message, without claiming it"""
    _output(_call(ctx, "get", f"/queues/{name}/messages/{message_id}"), ctx.obj["fmt"])


@queue.command("claim")
@click.argument("name")
@click.option("--ttl", type=int, default=300)
@click.option("--limit", type=int, default=10)
@click.pass_context
def queue_claim(ctx, name, ttl, limit):
    r = _call(ctx, "post", f"/queues/{name}/claims?ttl={ttl}&limit={limit}")
    click.echo(f"claim_id: {r['claim_id']}")
    _output(r["items"], ctx.obj["fmt"], ["id", "body", "deliveries"])


@queue.command("claim-show")
@click.argument("name")
@click.argument("claim_id")
@click.pass_context
def queue_claim_show(ctx, name, claim_id):
    """The messages of a claim, and how long it lasts"""
    r = _call(ctx, "get", f"/queues/{name}/claims/{claim_id}")
    click.echo(f"ttl: {r['ttl']}")
    _output(r["items"], ctx.obj["fmt"], ["id", "body", "deliveries"])


@queue.command("claim-renew")
@click.argument("name")
@click.argument("claim_id")
@click.option("--ttl", type=int, default=300, help="seconds from now, 30 to 43200")
@click.pass_context
def queue_claim_renew(ctx, name, claim_id, ttl):
    """Keep a claim for longer"""
    _call(ctx, "patch", f"/queues/{name}/claims/{claim_id}?ttl={ttl}")


@queue.command("claim-release")
@click.argument("name")
@click.argument("claim_id")
@click.pass_context
def queue_claim_release(ctx, name, claim_id):
    """Give the messages of a claim back at once"""
    _call(ctx, "delete", f"/queues/{name}/claims/{claim_id}")


@queue.command("ack")
@click.argument("name")
@click.argument("message_ids", nargs=-1, required=True, metavar="MESSAGE_ID...")
@click.option("--claim", "claim_id", default=None, help="claim_id from `queue claim`")
@click.pass_context
def queue_ack(ctx, name, message_ids, claim_id):
    """Delete messages (after processing them), up to 20 at once."""
    if len(message_ids) == 1:
        _call(ctx, "delete", f"/queues/{name}/messages/{message_ids[0]}" + (f"?claim_id={claim_id}" if claim_id else ""))
        return
    r = _call(ctx, "delete", f"/queues/{name}/messages?ids={','.join(message_ids)}" + (f"&claim_id={claim_id}" if claim_id else ""))
    if left := [f"{i} (claimed by somebody else)" for i in r["claimed"]] + [f"{i} (not found)" for i in r["not_found"]]:
        raise click.ClickException(f"deleted {len(r['deleted'])}, not deleted: {', '.join(left)}")


@queue.command("pop")
@click.argument("name")
@click.option("--limit", type=int, default=1, help="up to 20")
@click.pass_context
def queue_pop(ctx, name, limit):
    """Take messages and delete them in one step"""
    _output(_call(ctx, "post", f"/queues/{name}/pop?limit={limit}")["items"], ctx.obj["fmt"], ["id", "body", "deliveries"])


# ── topics ───────────────────────────────────────────────────────────────────

@cli.group("topic")
def topic():
    """Topics: a published message goes to all subscriptions (queues and webhooks)"""


def _topic_settings(f):
    f = click.option("--metadata", multiple=True, metavar="KEY=VALUE", help="can be given several times; with `set` it replaces all metadata")(f)
    return click.option("--description")(f)


def _topic_body(description, metadata) -> dict:
    return {**({} if description is None else {"description": description}), **_metadata(metadata)}


@topic.command("list")
@click.pass_context
def topic_list(ctx):
    _output(_call(ctx, "get", "/topics")["items"], ctx.obj["fmt"], ["id", "name", "project_id", "subscriptions", "description"])


@topic.command("create")
@click.argument("name")
@_topic_settings
@click.pass_context
def topic_create(ctx, name, description, metadata):
    _output(_call(ctx, "put", f"/topics/{name}", json=_topic_body(description, metadata)), ctx.obj["fmt"])


@topic.command("show")
@click.argument("name")
@click.pass_context
def topic_show(ctx, name):
    """A topic; NAME may be its id"""
    _output(_call(ctx, "get", f"/topics/{name}"), ctx.obj["fmt"])


@topic.command("set")
@click.argument("name")
@_topic_settings
@click.pass_context
def topic_set(ctx, name, description, metadata):
    """Change what is given"""
    body = _topic_body(description, metadata)
    if not body:
        raise click.UsageError("nothing to change")
    _output(_call(ctx, "patch", f"/topics/{name}", json=body), ctx.obj["fmt"])


@topic.command("delete")
@click.argument("name")
@click.pass_context
def topic_delete(ctx, name):
    """Delete a topic with its subscriptions; messages in queues stay"""
    _call(ctx, "delete", f"/topics/{name}")


@topic.command("publish")
@click.argument("name")
@click.argument("body")
@click.pass_context
def topic_publish(ctx, name, body):
    """BODY is JSON, or plain text if it does not parse."""
    _output(_call(ctx, "post", f"/topics/{name}/messages", json={"messages": [{"body": _json_or_text(body)}]}), ctx.obj["fmt"])


@topic.command("subscribe")
@click.argument("name")
@click.option("--queue", "queue_name", metavar="QUEUE", help="a queue of the same project")
@click.option("--url", help="http(s) address that gets every message with POST")
@click.option("--secret", help="to sign the requests, 16 to 128 characters (default: a new one)")
@click.option("--dead-letter", metavar="QUEUE", help="where messages go that --url did not take")
@click.option("--ttl", type=int, help="seconds after which the subscription ends, 60 to 31622400 (default: never)")
@click.pass_context
def topic_subscribe(ctx, name, queue_name, url, secret, dead_letter, ttl):
    """Send what is published to a queue or a webhook"""
    if (queue_name is None) == (url is None):
        raise click.UsageError("give either --queue or --url")
    body = {"queue": queue_name, "url": url, "secret": secret, "dead_letter_queue": dead_letter, "ttl": ttl}
    r = _call(ctx, "post", f"/topics/{name}/subscriptions", json={k: v for k, v in body.items() if v is not None})
    _output(r, ctx.obj["fmt"])
    if url is not None:
        click.echo("Keep the secret: it will not be shown again.", err=True)


@topic.command("subscriptions")
@click.argument("name")
@click.pass_context
def topic_subscriptions(ctx, name):
    _output(_call(ctx, "get", f"/topics/{name}/subscriptions")["items"], ctx.obj["fmt"], ["id", "type", "queue", "url", "waiting", "dead_letter_queue", "expires_at"])


@topic.command("subscription")
@click.argument("name")
@click.argument("subscription_id")
@click.pass_context
def topic_subscription(ctx, name, subscription_id):
    """One subscription"""
    _output(_call(ctx, "get", f"/topics/{name}/subscriptions/{subscription_id}"), ctx.obj["fmt"])


@topic.command("subscription-set")
@click.argument("name")
@click.argument("subscription_id")
@click.option("--ttl", type=int, help="the subscription ends so many seconds from now")
@click.option("--no-ttl", is_flag=True, help="it does not end")
@click.option("--secret", help="a new secret of a webhook, 16 to 128 characters")
@click.option("--dead-letter", metavar="QUEUE", help="where messages go that the webhook did not take")
@click.option("--no-dead-letter", is_flag=True)
@click.pass_context
def topic_subscription_set(ctx, name, subscription_id, ttl, no_ttl, secret, dead_letter, no_dead_letter):
    """Change a subscription"""
    if (no_ttl and ttl is not None) or (no_dead_letter and dead_letter is not None):
        raise click.UsageError("an option and its --no- option do not go together")
    body = {k: v for k, v in {"ttl": ttl, "secret": secret, "dead_letter_queue": dead_letter}.items() if v is not None}
    body.update({"ttl": None} if no_ttl else {}, **({"dead_letter_queue": None} if no_dead_letter else {}))
    if not body:
        raise click.UsageError("nothing to change")
    _output(_call(ctx, "patch", f"/topics/{name}/subscriptions/{subscription_id}", json=body), ctx.obj["fmt"])


@topic.command("unsubscribe")
@click.argument("name")
@click.argument("subscription_id")
@click.pass_context
def topic_unsubscribe(ctx, name, subscription_id):
    """Delete a subscription, and what still waits for its webhook"""
    _call(ctx, "delete", f"/topics/{name}/subscriptions/{subscription_id}")


@topic.command("deliveries")
@click.argument("name")
@click.argument("subscription_id")
@click.option("--state", type=click.Choice(["pending", "delivered", "failed"]))
@click.option("--limit", type=int, default=20, help="up to 100")
@click.option("--marker", type=int, help="the id after which to go on")
@click.pass_context
def topic_deliveries(ctx, name, subscription_id, state, limit, marker):
    """What came of the messages to a webhook, the newest first"""
    query = f"limit={limit}" + (f"&state={state}" if state else "") + (f"&marker={marker}" if marker is not None else "")
    r = _call(ctx, "get", f"/topics/{name}/subscriptions/{subscription_id}/deliveries?{query}")
    _output(r["items"], ctx.obj["fmt"], ["id", "message_id", "state", "attempts", "response_code", "error", "next_try_in"])
    if r.get("next"):
        click.echo(f"more: --marker {r['next']}", err=True)
