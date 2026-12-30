import click

from cloudx_cli.app import cli
from cloudx_cli.common import DEFAULT_URLS, _api, _output

def _u(path: str) -> str:
    return f"{DEFAULT_URLS['database']}{path}"

@cli.group("database")
def database():
    """Database instances: PostgreSQL or MariaDB on a VM or in a container (Trove/RDS-like)"""

@database.command("list")
@click.pass_context
def database_list(ctx):
    _output(_api("get", _u("/instances"), ctx.obj["profile"])["items"], ctx.obj["fmt"],
            ["id", "name", "engine", "role", "backend", "storage", "host", "port", "status", "health"])

@database.command("show")
@click.argument("ref")
@click.pass_context
def database_show(ctx, ref):
    _output(_api("get", _u(f"/instances/{ref}"), ctx.obj["profile"]), ctx.obj["fmt"])

@database.command("create")
@click.argument("name")
@click.option("--engine", type=click.Choice(["postgresql", "mariadb"]), required=True)
@click.option("--backend", type=click.Choice(["vm", "container"]), required=True)
@click.option("--network", "network_id", required=True, help="Tenant network id")
@click.option("--storage", type=click.Choice(["local", "block", "file"]), default="local", help="block and file need --backend vm")
@click.option("--size", "size_gb", type=int, default=None, help="GB, for block and file storage")
@click.option("--image", default=None, help="VM only: Ubuntu cloud image")
@click.option("--flavor", default=None, help="VM only")
@click.option("--cpu", type=float, default=None, help="Container only")
@click.option("--memory", "memory_mb", type=int, default=None, help="Container only, MB")
@click.option("--allowed-cidr", default=None, help="Who may connect (default: the network's subnet)")
@click.option("--password", default=None, help="Generated if omitted; shown once")
@click.pass_context
def database_create(ctx, name, **kw):
    body = {"name": name, **{k: v for k, v in kw.items() if v is not None}}
    _output(_api("post", _u("/instances"), ctx.obj["profile"], json=body), ctx.obj["fmt"])

def _action(name, text):
    @database.command(name, help=text)
    @click.argument("ref")
    @click.pass_context
    def cmd(ctx, ref):
        _output(_api("post", _u(f"/instances/{ref}/{name}"), ctx.obj["profile"]), ctx.obj["fmt"])
    return cmd

for _n, _help in (("start", "Start the server or container"), ("stop", "Stop the server or container"),
                  ("restart", "Restart the database, not its server (VM only)")):
    _action(_n, _help)

@database.command("resize")
@click.argument("ref")
@click.option("--flavor", default=None)
@click.option("--size", "size_gb", type=int, default=None, help="GB, more than now; block storage only")
@click.pass_context
def database_resize(ctx, ref, flavor, size_gb):
    """Another flavor or a larger volume (VM only). The database is away while its server stops for it."""
    if not (flavor or size_gb):
        raise click.UsageError("use --flavor, --size or both")
    body = {k: v for k, v in (("flavor", flavor), ("size_gb", size_gb)) if v}
    _output(_api("patch", _u(f"/instances/{ref}"), ctx.obj["profile"], json=body), ctx.obj["fmt"])

@database.command("reset-password")
@click.argument("ref")
@click.option("--password", default=None, help="Generated if omitted; shown once")
@click.pass_context
def database_reset_password(ctx, ref, password):
    """A new password for the administrator (VM only)"""
    _output(_api("post", _u(f"/instances/{ref}/reset-password"), ctx.obj["profile"], json={"password": password} if password else {}), ctx.obj["fmt"])

@database.command("settings")
@click.argument("ref")
@click.option("--set", "given", multiple=True, metavar="NAME=NUMBER", help="Repeatable")
@click.option("--unset", multiple=True, metavar="NAME", help="Back to the default, repeatable")
@click.option("--available", is_flag=True, help="List what can be set")
@click.pass_context
def database_settings(ctx, ref, given, unset, available):
    """Show or change the settings of the engine (VM only). `restart_needed` says when a restart has to apply them."""
    new = dict.fromkeys(unset)
    for g in given:
        name, sep, value = g.partition("=")
        if not sep or not value.lstrip("-").isdigit():
            raise click.UsageError(f"--set {g}: NAME=NUMBER is needed")
        new[name] = int(value)
    url = _u(f"/instances/{ref}/settings")
    r = _api("patch", url, ctx.obj["profile"], json={"settings": new}) if new else _api("get", url, ctx.obj["profile"])
    choice = r.pop("available")
    if available:
        _output(choice, ctx.obj["fmt"], ["name", "min", "max", "unit", "description"])
    else:
        _output(r, ctx.obj["fmt"])

@database.group("db")
def db():
    """Databases inside an instance (VM only)"""

@db.command("list")
@click.argument("instance")
@click.pass_context
def db_list(ctx, instance):
    _output(_api("get", _u(f"/instances/{instance}/databases"), ctx.obj["profile"])["items"], ctx.obj["fmt"], ["name", "status", "error"])

