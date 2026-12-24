from urllib.parse import quote, urlencode

import click

from cloudx_cli.app import cli
from cloudx_cli.common import DEFAULT_URLS, _api, _output


TYPES = ("A", "AAAA", "CNAME", "MX", "TXT", "SRV", "NS", "PTR", "CAA", "SSHFP", "NAPTR", "TLSA", "SVCB", "HTTPS", "DS")


def _named(name: str, rtype: str) -> str:
    return f"{quote(name, safe='')}/{rtype.upper()}"


def _given(**options) -> dict:
    """The options that were given; an empty text takes a value away."""
    return {k: v if v != "" else None for k, v in options.items() if v is not None}


def _u(path: str) -> str:
    return f"{DEFAULT_URLS['dns']}{path}"


def _show(ctx, z: dict) -> None:
    """A zone, and how to prove whose it is while nobody knows."""
    _output({k: v for k, v in z.items() if k != "error" or v}, ctx.obj["fmt"])
    v = z.get("verification")
    if v:
        served = "is from before there was a check" if z.get("proof") else "is not served to VMs by the platform's resolver yet"
        ways = [f"point the domain to {v['name_server']}"] if v.get("name_server") else []
        ways += [f"add this record to the domain: {v['txt_name']} TXT \"{v['txt_value']}\"", "ask an admin to trust it"]
        click.echo(f"This zone {served}. To prove that the name is yours, {', or '.join(ways)}.", err=True)


@cli.group("dns")
def dns():
    """Manage DNS zones, records and secondary servers"""


@dns.group("zone")
def zone():
    """DNS zones"""


@zone.command("list")
@click.option("--proof", type=click.Choice(["delegated", "txt", "admin", "parent", "private", "legacy", "none"]), default=None,
              help="Only zones whose name is proven like this; legacy: from before there was a check, none: not proven")
@click.option("--name", default=None, help="Only names with this text")
@click.pass_context
def zone_list(ctx, proof, name):
    q = urlencode(_given(proof=proof, name=name))
    _output(_api("get", _u("/zones" + (f"?{q}" if q else "")), ctx.obj["profile"])["zones"], ctx.obj["fmt"],
            ["id", "name", "project_id", "scope", "kind", "status", "error", "proof", "serial", "description"])


@zone.command("create")
@click.argument("name")
@click.option("--email", default=None)
@click.option("--ttl", type=int, default=300)
@click.option("--internal", is_flag=True, help="Private zone: served to tenant VMs only, never to the internet")
@click.option("--description", default=None)
@click.pass_context
def zone_create(ctx, name, email, ttl, internal, description):
    body = {"name": name, "ttl": ttl, "scope": "internal" if internal else "public", **({"email": email} if email else {}), **_given(description=description)}
    _show(ctx, _api("post", _u("/zones"), ctx.obj["profile"], json=body))


@zone.command("show")
@click.argument("ref")
@click.pass_context
def zone_show(ctx, ref):
    """Show a zone and the name servers to enter at your registrar"""
    data = _api("get", _u(f"/zones/{ref}"), ctx.obj["profile"])
    base = _api("get", _u("/zones"), ctx.obj["profile"])["zones"]
    root = min((z["name"] for z in base if z["kind"] == "platform"), key=len, default=None)
    _show(ctx, data)
    if data["kind"] == "user" and data["scope"] == "public" and root:
        click.echo(f"NS: ns1.{root}")


@zone.command("update")
@click.argument("ref")
@click.option("--email", default=None)
@click.option("--ttl", type=int, default=None)
@click.option("--description", default=None, help='"" takes it away')
@click.pass_context
def zone_update(ctx, ref, email, ttl, description):
    body = _given(email=email, ttl=ttl, description=description)
    _output(_api("patch", _u(f"/zones/{ref}"), ctx.obj["profile"], json=body), ctx.obj["fmt"])


@zone.command("verify")
@click.argument("ref")
@click.pass_context
def zone_verify(ctx, ref):
    """Look for the proof that the name is yours now, instead of at the next check"""
    _show(ctx, _api("post", _u(f"/zones/{ref}/verify"), ctx.obj["profile"]))


