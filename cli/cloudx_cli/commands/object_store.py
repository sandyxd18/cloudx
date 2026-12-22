import json
import mimetypes
import os
import re
import sys
import time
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
@click.option("--shared", is_flag=True, help="The buckets that other projects share with you or your project")
@click.pass_context
def bucket_list(ctx, shared):
    if shared:
        data = _api("get", f"{DEFAULT_URLS['object-store']}/buckets", ctx.obj["profile"], params={"shared": "true"})
        _output(data["buckets"], ctx.obj["fmt"], ["id", "name", "project_id", "access", "endpoint_url"])
        return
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


@object_store.command("set-versioning")
@click.argument("name")
@click.argument("versioning", type=click.Choice(["enabled", "suspended"]))
@click.pass_context
def bucket_set_versioning(ctx, name, versioning):
    """Keep what is replaced or deleted as old versions (suspended: keep those there are, add none)"""
    _output(_api("patch", f"{DEFAULT_URLS['object-store']}/buckets/{name}", ctx.obj["profile"], json={"versioning": versioning}), ctx.obj["fmt"])


def _bytes(ctx, param, value):
    """A number of bytes, with K, M, G or T for the powers of 1024; "none" is None."""
    if value is None or value.lower() == "none":
        return value and [None]
    m = re.fullmatch(r"(\d+)([kmgt]?)", value.lower())
    if not m:
        raise click.BadParameter("use a number, with K, M, G or T after it if you like, or none")
    return [int(m.group(1)) * 1024 ** " kmgt".index(m.group(2) or " ")]


@object_store.command("set-limits")
@click.argument("name")
@click.option("--max-bytes", callback=_bytes, help="Bytes in objects, old versions and unfinished uploads, such as 500M or 10G; none: no limit")
@click.option("--max-objects", callback=_bytes, help="Number of objects; none: no limit")
@click.pass_context
def bucket_set_limits(ctx, name, **limits):
    """How much the bucket may hold; what is there already stays"""
    body = {k: v[0] for k, v in limits.items() if v}
    if not body:
        raise click.UsageError("nothing to change: pass --max-bytes or --max-objects")
    _output(_api("patch", f"{DEFAULT_URLS['object-store']}/buckets/{quote(name, safe='')}", ctx.obj["profile"], json=body), ctx.obj["fmt"])


@object_store.command("usage")
@click.pass_context
def usage(ctx):
    """What the project uses in all its buckets, and may use"""
    _output(_api("get", f"{DEFAULT_URLS['object-store']}/usage", ctx.obj["profile"]), ctx.obj["fmt"])


# ── Sharing ──────────────────────────────────────────────────────────────────
@object_store.group("acl")
def acl_cmd():
    """Share a bucket with other projects and users (by id)"""


def _acl_url(bucket):
    return f"{DEFAULT_URLS['object-store']}/buckets/{quote(bucket, safe='')}/acl"


def _acl_out(ctx, acl):
    rows = [{"permission": p, "kind": kind, "id": i} for p in ("read", "write") for kind in ("project", "user") for i in acl.get(p, {}).get(f"{kind}s", [])]
    _output(rows, ctx.obj["fmt"], ["permission", "kind", "id"])


@acl_cmd.command("show")
@click.argument("bucket")
@click.pass_context
def acl_show(ctx, bucket):
    _acl_out(ctx, _api("get", _acl_url(bucket), ctx.obj["profile"]))


def _who(f):
    for option in (click.option("--user", "users", multiple=True, metavar="ID", help="Repeatable"),
                   click.option("--project", "projects", multiple=True, metavar="ID", help="Repeatable"),
                   click.option("--write", is_flag=True, help="Upload, replace and delete objects"),
                   click.option("--read", is_flag=True, help="List and download objects")):
        f = option(f)
    return f


def _acl_change(ctx, bucket, read, write, projects, users, change):
    if not (read or write) or not (projects or users):
        raise click.UsageError("say what with --read or --write, and for whom with --project or --user")
    acl = _api("get", _acl_url(bucket), ctx.obj["profile"])
    for permission, wanted in (("read", read), ("write", write)):
        if wanted:
            acl[permission] = {kind: sorted(change(set(acl[permission][kind]), set(ids))) for kind, ids in (("projects", projects), ("users", users))}
    _acl_out(ctx, _api("put", _acl_url(bucket), ctx.obj["profile"], json=acl))


@acl_cmd.command("allow")
@click.argument("bucket")
@_who
@click.pass_context
def acl_allow(ctx, bucket, **what):
    """Let projects or users read or write the objects; they use the id of the bucket"""
    _acl_change(ctx, bucket, change=set.union, **what)


@acl_cmd.command("deny")
@click.argument("bucket")
@_who
@click.pass_context
def acl_deny(ctx, bucket, **what):
    """Take back what was allowed"""
    _acl_change(ctx, bucket, change=set.difference, **what)


