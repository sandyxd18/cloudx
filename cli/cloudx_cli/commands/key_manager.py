import base64
import sys

import click
import requests

from cloudx_cli.app import cli
from cloudx_cli.common import DEFAULT_URLS, _all_pages, _api, _headers, _output


def _url(path: str = "") -> str:
    return f"{DEFAULT_URLS['key-manager']}{path}"


# ═══════════════════════════════════════════════════════════════════════════════
# KEY MANAGER / SECRETS
# ═══════════════════════════════════════════════════════════════════════════════
@cli.group("secret")
@click.pass_context
def secret(ctx):
    """Manage encrypted secrets (LUKS keys, certificates, passphrases)"""


@secret.command("list")
@click.option("--name", help="only secrets with this name")
@click.option("--type", "secret_type", help="symmetric, public, private, passphrase, certificate, opaque")
@click.option("--limit", type=int)
@click.option("--offset", type=int)
@click.pass_context
def secret_list(ctx, name, secret_type, limit, offset):
    params = {k: v for k, v in (("name", name), ("secret_type", secret_type), ("limit", limit), ("offset", offset)) if v is not None}
    paged = limit is not None or offset is not None
    data = _api("get", _url("/secrets"), ctx.obj["profile"], params=params) if paged else _all_pages(_api, _url("/secrets"), ctx.obj["profile"], params)
    _output(data, ctx.obj["fmt"], ["id", "name", "secret_type", "algorithm", "bit_length", "expiration", "project_id"])


def _payload_fields(payload, payload_file, binary, content_type):
    if payload is not None and payload_file is not None:
        raise click.UsageError("give at most one of --payload and --payload-file")
    if payload_file is not None:
        raw = payload_file.read()
        payload = base64.b64encode(raw).decode("ascii") if binary else raw.decode("utf-8")
    elif payload is not None and binary:
        payload = base64.b64encode(payload.encode("utf-8")).decode("ascii")
    fields = {}
    if payload is not None:
        fields["payload"] = payload
        if binary:
            fields["payload_content_encoding"] = "base64"
            content_type = content_type or "application/octet-stream"
        if content_type:
            fields["payload_content_type"] = content_type
    return fields


@secret.command("create")
@click.argument("name")
@click.option("--payload", help="Secret payload content / passphrase; leave out to give it later with `secret put`")
@click.option("--payload-file", type=click.File("rb"), help="Read the payload from a file (a PEM certificate, for one)")
@click.option("--binary", is_flag=True, help="The payload is binary: it is sent as base64 and returned as the same bytes")
@click.option("--content-type", help="text/plain (default) or application/octet-stream with --binary")
@click.option("--type", "secret_type", default="symmetric", help="symmetric, public, private, passphrase, certificate, opaque")
@click.option("--algorithm", default="aes")
@click.option("--bit-length", type=int, default=256)
@click.option("--expiration", help="when the secret stops existing, ISO 8601 (2031-01-01T00:00:00Z)")
@click.option("--metadata", "metadata", multiple=True, help="KEY=VALUE, repeatable")
@click.pass_context
def secret_create(ctx, name, payload, payload_file, binary, content_type, secret_type, algorithm, bit_length, expiration, metadata):
    body = {"name": name, "secret_type": secret_type, "algorithm": algorithm, "bit_length": bit_length,
            **_payload_fields(payload, payload_file, binary, content_type)}
    if expiration:
        body["expiration"] = expiration
    if metadata:
        body["metadata"] = dict(_pair(m) for m in metadata)
    data = _api("post", _url("/secrets"), ctx.obj["profile"], json=body)
    _output(data, ctx.obj["fmt"])


def _pair(text: str) -> tuple[str, str]:
    key, sep, value = text.partition("=")
    if not sep or not key:
        raise click.UsageError(f"{text!r} is not KEY=VALUE")
    return key, value


@secret.command("put")
@click.argument("secret_id")
@click.option("--payload")
@click.option("--payload-file", type=click.File("rb"))
@click.option("--binary", is_flag=True)
@click.option("--content-type")
@click.pass_context
def secret_put(ctx, secret_id, payload, payload_file, binary, content_type):
    """Give the payload of a secret that was made without one (once)"""
    fields = _payload_fields(payload, payload_file, binary, content_type)
    if "payload" not in fields:
        raise click.UsageError("give --payload or --payload-file")
    _api("put", _url(f"/secrets/{secret_id}"), ctx.obj["profile"], json=fields)
    click.echo(f"✓ Payload of {secret_id} stored")


@secret.command("show")
@click.argument("secret_id")
@click.pass_context
def secret_show(ctx, secret_id):
    data = _api("get", _url(f"/secrets/{secret_id}"), ctx.obj["profile"])
    _output(data, ctx.obj["fmt"])