@zone.command("trust")
@click.argument("ref")
@click.option("--off", is_flag=True, help="Trust it no longer; it then needs a proof")
@click.pass_context
def zone_trust(ctx, ref, off):
    """Say that a zone's name is its project's (admin)"""
    _show(ctx, _api("patch", _u(f"/zones/{ref}"), ctx.obj["profile"], json={"trusted": not off}))


@zone.command("delete")
@click.argument("ref")
@click.pass_context
def zone_delete(ctx, ref):
    _api("delete", _u(f"/zones/{ref}"), ctx.obj["profile"])


@zone.command("export")
@click.argument("ref")
@click.pass_context
def zone_export(ctx, ref):
    """Print the zone as a zone file, which BIND and other name servers read"""
    click.echo(_api("get", _u(f"/zones/{ref}/export"), ctx.obj["profile"], text=True), nl=False)


@zone.command("import")
@click.argument("ref")
@click.argument("file", type=click.File("r"))
@click.option("--replace", is_flag=True, help="Also delete the records that are not in the file")
@click.option("--create", is_flag=True, help="Make the zone first; REF is its name")
@click.pass_context
def zone_import(ctx, ref, file, replace, create):
    """Read the records of a zone file (- is the standard input). When one line is wrong, nothing changes."""
    text = file.read()
    if create:
        _show(ctx, _api("post", _u("/zones"), ctx.obj["profile"], json={"name": ref}))
    r = _api("post", _u(f"/zones/{ref}/import"), ctx.obj["profile"], timeout=120, json={"zone_file": text, "replace": replace})
    for i in r.pop("ignored", []):
        click.echo(f"line {i['line']} left out: {i['reason']}", err=True)
    for n in r.pop("notes", []):
        click.echo(n, err=True)
    _output(r, ctx.obj["fmt"])


@dns.group("record")
def record():
    """Recordsets"""


@record.command("list")
@click.argument("zone_ref")
@click.pass_context
def record_list(ctx, zone_ref):
    rows = [{**r, "records": ", ".join(r["records"])} for r in _api("get", _u(f"/zones/{zone_ref}/recordsets"), ctx.obj["profile"])["recordsets"]]
    _output(rows, ctx.obj["fmt"], ["id", "name", "type", "ttl", "records", "description", "managed_by"])


@record.command("search")
@click.argument("text")
@click.option("--type", "rtype", default=None)
@click.pass_context
def record_search(ctx, text, rtype):
    """Find records by name, value or description, in all zones that you can see"""
    r = _api("get", _u("/recordsets?" + urlencode(_given(q=text, type=rtype))), ctx.obj["profile"])
    _output([{**x, "records": ", ".join(x["records"])} for x in r["recordsets"]], ctx.obj["fmt"], ["zone_name", "name", "type", "ttl", "records", "description", "managed_by"])
    if r.get("truncated"):
        click.echo("There are more: search for a longer text.", err=True)


@record.command("create")
@click.argument("zone_ref")
@click.argument("name")
@click.argument("rtype")
@click.argument("records", nargs=-1, required=True)
@click.option("--ttl", type=int, default=None)
@click.option("--description", default=None)
@click.pass_context
def record_create(ctx, zone_ref, name, rtype, records, ttl, description):
    body = {"name": name, "type": rtype, "records": list(records), **({"ttl": ttl} if ttl else {}), **_given(description=description)}
    _output(_api("post", _u(f"/zones/{zone_ref}/recordsets"), ctx.obj["profile"], json=body), ctx.obj["fmt"])


@record.command("set")
@click.argument("zone_ref")
@click.argument("name")
@click.argument("type_and_records", nargs=-1, required=True)
@click.option("--ttl", type=int, default=None, help="0: that of the zone")
@click.option("--description", default=None, help='"" takes it away')
@click.pass_context
def record_set(ctx, zone_ref, name, type_and_records, ttl, description):
    """Make a record or give it other values: ZONE NAME TYPE VALUE... (or, for one that is there, ZONE ID VALUE...)

    What is not named stays as it is.
    """
    first, *rest = type_and_records
    where, values = (_named(name, first), rest) if first.upper() in TYPES and rest else (name, [first, *rest])
    body = {"records": values, **({"ttl": ttl or None} if ttl is not None else {}), **_given(description=description)}
    _output(_api("put", _u(f"/zones/{zone_ref}/recordsets/{where}"), ctx.obj["profile"], json=body), ctx.obj["fmt"])