@acl_cmd.command("clear")
@click.argument("bucket")
@click.pass_context
def acl_clear(ctx, bucket):
    _api("delete", _acl_url(bucket), ctx.obj["profile"])
    click.echo(f"✓ Bucket {bucket} is not shared any more")


def _signed_url(bucket):
    return f"{DEFAULT_URLS['object-store']}/buckets/{quote(bucket, safe='')}/signed-urls"


@object_store.command("cancel-signed-urls")
@click.argument("bucket")
@click.pass_context
def cancel_signed_urls(ctx, bucket):
    """Cancel every signed URL of the bucket"""
    _api("delete", _signed_url(bucket), ctx.obj["profile"])
    click.echo(f"✓ All signed URLs of bucket {bucket} are cancelled")


@object_store.group("lifecycle")
def lifecycle_cmd():
    """Rules that delete objects, old versions and unfinished uploads after some days"""


def _lifecycle_url(bucket):
    return f"{DEFAULT_URLS['object-store']}/buckets/{quote(bucket, safe='')}/lifecycle"


RULE = ["prefix", "expire_days", "old_version_days", "abort_upload_days"]


@lifecycle_cmd.command("show")
@click.argument("bucket")
@click.pass_context
def lifecycle_show(ctx, bucket):
    _output(_api("get", _lifecycle_url(bucket), ctx.obj["profile"])["rules"], ctx.obj["fmt"], RULE)


@lifecycle_cmd.command("add")
@click.argument("bucket")
@click.option("--prefix", default="", help="Only keys that start with this (default: all)")
@click.option("--expire-days", type=click.IntRange(min=1), default=None, help="Delete objects this many days after they were stored")
@click.option("--old-version-days", type=click.IntRange(min=1), default=None, help="Delete old versions this many days after they were replaced")
@click.option("--abort-upload-days", type=click.IntRange(min=1), default=None, help="Drop unfinished uploads after this many days (always after 7)")
@click.pass_context
def lifecycle_add(ctx, bucket, **rule):
    if not any(v for k, v in rule.items() if k != "prefix"):
        raise click.UsageError("a rule needs --expire-days, --old-version-days or --abort-upload-days")
    url, profile = _lifecycle_url(bucket), ctx.obj["profile"]
    rules = [*_api("get", url, profile)["rules"], {k: v for k, v in rule.items() if v is not None}]
    _output(_api("put", url, profile, json={"rules": rules}).get("rules", rules), ctx.obj["fmt"], RULE)


@lifecycle_cmd.command("clear")
@click.argument("bucket")
@click.pass_context
def lifecycle_clear(ctx, bucket):
    _api("delete", _lifecycle_url(bucket), ctx.obj["profile"])
    click.echo(f"✓ Bucket {bucket} has no lifecycle rules")


@object_store.command("delete")
@click.argument("name")
@click.option("--force", is_flag=True, help="Delete the objects, old versions and unfinished uploads in it too")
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


def _all(url: str, what: str, profile: str, params: dict) -> list:
    """Every page of a listing."""
    rows, marker = [], None
    while True:
        data = _api("get", url, profile, params={**params, "limit": 1000, **({"marker": marker} if marker else {})})
        rows += data.get(what, [])
        marker = data.get("next_marker")
        if not marker:
            return rows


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


PART_SIZE = 64 * 1024 * 1024


