import json
import mimetypes
import os
import sys
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import click
import requests

from cloudx_cli.app import cli
from cloudx_cli.common import DEFAULT_URLS, _api, _headers, _output


# ═══════════════════════════════════════════════════════════════════════════════
# OBJECT STORE
# ═══════════════════════════════════════════════════════════════════════════════
@cli.group("object-store")
@click.pass_context
def object_store(ctx):
    """Manage object storage buckets and objects"""


@object_store.command("list")
@click.pass_context
def bucket_list(ctx):
    data = _api("get", f"{DEFAULT_URLS['object-store']}/buckets", ctx.obj["profile"])
    _output(data.get("buckets", data), ctx.obj["fmt"],
            ["id", "name", "visibility", "endpoint_url", "object_count", "size_bytes", "created_at"])


@object_store.command("show")
@click.argument("name")
@click.pass_context
def bucket_show(ctx, name):
    data = _api("get", f"{DEFAULT_URLS['object-store']}/buckets/{name}", ctx.obj["profile"])
    _output(data, ctx.obj["fmt"])


@object_store.command("create")
@click.argument("name")
@click.option("--visibility", type=click.Choice(["private", "public-read"]), default="private", help="Bucket visibility")
@click.option("--type-id", help="Bucket type, by id or name (default: the default type)")
@click.pass_context
def bucket_create(ctx, name, visibility, type_id):
    payload = {"name": name, "visibility": visibility}
    if type_id: payload["bucket_type_id"] = type_id
    data = _api("post", f"{DEFAULT_URLS['object-store']}/buckets", ctx.obj["profile"], json=payload)
    _output(data, ctx.obj["fmt"])


@object_store.command("set-visibility")
@click.argument("name")
@click.argument("visibility", type=click.Choice(["private", "public-read"]))
@click.pass_context
def bucket_set_visibility(ctx, name, visibility):
    data = _api("patch", f"{DEFAULT_URLS['object-store']}/buckets/{name}", ctx.obj["profile"], json={"visibility": visibility})
    _output(data, ctx.obj["fmt"])


@object_store.command("delete")
@click.argument("name")
@click.option("--force", is_flag=True, help="Delete the objects in it too")
@click.pass_context
def bucket_delete(ctx, name, force):
    _api("delete", f"{DEFAULT_URLS['object-store']}/buckets/{name}", ctx.obj["profile"], **({"params": {"force": "true"}} if force else {}))
    click.echo(f"✓ Bucket {name} deleted")


# ── Object Store Objects ────────────────═══════════════════════════════════════
def _objects_url(bucket, key=None):
    """Objects URL of a bucket: the bucket is one path segment, the key keeps its `/` and has its other URL characters
    (`#`, `?`, `%`, a space) quoted, so object-store receives the key as it was typed."""
    url = f"{DEFAULT_URLS['object-store']}/buckets/{quote(bucket, safe='')}/objects"
    return url if key is None else f"{url}/{quote(key, safe='/')}"


@object_store.group("object")
@click.pass_context
def object_cmd(ctx):
    """Manage objects inside buckets"""


LONG = (10, 3600)   # to connect, and to wait for the next bytes: a large upload is answered when it is stored


def _pairs(values) -> dict:
    out = {}
    for v in values:
        k, eq, value = v.partition("=")
        if not eq or not k:
            raise click.BadParameter(f"{v!r} is not key=value", param_hint="--meta")
        out[k] = value
    return out


def _checked(r, what: str):
    if not r.ok:
        try:
            detail = r.json().get("detail")
        except ValueError:
            detail = r.text
        click.echo(f"❌ {what} failed (HTTP {r.status_code}): {detail}", err=True)
        sys.exit(1)
    return r


@object_cmd.command("list")
@click.argument("bucket")
@click.option("--prefix", default="", help="Only keys that start with this")
@click.option("--delimiter", default="", help="Show keys with this text after the prefix as one folder, usually /")
@click.option("--limit", type=click.IntRange(min=1), default=None, help="Stop after this many entries (default: all)")
@click.pass_context
def object_list(ctx, bucket, prefix, delimiter, limit):
    rows, marker = [], None
    while limit is None or len(rows) < limit:
        params = {"prefix": prefix, "delimiter": delimiter, "marker": marker, "limit": min(1000, limit - len(rows)) if limit else 1000}
        data = _api("get", _objects_url(bucket), ctx.obj["profile"], params={k: v for k, v in params.items() if v})
        rows += sorted([*data.get("objects", []), *({"key": p} for p in data.get("prefixes", []))], key=lambda o: o["key"])
        marker = data.get("next_marker")
        if not marker:
            break
    _output(rows, ctx.obj["fmt"], ["key", "size", "content_type", "last_modified", "expires_at"])