@db.command("create")
@click.argument("instance")
@click.argument("name")
@click.pass_context
def db_create(ctx, instance, name):
    _output(_api("post", _u(f"/instances/{instance}/databases"), ctx.obj["profile"], json={"name": name}), ctx.obj["fmt"])

@db.command("delete")
@click.argument("instance")
@click.argument("name")
@click.pass_context
def db_delete(ctx, instance, name):
    _api("delete", _u(f"/instances/{instance}/databases/{name}"), ctx.obj["profile"])

@database.group("user")
def user():
    """Users of an instance (VM only)"""

@user.command("list")
@click.argument("instance")
@click.pass_context
def user_list(ctx, instance):
    _output(_api("get", _u(f"/instances/{instance}/users"), ctx.obj["profile"])["items"], ctx.obj["fmt"], ["name", "databases", "status", "error"])

@user.command("create")
@click.argument("instance")
@click.argument("name")
@click.option("--database", "databases", multiple=True, help="A database that it may use, repeatable")
@click.option("--password", default=None, help="Generated if omitted; shown once")
@click.pass_context
def user_create(ctx, instance, name, databases, password):
    body = {"name": name, "databases": list(databases), **({"password": password} if password else {})}
    _output(_api("post", _u(f"/instances/{instance}/users"), ctx.obj["profile"], json=body), ctx.obj["fmt"])

@user.command("set-password")
@click.argument("instance")
@click.argument("name")
@click.option("--password", default=None, help="Generated if omitted; shown once")
@click.pass_context
def user_set_password(ctx, instance, name, password):
    _output(_api("post", _u(f"/instances/{instance}/users/{name}/password"), ctx.obj["profile"], json={"password": password} if password else {}), ctx.obj["fmt"])

def _access(name, verb, text):
    @user.command(name, help=text)
    @click.argument("instance")
    @click.argument("user_name", metavar="USER")
    @click.argument("database_name", metavar="DATABASE")
    @click.pass_context
    def cmd(ctx, instance, user_name, database_name):
        _output(_api(verb, _u(f"/instances/{instance}/users/{user_name}/databases/{database_name}"), ctx.obj["profile"]), ctx.obj["fmt"])
    return cmd

_access("grant", "put", "Let a user use a database")
_access("revoke", "delete", "Take a database from a user")

@user.command("delete")
@click.argument("instance")
@click.argument("name")
@click.pass_context
def user_delete(ctx, instance, name):
    _api("delete", _u(f"/instances/{instance}/users/{name}"), ctx.obj["profile"])

@database.command("delete")
@click.argument("ref")
@click.pass_context
def database_delete(ctx, ref):
    _api("delete", _u(f"/instances/{ref}"), ctx.obj["profile"])

@database.group("backup")
def backup():
    """Backups of a VM + block database (crash-consistent copy of the data volume)"""

@backup.command("create")
@click.argument("instance")
@click.option("--name", default=None)
@click.pass_context
def backup_create(ctx, instance, name):
    _output(_api("post", _u(f"/instances/{instance}/backups"), ctx.obj["profile"], json={"name": name}), ctx.obj["fmt"])

@backup.command("list")
@click.pass_context
def backup_list(ctx):
    _output(_api("get", _u("/backups"), ctx.obj["profile"])["items"], ctx.obj["fmt"],
            ["id", "name", "engine", "size_gb", "status", "instance_id"])

@backup.command("schedule")
@click.argument("instance")
@click.option("--every", "every_hours", type=int, help="hours between backups (minimum 1)")
@click.option("--keep", type=int, help="scheduled backups to keep")
@click.option("--off", is_flag=True, help="turn the schedule off")
@click.pass_context
def backup_schedule(ctx, instance, every_hours, keep, off):
    """Automatic backups (run by cloudx-reaper). Only scheduled backups are deleted by --keep."""
    if off == bool(every_hours or keep):
        raise click.UsageError("use --off, or --every and --keep together")
    body = {"every_hours": None, "keep": None} if off else {"every_hours": every_hours, "keep": keep}
    _output(_api("put", _u(f"/instances/{instance}/backup-schedule"), ctx.obj["profile"], json=body), ctx.obj["fmt"])

@backup.command("delete")
@click.argument("ref")
@click.pass_context
def backup_delete(ctx, ref):
    _api("delete", _u(f"/backups/{ref}"), ctx.obj["profile"])

def _new_instance(command):
    for option in (click.option("--network", "network_id", required=True, help="Tenant network id"),
                   click.option("--image", required=True, help="Same Ubuntu image (same engine major version) as the original"),
                   click.option("--flavor", required=True),
                   click.option("--allowed-cidr", default=None),
                   click.option("--password", default=None, help="Generated if omitted; shown once")):
        command = option(command)
    return command

