import json
import sys
from urllib.parse import quote

import click
import requests

from cloudx_cli.app import cli
from cloudx_cli.common import DEFAULT_URLS, _api, _get_token, _output


# ═══════════════════════════════════════════════════════════════════════════════
# IMAGE
# ═══════════════════════════════════════════════════════════════════════════════
FORMATS = ["qcow2", "raw", "vmdk", "vdi", "vhd"]   # the disk formats image-api stores and converts between


def _properties(pairs) -> dict:
    found = {}
    for pair in pairs:
        key, sep, value = pair.partition("=")
        if not sep or not key:
            raise click.BadParameter(f"'{pair}' is not KEY=VALUE", param_hint="--property")
        found[key] = value
    return found

@cli.group()
@click.pass_context
def image(ctx):
    """Manage images"""


@image.command("list")
@click.option("--visibility", type=click.Choice(["public", "private", "shared", "community"]))
@click.option("--status")
@click.option("--limit", type=int, default=50)
@click.option("--marker", help="Id of the last image of the previous page; lists the page after it")
@click.pass_context
def image_list(ctx, visibility, status, limit, marker):
    params = f"?limit={limit}"
    if visibility: params += f"&visibility={visibility}"
    if status:     params += f"&status={status}"
    if marker:     params += f"&marker={quote(marker)}"
    data = _api("get", f"{DEFAULT_URLS['image']}/images{params}", ctx.obj["profile"])
    _output(data.get("items", data), ctx.obj["fmt"],
            ["id", "name", "status", "visibility", "disk_format", "size"])
    if isinstance(data, dict) and data.get("next_marker"):
        again = ["cloudx image list", f"--limit {limit}", f"--marker {data['next_marker']}"]
        if visibility: again.insert(1, f"--visibility {visibility}")
        if status:     again.insert(1, f"--status {status}")
        click.echo("More images: " + " ".join(again), err=True)


@image.command("show")
@click.argument("ref")
@click.pass_context
def image_show(ctx, ref):
    data = _api("get", f"{DEFAULT_URLS['image']}/images/{ref}", ctx.obj["profile"])
    _output(data, ctx.obj["fmt"])


@image.command("upload")
@click.argument("name")
@click.option("--file", "filepath", type=click.Path(exists=True), required=True)
@click.option("--disk-format", default="qcow2", type=click.Choice(FORMATS))
@click.option("--visibility", default="public", type=click.Choice(["public", "private", "shared"]))
@click.option("--convert-to", type=click.Choice(FORMATS), help="Convert the image after the upload, in the background (status 'converting' until it ends); raw spares a boot from Ceph or LVM the conversion")
@click.option("--property", "properties", multiple=True, metavar="KEY=VALUE",
              help="An image property, repeatable; the four img_signature* properties sign the image (checked at upload)")
@click.pass_context
def image_upload(ctx, name, filepath, disk_format, visibility, convert_to, properties):
    props = _properties(properties)
    token = _get_token(ctx.obj["profile"])
    if not token:
        click.echo("❌ Not authenticated", err=True); sys.exit(1)
    with open(filepath, "rb") as f:
        r = requests.post(
            f"{DEFAULT_URLS['image']}/images",
            headers={"X-Auth-Token": token},
            data={"name": name, "disk_format": disk_format, "visibility": visibility,
                  **({"convert_to": convert_to} if convert_to else {}), **({"properties": json.dumps(props)} if props else {})},
            files={"file": f},
            timeout=300,
        )
    if not r.ok:
        click.echo(f"❌ Upload failed: {r.text}", err=True); sys.exit(1)
    _output(r.json(), ctx.obj["fmt"])


@image.command("convert")
@click.argument("ref")
@click.option("--disk-format", required=True, type=click.Choice(FORMATS), help="The format to convert the image to")
@click.pass_context
def image_convert(ctx, ref, disk_format):
    """Convert a stored image to another disk format. It runs in the background: `image show` gives the status
    ('converting', then active) and `conversion_error` in the properties when it failed."""
    data = _api("post", f"{DEFAULT_URLS['image']}/images/{quote(ref, safe='')}/convert", ctx.obj["profile"],
                json={"disk_format": disk_format})
    click.echo(f"✓ Image {data.get('name', ref)} is {data.get('status', 'converting')} from {data.get('disk_format')} to {disk_format}")


@image.command("set")
@click.argument("ref")
@click.option("--property", "properties", multiple=True, metavar="KEY=VALUE", help="Set a property, repeatable")
@click.option("--unset", multiple=True, metavar="KEY", help="Remove a property, repeatable")
@click.pass_context
def image_set(ctx, ref, properties, unset):
    """Set or remove image properties. Changing any img_signature* property checks the whole signature again."""
    changes = {**_properties(properties), **{key: None for key in unset}}
    if not changes:
        raise click.UsageError("give --property KEY=VALUE or --unset KEY")
    _api("patch", f"{DEFAULT_URLS['image']}/images/{quote(ref, safe='')}", ctx.obj["profile"], json={"properties": changes})
    click.echo(f"✓ Image {ref} updated")


@image.command("delete")
@click.argument("ref")
@click.pass_context
def image_delete(ctx, ref):
    _api("delete", f"{DEFAULT_URLS['image']}/images/{ref}", ctx.obj["profile"])
    click.echo(f"✓ Image {ref} deleted")


@image.command("deactivate")
@click.argument("ref")
@click.pass_context
def image_deactivate(ctx, ref):
    _api("post", f"{DEFAULT_URLS['image']}/images/{ref}/deactivate", ctx.obj["profile"])
    click.echo(f"✓ Image {ref} deactivated")


@image.command("reactivate")
@click.argument("ref")
@click.pass_context
def image_reactivate(ctx, ref):
    _api("post", f"{DEFAULT_URLS['image']}/images/{ref}/reactivate", ctx.obj["profile"])
    click.echo(f"✓ Image {ref} reactivated")


@image.command("set-visibility")
@click.argument("ref")
@click.argument("visibility", type=click.Choice(["public", "private", "shared", "community"]))
@click.pass_context
def image_set_visibility(ctx, ref, visibility):
    _api("patch", f"{DEFAULT_URLS['image']}/images/{ref}",
         ctx.obj["profile"], json={"visibility": visibility})
    click.echo(f"✓ Image {ref} visibility set to {visibility}")


@image.group("member")
def image_member():
    """Manage image sharing"""


@image_member.command("add")
@click.argument("image_ref")
@click.argument("project_id")
@click.pass_context
def image_member_add(ctx, image_ref, project_id):
    _api("post", f"{DEFAULT_URLS['image']}/images/{image_ref}/members",
         ctx.obj["profile"], json={"project_id": project_id})
    click.echo(f"✓ Image shared with project {project_id}")


@image_member.command("list")
@click.argument("image_ref")
@click.pass_context
def image_member_list(ctx, image_ref):
    data = _api("get", f"{DEFAULT_URLS['image']}/images/{image_ref}/members", ctx.obj["profile"])
    _output(data.get("items", []), ctx.obj["fmt"], ["project_id", "status"])


@image_member.command("remove")
@click.argument("image_ref")
@click.argument("project_id")
@click.pass_context
def image_member_remove(ctx, image_ref, project_id):
    _api("delete", f"{DEFAULT_URLS['image']}/images/{image_ref}/members/{project_id}",
         ctx.obj["profile"])
    click.echo(f"✓ Sharing removed for project {project_id}")