@secret.command("payload")
@click.argument("secret_id")
@click.option("--out", help="write the bytes to this file instead of stdout")
@click.pass_context
def secret_payload(ctx, secret_id, out):
    """The payload as it was given (binary payloads come back as their bytes)"""
    r = requests.get(_url(f"/secrets/{secret_id}/payload"), headers=_headers(ctx.obj["profile"]), timeout=30)
    if not r.ok:
        click.echo(f"❌ HTTP {r.status_code}: {r.text}", err=True)
        sys.exit(1)
    if out:
        with open(out, "wb") as f:
            f.write(r.content)
        click.echo(f"✓ Payload of {secret_id} saved to {out}")
    else:
        sys.stdout.buffer.write(r.content)


@secret.command("delete")
@click.argument("secret_id")
@click.option("--force", is_flag=True, help="Delete it although something uses it (admin only)")
@click.pass_context
def secret_delete(ctx, secret_id, force):
    _api("delete", _url(f"/secrets/{secret_id}"), ctx.obj["profile"], params={"force": "true"} if force else None)
    click.echo(f"✓ Secret {secret_id} deleted")


@secret.group("metadata")
def secret_metadata():
    """Key-value metadata of a secret"""


@secret_metadata.command("list")
@click.argument("secret_id")
@click.pass_context
def metadata_list(ctx, secret_id):
    data = _api("get", _url(f"/secrets/{secret_id}/metadata"), ctx.obj["profile"])
    _output(data, ctx.obj["fmt"])


@secret_metadata.command("set")
@click.argument("secret_id")
@click.argument("key")
@click.argument("value")
@click.pass_context
def metadata_set(ctx, secret_id, key, value):
    data = _api("put", _url(f"/secrets/{secret_id}/metadata/{key}"), ctx.obj["profile"], json={"value": value})
    _output(data, ctx.obj["fmt"])


@secret_metadata.command("delete")
@click.argument("secret_id")
@click.argument("key")
@click.pass_context
def metadata_delete(ctx, secret_id, key):
    _api("delete", _url(f"/secrets/{secret_id}/metadata/{key}"), ctx.obj["profile"])
    click.echo(f"✓ Metadata {key} of {secret_id} deleted")


# ═══════════════════════════════════════════════════════════════════════════════
# ORDERS
# ═══════════════════════════════════════════════════════════════════════════════
@cli.group("order")
@click.pass_context
def order(ctx):
    """Have key-manager make a key or a key pair"""


@order.command("create-key")
@click.option("--name", default="order-key")
@click.option("--bit-length", type=click.Choice(["128", "192", "256"]), default="256")
@click.pass_context
def order_create_key(ctx, name, bit_length):
    """A random AES key, stored as a symmetric secret"""
    body = {"type": "key", "meta": {"name": name, "algorithm": "aes", "bit_length": int(bit_length)}}
    _output(_api("post", _url("/orders"), ctx.obj["profile"], json=body), ctx.obj["fmt"])


@order.command("create-asymmetric")
@click.option("--name", default="order-key")
@click.option("--bit-length", type=click.Choice(["2048", "3072", "4096"]), default="2048")
@click.option("--pass-phrase", help="encrypt the private key with it (it is kept as a secret too)")
@click.pass_context
def order_create_asymmetric(ctx, name, bit_length, pass_phrase):
    """An RSA key pair, stored as secrets in an rsa container"""
    meta = {"name": name, "algorithm": "rsa", "bit_length": int(bit_length)}
    if pass_phrase:
        meta["pass_phrase"] = pass_phrase
    _output(_api("post", _url("/orders"), ctx.obj["profile"], json={"type": "asymmetric", "meta": meta}), ctx.obj["fmt"])


@order.command("list")
@click.pass_context
def order_list(ctx):
    _output(_all_pages(_api, _url("/orders"), ctx.obj["profile"]), ctx.obj["fmt"], ["id", "type", "status", "secret_ref", "container_ref", "project_id"])


@order.command("show")
@click.argument("order_id")
@click.pass_context
def order_show(ctx, order_id):
    _output(_api("get", _url(f"/orders/{order_id}"), ctx.obj["profile"]), ctx.obj["fmt"])


@order.command("delete")
@click.argument("order_id")
@click.pass_context
def order_delete(ctx, order_id):
    """Delete the order record; the secrets it made stay"""
    _api("delete", _url(f"/orders/{order_id}"), ctx.obj["profile"])
    click.echo(f"✓ Order {order_id} deleted")


# ═══════════════════════════════════════════════════════════════════════════════
# CONTAINERS
# ═══════════════════════════════════════════════════════════════════════════════
@cli.group("secret-container")
@click.pass_context
def secret_container(ctx):
    """Manage secret containers (bundles of secrets)"""


@secret_container.command("list")
@click.option("--name")
@click.option("--type", "container_type")
@click.option("--limit", type=int)
@click.option("--offset", type=int)
@click.pass_context
def secret_container_list(ctx, name, container_type, limit, offset):
    params = {k: v for k, v in (("name", name), ("type", container_type), ("limit", limit), ("offset", offset)) if v is not None}
    paged = limit is not None or offset is not None
    data = _api("get", _url("/containers"), ctx.obj["profile"], params=params) if paged else _all_pages(_api, _url("/containers"), ctx.obj["profile"], params)
    _output(data, ctx.obj["fmt"], ["id", "name", "container_type", "secret_refs", "project_id"])