@record.command("delete")
@click.argument("zone_ref")
@click.argument("name")
@click.argument("rtype", required=False)
@click.pass_context
def record_delete(ctx, zone_ref, name, rtype):
    """ZONE NAME TYPE, or ZONE ID"""
    _api("delete", _u(f"/zones/{zone_ref}/recordsets/{_named(name, rtype) if rtype else name}"), ctx.obj["profile"])


@dns.group("secondary")
def secondary():
    """Secondary name servers allowed to AXFR a public zone"""


@secondary.command("add")
@click.argument("zone_ref")
@click.argument("address")
@click.pass_context
def secondary_add(ctx, zone_ref, address):
    _output(_api("post", _u(f"/zones/{zone_ref}/secondaries"), ctx.obj["profile"], json={"address": address}), ctx.obj["fmt"])


@secondary.command("list")
@click.argument("zone_ref")
@click.pass_context
def secondary_list(ctx, zone_ref):
    _output(_api("get", _u(f"/zones/{zone_ref}/secondaries"), ctx.obj["profile"])["secondaries"], ctx.obj["fmt"], ["id", "address"])


@secondary.command("remove")
@click.argument("zone_ref")
@click.argument("secondary_id")
@click.pass_context
def secondary_remove(ctx, zone_ref, secondary_id):
    _api("delete", _u(f"/zones/{zone_ref}/secondaries/{secondary_id}"), ctx.obj["profile"])


@dns.group("transfer")
def transfer():
    """Hand a zone to another project"""


@transfer.command("create")
@click.argument("zone_ref")
@click.option("--to", default=None, help="Id of the only project that can take it")
@click.pass_context
def transfer_create(ctx, zone_ref, to):
    """Offer a zone. Give the id and the key to somebody of the other project; they work once, for 7 days."""
    t = _api("post", _u(f"/zones/{zone_ref}/transfers"), ctx.obj["profile"], json=_given(project_id=to))
    _output(t, ctx.obj["fmt"])
    click.echo(f"In the other project: cloudx dns transfer accept {t['id']} {t['key']}\nThe key is not shown again.", err=True)


@transfer.command("list")
@click.pass_context
def transfer_list(ctx):
    _output(_api("get", _u("/transfers"), ctx.obj["profile"])["transfers"], ctx.obj["fmt"], ["id", "zone_name", "project_id", "target_project_id", "expires_at"])


@transfer.command("accept")
@click.argument("transfer_id")
@click.argument("key")
@click.pass_context
def transfer_accept(ctx, transfer_id, key):
    """Take a zone over into your project"""
    _show(ctx, _api("post", _u(f"/transfers/{transfer_id}/accept"), ctx.obj["profile"], json={"key": key}))


@transfer.command("delete")
@click.argument("transfer_id")
@click.pass_context
def transfer_delete(ctx, transfer_id):
    """Take an offer back"""
    _api("delete", _u(f"/transfers/{transfer_id}"), ctx.obj["profile"])


@dns.group("blacklist")
def blacklist():
    """Zone names that only an admin can create (admin)"""


@blacklist.command("list")
@click.pass_context
def blacklist_list(ctx):
    _output(_api("get", _u("/blacklists"), ctx.obj["profile"])["blacklists"], ctx.obj["fmt"], ["id", "pattern", "description"])


@blacklist.command("add")
@click.argument("pattern")
@click.option("--description", default=None)
@click.pass_context
def blacklist_add(ctx, pattern, description):
    """* stands for any text: co.id is that name only, *.co.id everything below it"""
    _output(_api("post", _u("/blacklists"), ctx.obj["profile"], json={"pattern": pattern, **_given(description=description)}), ctx.obj["fmt"])


@blacklist.command("remove")
@click.argument("pattern_or_id")
@click.pass_context
def blacklist_remove(ctx, pattern_or_id):
    rows = _api("get", _u("/blacklists"), ctx.obj["profile"])["blacklists"]
    bid = next((b["id"] for b in rows if b["pattern"] == pattern_or_id.lower()), pattern_or_id)
    _api("delete", _u(f"/blacklists/{bid}"), ctx.obj["profile"])