@backup.command("restore")
@click.argument("ref")
@click.argument("name")
@_new_instance
@click.pass_context
def backup_restore(ctx, ref, name, **kw):
    body = {"name": name, **{k: v for k, v in kw.items() if v is not None}}
    _output(_api("post", _u(f"/backups/{ref}/restore"), ctx.obj["profile"], json=body), ctx.obj["fmt"])

@database.group("pitr")
def pitr():
    """Point-in-time recovery of a VM + block database: its logs go to a bucket of the project"""

@pitr.command("enable")
@click.argument("instance")
@click.option("--keep-days", type=click.IntRange(1, 35), default=7, show_default=True, help="How far back a point in time has to be possible")
@click.pass_context
def pitr_enable(ctx, instance, keep_days):
    """The database restarts once. Without a backup schedule, one is set: every 24 hours."""
    _output(_api("put", _u(f"/instances/{instance}/pitr"), ctx.obj["profile"], json={"keep_days": keep_days}), ctx.obj["fmt"])

@pitr.command("disable")
@click.argument("instance")
@click.pass_context
def pitr_disable(ctx, instance):
    """What there is can still be restored for as long as its backups are kept"""
    _output(_api("delete", _u(f"/instances/{instance}/pitr"), ctx.obj["profile"]), ctx.obj["fmt"])

@pitr.command("show")
@click.argument("instance")
@click.pass_context
def pitr_show(ctx, instance):
    """The times that can be restored (UTC), also of an instance that was deleted"""
    _output(_api("get", _u(f"/instances/{instance}/restorable"), ctx.obj["profile"])["ranges"], ctx.obj["fmt"], ["from", "until"])

@database.command("restore-to-time")
@click.argument("instance")
@click.argument("name")
@click.option("--time", "time", required=True, help="Such as '2026-12-29 14:05:00' (UTC), or with an offset: '2026-12-29T21:05:00+07:00'")
@_new_instance
@click.pass_context
def restore_to_time(ctx, instance, name, **kw):
    """A new database instance as INSTANCE was at that second"""
    body = {"name": name, **{k: v for k, v in kw.items() if v is not None}}
    _output(_api("post", _u(f"/instances/{instance}/restore-to-time"), ctx.obj["profile"], json=body), ctx.obj["fmt"])

@database.group("replica")
def replica():
    """Copies of a VM + block database that can be read from, and can become the primary"""

@replica.command("create")
@click.argument("instance")
@click.argument("name")
@click.option("--flavor", default=None, help="Default: that of the primary")
@click.option("--image", default=None, help="Default: that of the primary. Another one has to have the same version of the engine")
@click.pass_context
def replica_create(ctx, instance, name, **kw):
    """Three at most. With the first one the database gets an address that stays when the primary changes; see `database show`."""
    body = {"name": name, **{k: v for k, v in kw.items() if v}}
    _output(_api("post", _u(f"/instances/{instance}/replicas"), ctx.obj["profile"], json=body), ctx.obj["fmt"])

@replica.command("list")
@click.argument("instance")
@click.pass_context
def replica_list(ctx, instance):
    """`lag`: seconds behind the primary"""
    _output(_api("get", _u(f"/instances/{instance}/replicas"), ctx.obj["profile"])["items"], ctx.obj["fmt"],
            ["id", "name", "status", "replication", "lag", "host", "replication_error"])

@replica.command("rebuild")
@click.argument("ref")
@click.option("--flavor", default=None, help="Default: the one it has")
@click.option("--image", default=None, help="Default: that of the primary")
@click.option("--yes", is_flag=True, help="Do not ask")
@click.pass_context
def replica_rebuild(ctx, ref, yes, **kw):
    """A new copy of the primary in the place of a replica that cannot follow any more, such as a primary that was replaced while it was dead"""
    if not yes:
        click.confirm("Its server and its volume are deleted, with the changes that only it has. Go on?", abort=True)
    _output(_api("post", _u(f"/instances/{ref}/rebuild"), ctx.obj["profile"], json={k: v for k, v in kw.items() if v}), ctx.obj["fmt"])

@database.command("promote")
@click.argument("ref")
@click.option("--accept-loss", is_flag=True, help="Do not ask when the primary is dead and its last changes are lost")
@click.pass_context
def promote(ctx, ref, accept_loss):
    """Make a replica the primary. While the primary answers, nothing is lost, and it becomes a replica."""
    profile = ctx.obj["profile"]
    if not accept_loss:
        primary = _api("get", _u(f"/instances/{ref}"), profile).get("primary_id")
        rows = _api("get", _u(f"/instances/{primary}/replicas"), profile)["items"] if primary else []
        lost = next((r["may_lose"] for r in rows if r["id"] == ref), 0)
        if lost != 0:
            time = "an unknown time" if lost is None else f"up to {lost} seconds"
            click.confirm(f"The primary does not answer. Its server is powered off, and its last changes are lost: those of {time}. Go on?", abort=True)
            accept_loss = True
    _output(_api("post", _u(f"/instances/{ref}/promote"), profile, json={"accept_loss": accept_loss}), ctx.obj["fmt"])