@secret_container.command("create")
@click.argument("name")
@click.option("--type", "container_type", default="generic", help="generic, rsa (public_key, private_key) or certificate (certificate, ...)")
@click.option("--secret", "secret_refs", multiple=True, help="NAME=SECRET_ID (rsa, certificate and generic) or a bare SECRET_ID (generic)")
@click.pass_context
def secret_container_create(ctx, name, container_type, secret_refs):
    refs = [{"name": n, "secret_id": sid} if "=" in ref and (n := ref.partition("=")[0]) and (sid := ref.partition("=")[2]) else ref
            for ref in secret_refs]
    body = {"name": name, "container_type": container_type, "secret_refs": refs}
    data = _api("post", _url("/containers"), ctx.obj["profile"], json=body)
    _output(data, ctx.obj["fmt"])


@secret_container.command("show")
@click.argument("container_id")
@click.pass_context
def secret_container_show(ctx, container_id):
    data = _api("get", _url(f"/containers/{container_id}"), ctx.obj["profile"])
    _output(data, ctx.obj["fmt"])


@secret_container.command("delete")
@click.argument("container_id")
@click.option("--force", is_flag=True, help="Delete it although something uses it (admin only)")
@click.pass_context
def secret_container_delete(ctx, container_id, force):
    _api("delete", _url(f"/containers/{container_id}"), ctx.obj["profile"], params={"force": "true"} if force else None)
    click.echo(f"✓ Secret container {container_id} deleted")


# ═══════════════════════════════════════════════════════════════════════════════
# ACL AND CONSUMERS (the same commands under `secret` and `secret-container`)
# ═══════════════════════════════════════════════════════════════════════════════
def _add_acl_and_consumers(group: click.Group, plural: str, noun: str) -> None:
    @group.group("acl", help=f"Who may read the {noun}: by default the whole project")
    def acl():
        pass

    @acl.command("show")
    @click.argument("entity_id")
    @click.pass_context
    def acl_show(ctx, entity_id):
        _output(_api("get", _url(f"/{plural}/{entity_id}/acl"), ctx.obj["profile"]), ctx.obj["fmt"])

    @acl.command("set")
    @click.argument("entity_id")
    @click.option("--user", "users", multiple=True, help="A user id that may read it, from any project; repeatable")
    @click.option("--project-access/--no-project-access", default=True, show_default=True,
                  help="Whether every member of the project reads it; off keeps it to the creator, admins and the listed users")
    @click.pass_context
    def acl_set(ctx, entity_id, users, project_access):
        """Replace the ACL: what you leave out goes back to the default"""
        body = {"read": {"users": list(users), "project-access": project_access}}
        _output(_api("put", _url(f"/{plural}/{entity_id}/acl"), ctx.obj["profile"], json=body), ctx.obj["fmt"])

    @acl.command("delete")
    @click.argument("entity_id")
    @click.pass_context
    def acl_delete(ctx, entity_id):
        _api("delete", _url(f"/{plural}/{entity_id}/acl"), ctx.obj["profile"])
        click.echo(f"✓ ACL of {entity_id} removed: the whole project reads it again")

    @group.group("consumer", help=f"Resources that use the {noun}; it cannot be deleted while there is one")
    def consumer():
        pass

    use_options = [
        click.argument("entity_id"),
        click.option("--service", required=True, help="for example block-store"),
        click.option("--resource-type", required=True, help="for example volume"),
        click.option("--resource-id", required=True),
    ]

    def with_use(func):
        for option in reversed(use_options):
            func = option(func)
        return func

    @consumer.command("list")
    @click.argument("entity_id")
    @click.pass_context
    def consumer_list(ctx, entity_id):
        data = _api("get", _url(f"/{plural}/{entity_id}/consumers"), ctx.obj["profile"])
        _output(data, ctx.obj["fmt"], ["id", "service", "resource_type", "resource_id", "resource_url"])

    @consumer.command("add")
    @with_use
    @click.option("--resource-url")
    @click.pass_context
    def consumer_add(ctx, entity_id, service, resource_type, resource_id, resource_url):
        body = {"service": service, "resource_type": resource_type, "resource_id": resource_id}
        if resource_url:
            body["resource_url"] = resource_url
        _output(_api("post", _url(f"/{plural}/{entity_id}/consumers"), ctx.obj["profile"], json=body), ctx.obj["fmt"])

    @consumer.command("remove")
    @with_use
    @click.pass_context
    def consumer_remove(ctx, entity_id, service, resource_type, resource_id):
        body = {"service": service, "resource_type": resource_type, "resource_id": resource_id}
        _api("delete", _url(f"/{plural}/{entity_id}/consumers"), ctx.obj["profile"], json=body)
        click.echo(f"✓ Consumer {service}/{resource_type}/{resource_id} removed from {entity_id}")


_add_acl_and_consumers(secret, "secrets", "secret")
_add_acl_and_consumers(secret_container, "containers", "container")
