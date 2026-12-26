import os
import sys

import click

from cloudx_cli.app import cli
from cloudx_cli.common import DEFAULT_URLS, _api, _output

POLICIES = click.Choice(["always", "on-failure", "no"])

def _mount(text: str) -> dict:
    """volume=data,path=/srv or share=photos,path=/photos,ro"""
    out = {}
    for part in text.split(","):
        key, eq, value = part.partition("=")
        if key in ("volume", "share", "path") and value and key not in out:
            out[key] = value
        elif part in ("ro", "rw") and not eq:
            out["read_only"] = part == "ro"
        else:
            raise click.BadParameter(f"{part!r} is not one of volume=, share=, path=, ro", param_hint="--mount")
    if "path" not in out or ("volume" in out) == ("share" in out):
        raise click.BadParameter("volume=NAME,path=/DIR or share=NAME,path=/DIR", param_hint="--mount")
    return out

def _u(path: str) -> str:
    return f"{DEFAULT_URLS['container']}{path}"

@cli.group("container")
def container():
    """Single containers with a tenant IP (Zun-like)"""

@container.command("list")
@click.pass_context
def container_list(ctx):
    _output(_api("get", _u("/containers"), ctx.obj["profile"])["items"], ctx.obj["fmt"], ["id", "name", "image", "ip", "status", "error", "host"])

@container.command("show")
@click.argument("ref")
@click.pass_context
def container_show(ctx, ref):
    _output(_api("get", _u(f"/containers/{ref}"), ctx.obj["profile"]), ctx.obj["fmt"])

@container.command("create")
@click.argument("name")
@click.option("--image", required=True)
@click.option("--network", "network_id", required=True, help="Tenant network id")
@click.option("--subnet", "subnet_id", default=None)
@click.option("--command", "command", multiple=True, help="One argument per --command")
@click.option("--env", "env", multiple=True, help="KEY=VALUE")
@click.option("--cpu", type=float, default=0.5)
@click.option("--memory", "memory_mb", type=int, default=128, help="MB")
@click.option("--security-group", "security_group_ids", multiple=True)
@click.option("--restart-policy", type=POLICIES, default=None, help="Whether it is started again when it ends; always when left out")
@click.option("--registry", default=None, help="Login for a private image (see `container registry`)")
@click.option("--mount", "mounts", multiple=True, help="volume=NAME,path=/DIR or share=NAME,path=/DIR, with ,ro for read-only; may be given 8 times")
@click.pass_context
def container_create(ctx, name, image, network_id, subnet_id, command, env, cpu, memory_mb, security_group_ids, restart_policy, registry, mounts):
    body = {"name": name, "image": image, "network_id": network_id, "cpu": cpu, "memory_mb": memory_mb,
            "command": list(command), "env": dict(e.split("=", 1) for e in env),
            "security_group_ids": list(security_group_ids), **({"subnet_id": subnet_id} if subnet_id else {}), **({"restart_policy": restart_policy} if restart_policy else {}),
            **({"registry": registry} if registry else {}), **({"mounts": [_mount(m) for m in mounts]} if mounts else {})}
    _output(_api("post", _u("/containers"), ctx.obj["profile"], json=body), ctx.obj["fmt"])

@container.command("update")
@click.argument("ref")
@click.option("--name", default=None)
@click.option("--cpu", type=float, default=None)
@click.option("--memory", "memory_mb", type=int, default=None, help="MB")
@click.option("--restart-policy", type=POLICIES, default=None)
@click.pass_context
def container_update(ctx, ref, **new):
    """Change a container while it runs"""
    body = {k: v for k, v in new.items() if v is not None}
    if not body:
        raise click.UsageError("give at least one of --name, --cpu, --memory and --restart-policy")
    _output(_api("patch", _u(f"/containers/{ref}"), ctx.obj["profile"], json=body), ctx.obj["fmt"])

def _action(name):
    @container.command(name)
    @click.argument("ref")
    @click.pass_context
    def cmd(ctx, ref):
        _output(_api("post", _u(f"/containers/{ref}/{name}"), ctx.obj["profile"]), ctx.obj["fmt"])
    return cmd

for _n in ("start", "stop", "restart"):
    _action(_n)

@container.command("logs")
@click.argument("ref")
@click.pass_context
def container_logs(ctx, ref):
    click.echo(_api("get", _u(f"/containers/{ref}/logs"), ctx.obj["profile"])["logs"])

@container.command("exec", context_settings={"ignore_unknown_options": True})
@click.argument("ref")
@click.argument("command", nargs=-1, type=click.UNPROCESSED)
@click.option("--no-tty", is_flag=True, help="Without a terminal; that is also so when the input or the output is not one")
@click.pass_context
def container_exec(ctx, ref, command, no_tty):
    """Run a command in a container, a shell when none is given: cloudx container exec web -- ls -l /"""
    from cloudx_cli import terminal
    tty = not no_tty and sys.stdin.isatty() and sys.stdout.isatty()
    link = _api("post", _u(f"/containers/{ref}/exec"), ctx.obj["profile"], json={"command": list(command) or ["sh"], "tty": tty})
    sys.exit(terminal.run(link["url"], tty, os.environ.get("REQUESTS_CA_BUNDLE")))

@container.group("registry")
def registry():
    """Logins for private images"""

REGISTRY = ["id", "name", "domain", "username"]

@registry.command("list")
@click.pass_context
def registry_list(ctx):
    _output(_api("get", _u("/registries"), ctx.obj["profile"])["items"], ctx.obj["fmt"], REGISTRY)

@registry.command("show")
@click.argument("ref")
@click.pass_context
def registry_show(ctx, ref):
    _output(_api("get", _u(f"/registries/{ref}"), ctx.obj["profile"]), ctx.obj["fmt"])

def _password(from_stdin: bool) -> str:
    return sys.stdin.readline().rstrip("\n") if from_stdin else click.prompt("Password or token", hide_input=True)

@registry.command("create")
@click.argument("name")
@click.option("--domain", required=True, help="As in the name of the image: ghcr.io, registry.example.com:5000, docker.io")
@click.option("--username", required=True)
@click.option("--password-stdin", is_flag=True, help="Read the password from the input instead of asking for it")
@click.pass_context
def registry_create(ctx, name, domain, username, password_stdin):
    body = {"name": name, "domain": domain, "username": username, "password": _password(password_stdin)}
    _output(_api("post", _u("/registries"), ctx.obj["profile"], json=body), ctx.obj["fmt"])

@registry.command("login")
@click.argument("ref")
@click.option("--username", required=True)
@click.option("--password-stdin", is_flag=True, help="Read the password from the input instead of asking for it")
@click.pass_context
def registry_login(ctx, ref, username, password_stdin):
    """Another username or password for a registry"""
    _output(_api("put", _u(f"/registries/{ref}/login"), ctx.obj["profile"], json={"username": username, "password": _password(password_stdin)}), ctx.obj["fmt"])

@registry.command("delete")
@click.argument("ref")
@click.pass_context
def registry_delete(ctx, ref):
    _api("delete", _u(f"/registries/{ref}"), ctx.obj["profile"])

@container.command("delete")
@click.argument("ref")
@click.option("--force", is_flag=True, help="Without its node, when that has been away for 5 minutes")
@click.pass_context
def container_delete(ctx, ref, force):
    _api("delete", _u(f"/containers/{ref}{'?force=true' if force else ''}"), ctx.obj["profile"])