@object_cmd.command("show")
@click.argument("bucket")
@click.argument("key")
@click.pass_context
def object_show(ctx, bucket, key):
    """What is known of an object, without its content"""
    r = requests.head(_objects_url(bucket, key), headers=_headers(ctx.obj["profile"]), timeout=60)
    if not r.ok:
        click.echo(f"❌ HTTP {r.status_code}: cannot show {key}", err=True)
        sys.exit(1)
    h = {k.lower(): v for k, v in r.headers.items()}
    at = h.get("x-delete-at")
    _output({"key": key, "size": int(h["content-length"]), "content_type": h.get("content-type"), "etag": h.get("etag", "").strip('"') or None,
             "last_modified": h.get("last-modified"), "expires_at": datetime.fromtimestamp(int(at), timezone.utc).isoformat() if at else None,
             "metadata": {k.removeprefix("x-object-meta-"): v for k, v in h.items() if k.startswith("x-object-meta-")}}, ctx.obj["fmt"])


@object_cmd.command("put")
@click.argument("bucket")
@click.argument("local_file", type=click.Path(exists=True, dir_okay=False))
@click.option("--key", default=None, help="Object key in bucket (defaults to local file name)")
@click.option("--content-type", default=None, help="Default: guessed from the file name")
@click.option("--meta", multiple=True, metavar="KEY=VALUE", help="Metadata kept with the object (repeatable)")
@click.option("--expires-after", type=click.IntRange(min=1), default=None, metavar="SECONDS", help="Delete the object after this time")
@click.option("--no-overwrite", is_flag=True, help="Fail when the key is already there")
@click.pass_context
def object_put(ctx, bucket, local_file, key, content_type, meta, expires_after, no_overwrite):
    key = key or os.path.basename(local_file)
    headers = _headers(ctx.obj["profile"])
    headers["Content-Type"] = content_type or mimetypes.guess_type(local_file)[0] or "application/octet-stream"
    headers |= {f"X-Object-Meta-{k}": v for k, v in _pairs(meta).items()}
    if expires_after:
        headers["X-Delete-After"] = str(expires_after)
    if no_overwrite:
        headers["If-None-Match"] = "*"
    with open(local_file, "rb") as f:
        r = _checked(requests.put(_objects_url(bucket, key), headers=headers, data=f, timeout=LONG), "Upload")
    _output(r.json(), ctx.obj["fmt"])


@object_cmd.command("get")
@click.argument("bucket")
@click.argument("key")
@click.option("--out", default=None, help="Output file path (default: stdout)")
@click.pass_context
def object_get(ctx, bucket, key, out):
    r = _checked(requests.get(_objects_url(bucket, key), headers=_headers(ctx.obj["profile"]), timeout=LONG, stream=True), "Download")
    with open(out, "wb") if out else nullcontext(click.get_binary_stream("stdout")) as f:
        for piece in r.iter_content(1024 * 1024):
            f.write(piece)
    if out:
        click.echo(f"✓ Object {key} saved to {out}")


@object_cmd.command("copy")
@click.argument("bucket")
@click.argument("key")
@click.argument("to_bucket")
@click.argument("to_key", required=False)
@click.pass_context
def object_copy(ctx, bucket, key, to_bucket, to_key):
    """Copy an object inside the cloud, also to another bucket"""
    data = _api("put", _objects_url(to_bucket, to_key or key), ctx.obj["profile"], timeout=LONG,
                headers={"X-Copy-From": f"{quote(bucket, safe='')}/{quote(key, safe='/')}", "Content-Type": None})   # that of the source
    _output(data, ctx.obj["fmt"])