def _part_size(size: int) -> int:
    return max(PART_SIZE, -(-size // 1000))   # an upload has at most 1000 parts


class _Piece:
    """`length` bytes of a file from `start`, as a request body."""

    def __init__(self, f, start: int, length: int):
        self._f, self._left, self._length = f, length, length
        f.seek(start)

    def __len__(self):
        return self._length

    def read(self, n: int = -1) -> bytes:
        out = self._f.read(self._left if n < 0 else min(n, self._left))
        self._left -= len(out)
        return out


def _uploads_url(bucket, upload=None):
    url = f"{DEFAULT_URLS['object-store']}/buckets/{quote(bucket, safe='')}/uploads"
    return f"{url}/{quote(upload, safe='')}" if upload else url


def _put_part(profile: str, url: str, f, start: int, length: int) -> dict:
    """Send one part, three times at most when the network or the server fails."""
    for wait in (2, 5, None):
        try:
            r = requests.put(url, headers={**_headers(profile), "Content-Type": "application/octet-stream"}, data=_Piece(f, start, length), timeout=LONG)
            if r.ok or r.status_code < 500 or wait is None:
                return _checked(r, "Upload").json()
        except requests.RequestException as exc:
            if wait is None:
                click.echo(f"❌ Upload failed: {exc}", err=True)
                sys.exit(1)
        time.sleep(wait)


def _put_in_parts(profile: str, bucket: str, path: str, start: dict, only_new: bool) -> dict:
    size = os.path.getsize(path)
    step = _part_size(size)
    url = _uploads_url(bucket, _api("post", _uploads_url(bucket), profile, json=start)["id"])
    try:
        parts = []
        with open(path, "rb") as f:
            for n, at in enumerate(range(0, size, step), 1):
                part = _put_part(profile, f"{url}/parts/{n}", f, at, min(step, size - at))
                parts.append({"number": n, "etag": part["etag"]})
        return _api("post", f"{url}/complete", profile, timeout=LONG, json={"parts": parts}, **({"headers": {"If-None-Match": "*"}} if only_new else {}))
    except BaseException:   # Ctrl-C too: nobody will finish it
        _api("delete", url, profile)
        raise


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
    """Upload a file; one over 64 MiB goes up in parts"""
    key = key or os.path.basename(local_file)
    content_type = content_type or mimetypes.guess_type(local_file)[0] or "application/octet-stream"
    if os.path.getsize(local_file) > PART_SIZE:
        expires_at = (datetime.now(timezone.utc) + timedelta(seconds=expires_after)).isoformat() if expires_after else None
        start = {"key": key, "content_type": content_type, "metadata": _pairs(meta), "expires_at": expires_at}
        _output(_put_in_parts(ctx.obj["profile"], bucket, local_file, start, no_overwrite), ctx.obj["fmt"])
        return
    headers = _headers(ctx.obj["profile"])
    headers["Content-Type"] = content_type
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
@click.option("--version-id", default=None, help="An old version (see: object versions)")
@click.pass_context
def object_get(ctx, bucket, key, out, version_id):
    r = _checked(requests.get(_objects_url(bucket, key), headers=_headers(ctx.obj["profile"]), timeout=LONG, stream=True,
                              params={"version_id": version_id} if version_id else None), "Download")
    with open(out, "wb") if out else nullcontext(click.get_binary_stream("stdout")) as f:
        for piece in r.iter_content(1024 * 1024):
            f.write(piece)
    if out:
        click.echo(f"✓ Object {key} saved to {out}")


@object_cmd.command("sign")
@click.argument("bucket")
@click.argument("key")
@click.option("--method", type=click.Choice(["GET", "PUT"], case_sensitive=False), default="GET", help="GET to download, PUT to upload")
@click.option("--expires-in", type=click.IntRange(min=1, max=604800), default=3600, show_default=True, metavar="SECONDS", help="At most 7 days")
@click.pass_context
def object_sign(ctx, bucket, key, method, expires_in):
    """A URL for one object that works without a login"""
    data = _api("post", _signed_url(bucket), ctx.obj["profile"], json={"key": key, "method": method.upper(), "expires_in": expires_in})
    if ctx.obj["fmt"] == "table":   # a table would cut it
        click.echo(data["url"])
    else:
        _output(data, ctx.obj["fmt"])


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
@click.option("--version-id", default=None, help="Delete this version for good; without it a bucket with versioning keeps the content")
@click.pass_context
def object_delete(ctx, bucket, key, version_id):
    _api("delete", _objects_url(bucket, key), ctx.obj["profile"], **({"params": {"version_id": version_id}} if version_id else {}))
    click.echo(f"✓ {'Version ' + version_id + ' of object' if version_id else 'Object'} {key} deleted from bucket {bucket}")


@object_cmd.command("versions")
@click.argument("bucket")
@click.option("--key", default=None, help="Only this object")
@click.option("--prefix", default=None, help="Only keys that start with this")
@click.pass_context
def object_versions(ctx, bucket, key, prefix):
    """The objects and their old versions, the newest first"""
    params = {k: v for k, v in (("key", key), ("prefix", prefix)) if v}
    rows = _all(f"{DEFAULT_URLS['object-store']}/buckets/{quote(bucket, safe='')}/versions", "versions", ctx.obj["profile"], params)
    _output(rows, ctx.obj["fmt"], ["key", "version_id", "is_latest", "is_delete_marker", "size", "last_modified"])


@object_cmd.command("restore")
@click.argument("bucket")
@click.argument("version_id")
@click.pass_context
def object_restore(ctx, bucket, version_id):
    """Make an old version the object again"""
    url = f"{DEFAULT_URLS['object-store']}/buckets/{quote(bucket, safe='')}/versions/{quote(version_id, safe='')}/restore"
    _output(_api("post", url, ctx.obj["profile"]), ctx.obj["fmt"])


# ── Uploads in parts ─────────────────────────────────────────────────────────
@object_store.group("upload")
def upload_cmd():
    """Uploads in parts that are not finished"""


@upload_cmd.command("list")
@click.argument("bucket")
@click.pass_context
def upload_list(ctx, bucket):
    _output(_all(_uploads_url(bucket), "uploads", ctx.obj["profile"], {}), ctx.obj["fmt"], ["id", "key", "part_count", "size", "created_at"])


@upload_cmd.command("abort")
@click.argument("bucket")
@click.argument("upload_id")
@click.pass_context
def upload_abort(ctx, bucket, upload_id):
    _api("delete", _uploads_url(bucket, upload_id), ctx.obj["profile"])
    click.echo(f"✓ Upload {upload_id} aborted")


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