@object_cmd.command("set")
@click.argument("bucket")
@click.argument("key")
@click.option("--content-type", default=None)
@click.option("--meta", multiple=True, metavar="KEY=VALUE", help="Replaces all metadata of the object (repeatable)")
@click.option("--clear-meta", is_flag=True, help="Remove all metadata")
@click.option("--expires-after", type=click.IntRange(min=1), default=None, metavar="SECONDS", help="Delete the object after this time")
@click.option("--no-expiry", is_flag=True, help="Keep the object until it is deleted")
@click.pass_context
def object_set(ctx, bucket, key, content_type, meta, clear_meta, expires_after, no_expiry):
    """Change the metadata, the content type or the expiry of an object"""
    body = {}
    if content_type:
        body["content_type"] = content_type
    if meta or clear_meta:
        body["metadata"] = _pairs(meta)
    if expires_after or no_expiry:
        body["expires_at"] = (datetime.now(timezone.utc) + timedelta(seconds=expires_after)).isoformat() if expires_after else None
    if not body:
        raise click.UsageError("nothing to change")
    _output(_api("patch", _objects_url(bucket, key), ctx.obj["profile"], json=body), ctx.obj["fmt"])


@object_cmd.command("delete")
@click.argument("bucket")
@click.argument("key")
@click.pass_context
def object_delete(ctx, bucket, key):
    _api("delete", _objects_url(bucket, key), ctx.obj["profile"])
    click.echo(f"✓ Object {key} deleted from bucket {bucket}")


# ── Object Store Bucket Types (Admin) ═════════════════════════════════════════
@object_store.group("type")
@click.pass_context
def bucket_type_cmd(ctx):
    """Manage bucket types (admin)"""


def _config(text: str) -> dict:
    try:
        return json.loads(text)
    except ValueError as exc:
        click.echo(f"❌ Invalid JSON config: {exc}", err=True)
        sys.exit(1)


@bucket_type_cmd.command("list")
@click.pass_context
def type_list(ctx):
    data = _api("get", f"{DEFAULT_URLS['object-store']}/admin/bucket-types", ctx.obj["profile"])
    _output(data.get("bucket_types", data), ctx.obj["fmt"], ["id", "name", "driver", "is_default", "description"])


@bucket_type_cmd.command("show")
@click.argument("ref")
@click.pass_context
def type_show(ctx, ref):
    _output(_api("get", f"{DEFAULT_URLS['object-store']}/admin/bucket-types/{ref}", ctx.obj["profile"]), ctx.obj["fmt"])


@bucket_type_cmd.command("create")
@click.argument("name")
@click.option("--driver", type=click.Choice(["filesystem", "s3"]), default="filesystem", help="Storage driver")
@click.option("--config", default="{}", help="Config JSON string")
@click.option("--description", default=None, help="Description")
@click.option("--default", "is_default", is_flag=True, help="Use this type for buckets that name none")
@click.pass_context
def type_create(ctx, name, driver, config, description, is_default):
    payload = {"name": name, "driver": driver, "config": _config(config), "description": description, "is_default": is_default}
    data = _api("post", f"{DEFAULT_URLS['object-store']}/admin/bucket-types", ctx.obj["profile"], json=payload)
    _output(data, ctx.obj["fmt"])


@bucket_type_cmd.command("set")
@click.argument("ref")
@click.option("--config", default=None, help="JSON with the settings to change; null removes one")
@click.option("--description", default=None)
@click.option("--default", "is_default", is_flag=True, help="Use this type for buckets that name none")
@click.pass_context
def type_set(ctx, ref, config, description, is_default):
    """Change a bucket type, for example its S3 keys"""
    body = {}
    if config is not None:
        body["config"] = _config(config)
    if description is not None:
        body["description"] = description
    if is_default:
        body["is_default"] = True
    if not body:
        raise click.UsageError("nothing to change")
    _output(_api("patch", f"{DEFAULT_URLS['object-store']}/admin/bucket-types/{ref}", ctx.obj["profile"], json=body), ctx.obj["fmt"])


@bucket_type_cmd.command("delete")
@click.argument("ref")
@click.option("--force", is_flag=True, help="Also when its backend does not delete what deleted buckets left there")
@click.pass_context
def type_delete(ctx, ref, force):
    _api("delete", f"{DEFAULT_URLS['object-store']}/admin/bucket-types/{ref}", ctx.obj["profile"], **({"params": {"force": "true"}} if force else {}))
    click.echo(f"✓ Bucket type {ref} deleted")
