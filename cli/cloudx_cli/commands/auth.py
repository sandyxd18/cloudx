import configparser
import sys

import click
import requests

from cloudx_cli.app import cli
from cloudx_cli.common import (
    CLOUDX_DIR,
    CONFIG_FILE,
    CREDS_FILE,
    DEFAULT_URLS,
    _api,
    _load_config,
    _load_creds,
    _output,
    scope_body,
)


# ═══════════════════════════════════════════════════════════════════════════════
# AUTH
# ═══════════════════════════════════════════════════════════════════════════════
@cli.group()
@click.pass_context
def auth(ctx):
    """Authentication and identity management"""


@auth.command("configure")
@click.pass_context
def auth_configure(ctx):
    """Configure access key credentials and CLI preferences"""
    click.echo("☁  cloudx configure\n")
    CLOUDX_DIR.mkdir(parents=True, exist_ok=True)

    # Load existing values as defaults
    existing_creds = _load_creds("default")
    existing_config = _load_config("default")

    access_key_id = click.prompt(
        "CloudX Access Key ID",
        default=existing_creds.get("access_key_id", "") or None,
    )
    secret_key = click.prompt(
        "CloudX Secret Access Key",
        default=existing_creds.get("secret_access_key", "") or None,
        hide_input=True,
    )
    project = click.prompt(
        "Default project",
        default=existing_config.get("project", "admin"),
    )
    fmt = click.prompt(
        "Default output format",
        type=click.Choice(["json", "table"]),
        default=existing_config.get("output", "table"),
    )

    # Write config
    cfg = configparser.ConfigParser()
    if CONFIG_FILE.exists():
        cfg.read(CONFIG_FILE)
    if not cfg.has_section("default"):
        cfg["DEFAULT"] = {}
    cfg["DEFAULT"]["project"] = project
    cfg["DEFAULT"]["output"]  = fmt
    with open(CONFIG_FILE, "w") as f:
        cfg.write(f)
    CONFIG_FILE.chmod(0o600)

    # Write credentials
    crd = configparser.ConfigParser()
    if CREDS_FILE.exists():
        crd.read(CREDS_FILE)
    if not crd.has_section("default"):
        crd["DEFAULT"] = {}
    crd["DEFAULT"]["access_key_id"]     = access_key_id
    crd["DEFAULT"]["secret_access_key"] = secret_key
    with open(CREDS_FILE, "w") as f:
        crd.write(f)
    CREDS_FILE.chmod(0o600)

    # Validate credentials
    click.echo("\nValidating credentials...", nl=False)
    try:
        r = requests.post(
            f"{DEFAULT_URLS['auth']}/auth/tokens/access-key",
            headers={"X-Access-Key-Id": access_key_id, "X-Secret-Access-Key": secret_key},
            timeout=5,
        )
        if r.status_code == 201:
            click.echo(" ✓")
        else:
            click.echo(f" ✗ (HTTP {r.status_code})")
            click.echo("⚠️  Credentials saved but validation failed. Check your access key.", err=True)
    except requests.ConnectionError:
        click.echo(f" ✗ (connection failed)")
        click.echo(f"⚠️  Credentials saved but could not reach auth-api at {DEFAULT_URLS['auth']}", err=True)

    click.echo(f"\n✓ Configuration saved to {CLOUDX_DIR}")


@auth.command("login")
@click.option("--username", "-u", default=None, help="User name to authenticate")
@click.option("--password", "-p", default=None, help="Password")
@click.option("--project", default="admin", help="Default project scope")
@click.option("--auth-url", default=None, help="Auth API endpoint URL")
@click.option("--totp", default=None, help="Code of the authenticator app (or a recovery code) for a user with MFA; asked for when needed")
@click.option("--scope", default=None, help="domain:<ref> (domain admins), project:<ref> or system (admins); the token is saved as is, no access key")
@click.pass_context
def auth_login(ctx, username, password, project, auth_url, totp, scope):
    """Authenticate with username + password and configure CLI credentials"""
    try:
        scope_json = scope_body(scope)
    except ValueError as exc:
        click.echo(f"❌ {exc}", err=True)
        sys.exit(2)
    click.echo("☁  cloudx auth login\n")
    target_auth_url = auth_url or DEFAULT_URLS["auth"]

    if not username:
        username = click.prompt("Username", default="admin")
    if not password:
        password = click.prompt("Password", hide_input=True)

    click.echo("Authenticating...", nl=False)
    try:
        body = {"username": username, "password": password, **({"totp": totp} if totp else {}),
                **({"scope": scope_json} if scope_json else {})}
        r = requests.post(f"{target_auth_url}/auth/tokens", json=body, timeout=5)
        if r.status_code == 401 and _detail(r) == "mfa_required" and not totp:
            click.echo(" MFA")
            methods = [m for m in (getattr(r, "headers", None) or {}).get("X-Cloudx-MFA-Methods", "totp").split(",") if m]
            if "totp" in methods:
                code = click.prompt("Code from your authenticator app (or a recovery code)")
            elif "recovery" in methods:
                click.echo("This account signs in with a security key, which the CLI cannot use.")
                code = click.prompt("Recovery code")
            else:
                click.echo("❌ This account signs in with a security key only, which the CLI cannot use. Sign in on the "
                           "dashboard and set up an authenticator app (Security page).", err=True)
                sys.exit(1)
            r = requests.post(f"{target_auth_url}/auth/tokens", json={**body, "totp": code}, timeout=5)
        if r.status_code != 201:
            reason = _detail(r)
            click.echo(f" ✗\n❌ Login failed: {reason if reason in ('invalid mfa code', 'mfa_required') or r.status_code == 429 else 'invalid credentials'} (HTTP {r.status_code})", err=True)
            sys.exit(1)
        click.echo(" ✓")
        token_data = r.json()
        token = token_data["token"]
        enrolment = bool(token_data.get("mfa_enrolment_required"))

        CLOUDX_DIR.mkdir(parents=True, exist_ok=True)

        # Generate a CLI access key for persistent access; a scoped login keeps its token (an access key gives a project token),
        # and so does an enrolment login (its token can only set up MFA)
        ak_resp = None if (scope_json or enrolment) else requests.post(
            f"{target_auth_url}/access-keys",
            headers={"X-Auth-Token": token, "Content-Type": "application/json"},
            json={"name": f"cli-{username}"},
            timeout=5,
        )

        crd = configparser.ConfigParser()
        if CREDS_FILE.exists():
            crd.read(CREDS_FILE)
        if not crd.has_section("default"):
            crd["default"] = {}

        if ak_resp is not None and ak_resp.status_code == 201:
            ak_data = ak_resp.json()
            crd["default"]["access_key_id"] = ak_data["access_key_id"]
            crd["default"]["secret_access_key"] = ak_data["secret_access_key"]
        else:
            # Fallback to direct token if access key creation is not supported
            crd["default"]["token"] = token

        with open(CREDS_FILE, "w") as f:
            crd.write(f)
        CREDS_FILE.chmod(0o600)

        cfg = configparser.ConfigParser()
        if CONFIG_FILE.exists():
            cfg.read(CONFIG_FILE)
        if not cfg.has_section("default"):
            cfg["default"] = {}
        cfg["default"]["auth_url"] = target_auth_url
        cfg["default"]["project"] = project
        cfg["default"]["output"] = "table"
        with open(CONFIG_FILE, "w") as f:
            cfg.write(f)
        CONFIG_FILE.chmod(0o600)

        if enrolment:
            click.echo(f"\n⚠ A second factor is required here and '{username}' has none. This session lasts 15 minutes "
                       "and can only set one up:")
            click.echo("    cloudx auth mfa enable      # then log in again: cloudx auth login")
            return
        click.echo(f"\n✓ Successfully logged in as '{username}' in project '{project}'")
        click.echo(f"✓ Credentials saved to {CREDS_FILE}")
        click.echo(f"✓ Configuration saved to {CONFIG_FILE}")
    except Exception as e:
        click.echo(f"\n❌ Login error: {e}", err=True)
        sys.exit(1)


def _detail(response) -> str:
    try:
        return str(response.json().get("detail", ""))
    except (ValueError, AttributeError):
        return ""


# Second factor (TOTP)
@auth.group("mfa")
def auth_mfa():
    """TOTP second factor for your login"""


@auth_mfa.command("enable")
@click.pass_context
def auth_mfa_enable(ctx):
    """Make a secret, add it to an authenticator app, confirm with one code"""
    enrolment = _api("post", f"{DEFAULT_URLS['auth']}/auth/mfa/totp", ctx.obj["profile"])
    click.echo("Add this to your authenticator app (as a QR code from the URI, or type the secret):")
    click.echo(f"  secret: {enrolment['secret']}")
    click.echo(f"  uri:    {enrolment['uri']}")
    code = click.prompt("Code shown by the app")
    done = _api("post", f"{DEFAULT_URLS['auth']}/auth/mfa/totp/confirm", ctx.obj["profile"], json={"code": code})
    click.echo("\n✓ MFA is on. Recovery codes (each works once; they are not shown again, keep them somewhere safe):")
    for recovery in done["recovery_codes"]:
        click.echo(f"  {recovery}")


@auth_mfa.command("disable")
@click.pass_context
def auth_mfa_disable(ctx):
    """Switch MFA off, with a code from the app or a recovery code"""
    code = click.prompt("Code from your authenticator app (or a recovery code)")
    _api("post", f"{DEFAULT_URLS['auth']}/auth/mfa/totp/disable", ctx.obj["profile"], json={"code": code})
    click.echo("✓ MFA is off")


@auth_mfa.command("status")
@click.pass_context
def auth_mfa_status(ctx):
    """Whether you have a second factor (app, security keys) and how many recovery codes are left"""
    state = _api("get", f"{DEFAULT_URLS['auth']}/auth/mfa", ctx.obj["profile"])
    keys = state.get("webauthn_credentials", 0)
    parts = [f"authenticator app {'on' if state['enabled'] else 'off'}"]
    if keys:
        parts.append(f"{keys} security key{'s' if keys != 1 else ''} (dashboard only)")
    if state["enabled"] or keys:
        parts.append(f"{state['recovery_codes_left']} recovery codes left")
    click.echo(f"MFA is {'on' if state['enabled'] or keys else 'off'}: " + ", ".join(parts))


@auth_mfa.command("reset")
@click.argument("user")
@click.pass_context
def auth_mfa_reset(ctx, user):
    """Admin: switch MFA off for a user who lost the app and the recovery codes"""
    _api("delete", f"{DEFAULT_URLS['auth']}/users/{user}/mfa", ctx.obj["profile"])
    click.echo(f"✓ MFA of {user} is off")


# Project subcommands
@auth.group("project")
def auth_project():
    """Manage projects"""


@auth_project.command("create")
@click.argument("name")
@click.option("--description", "-d", default="")
@click.option("--domain", default=None, help="Domain id (system admin only; a domain admin always uses its own)")
@click.pass_context
def project_create(ctx, name, description, domain):
    data = _api("post", f"{DEFAULT_URLS['auth']}/projects",
                ctx.obj["profile"], json={"name": name, "description": description, "domain_id": domain})
    _output(data, ctx.obj["fmt"])


@auth_project.command("list")
@click.pass_context
def project_list(ctx):
    data = _api("get", f"{DEFAULT_URLS['auth']}/projects", ctx.obj["profile"])
    _output(data["items"], ctx.obj["fmt"], ["id", "name", "domain_id", "description", "enabled", "mfa_required"])


@auth_project.command("show")
@click.argument("ref")
@click.pass_context
def project_show(ctx, ref):
    data = _api("get", f"{DEFAULT_URLS['auth']}/projects/{ref}", ctx.obj["profile"])
    _output(data, ctx.obj["fmt"])


@auth_project.command("set")
@click.argument("ref")
@click.option("--description", default=None)
@click.option("--enable/--disable", default=None)
@click.option("--mfa-required/--no-mfa-required", default=None,
              help="Users of the project need a second factor to sign in (those without one can only set one up)")
@click.pass_context
def project_set(ctx, ref, description, enable, mfa_required):
    """Change a project"""
    body = {k: v for k, v in {"description": description, "enabled": enable, "mfa_required": mfa_required}.items() if v is not None}
    if not body:
        raise click.UsageError("nothing to change: pass --description, --enable/--disable or --mfa-required/--no-mfa-required")
    _output(_api("put", f"{DEFAULT_URLS['auth']}/projects/{ref}", ctx.obj["profile"], json=body), ctx.obj["fmt"])


@auth_project.command("delete")
@click.argument("ref")
@click.pass_context
def project_delete(ctx, ref):
    _api("delete", f"{DEFAULT_URLS['auth']}/projects/{ref}", ctx.obj["profile"])
    click.echo(f"✓ Project {ref} deleted")


@auth_project.group("policy")
def project_policy():
    """Per-project policy rules: they narrow what the cloud policy allows in one project"""


@project_policy.command("list")
@click.argument("project")
@click.pass_context
def project_policy_list(ctx, project):
    data = _api("get", f"{DEFAULT_URLS['auth']}/projects/{project}/policy", ctx.obj["profile"])
    rows = [{"action": action, "rule": rule} for action, rule in sorted(data["rules"].items())]
    _output(rows, ctx.obj["fmt"], ["action", "rule"])


@project_policy.command("set")
@click.argument("project")
@click.argument("action")
@click.argument("rule")
@click.pass_context
def project_policy_set(ctx, project, action, rule):
    """Narrow ACTION in PROJECT: allowed only when the cloud rule AND RULE allow it (e.g. "role:admin")."""
    data = _api("put", f"{DEFAULT_URLS['auth']}/projects/{project}/policy/{action}", ctx.obj["profile"], json={"rule": rule})
    _output(data, ctx.obj["fmt"])


@project_policy.command("unset")
@click.argument("project")
@click.argument("action")
@click.pass_context
def project_policy_unset(ctx, project, action):
    _api("delete", f"{DEFAULT_URLS['auth']}/projects/{project}/policy/{action}", ctx.obj["profile"])
    click.echo(f"✓ Rule for {action} removed from {project}")


# Domain subcommands
@auth.group("domain")
def auth_domain():
    """Manage domains"""


@auth_domain.command("list")
@click.pass_context
def domain_list(ctx):
    data = _api("get", f"{DEFAULT_URLS['auth']}/v3/domains", ctx.obj["profile"])
    _output(data["domains"], ctx.obj["fmt"], ["id", "name", "description", "enabled", "mfa_required"])


@auth_domain.command("set")
@click.argument("ref")
@click.option("--description", default=None)
@click.option("--enable/--disable", default=None)
@click.option("--mfa-required/--no-mfa-required", default=None,
              help="Users of every project of the domain need a second factor to sign in (system admin)")
@click.pass_context
def domain_set(ctx, ref, description, enable, mfa_required):
    """Change a domain"""
    body = {k: v for k, v in {"description": description, "enabled": enable, "mfa_required": mfa_required}.items() if v is not None}
    if not body:
        raise click.UsageError("nothing to change: pass --description, --enable/--disable or --mfa-required/--no-mfa-required")
    _output(_api("patch", f"{DEFAULT_URLS['auth']}/v3/domains/{ref}", ctx.obj["profile"], json=body), ctx.obj["fmt"])


# User subcommands
@auth.group("user")
def auth_user():
    """Manage users"""


@auth_user.command("create")
@click.argument("username")
@click.option("--email", required=True)
@click.option("--password", prompt=True, hide_input=True, confirmation_prompt=True)
@click.option("--project", required=True)
@click.option("--role", type=click.Choice(["admin", "member", "reader"]), default="member")
@click.option("--domain-admin", is_flag=True, help="Make the user an admin of its domain (system admin only)")
@click.pass_context
def user_create(ctx, username, email, password, project, role, domain_admin):
    data = _api("post", f"{DEFAULT_URLS['auth']}/users", ctx.obj["profile"],
                json={"username": username, "email": email, "password": password,
                      "project_id": project, "role": role, "is_domain_admin": domain_admin})
    _output(data, ctx.obj["fmt"])


@auth_user.command("list")
@click.pass_context
def user_list(ctx):
    data = _api("get", f"{DEFAULT_URLS['auth']}/users", ctx.obj["profile"])
    _output(data["items"], ctx.obj["fmt"], ["id", "username", "email", "role", "domain_id", "is_domain_admin", "enabled"])


@auth_user.command("show")
@click.argument("ref")
@click.pass_context
def user_show(ctx, ref):
    data = _api("get", f"{DEFAULT_URLS['auth']}/users/{ref}", ctx.obj["profile"])
    _output(data, ctx.obj["fmt"])


@auth_user.command("set")
@click.argument("ref")
@click.option("--role", type=click.Choice(["admin", "member", "reader"]))
@click.option("--email")
@click.option("--password")
@click.option("--enable/--disable", default=None)
@click.pass_context
def user_set(ctx, ref, role, email, password, enable):
    payload = {}
    if role:     payload["role"] = role
    if email:    payload["email"] = email
    if password: payload["password"] = password
    if enable is not None: payload["enabled"] = enable
    data = _api("put", f"{DEFAULT_URLS['auth']}/users/{ref}", ctx.obj["profile"], json=payload)
    _output(data, ctx.obj["fmt"])


@auth_user.command("delete")
@click.argument("ref")
@click.pass_context
def user_delete(ctx, ref):
    _api("delete", f"{DEFAULT_URLS['auth']}/users/{ref}", ctx.obj["profile"])
    click.echo(f"✓ User {ref} deleted")


# Group subcommands
@auth.group("group")
def auth_group():
    """Manage groups"""


@auth_group.command("create")
@click.argument("name")
@click.option("--description", "-d", default="")
@click.pass_context
def group_create(ctx, name, description):
    data = _api("post", f"{DEFAULT_URLS['auth']}/groups", ctx.obj["profile"],
                json={"name": name, "description": description})
    _output(data, ctx.obj["fmt"])


@auth_group.command("list")
@click.pass_context
def group_list(ctx):
    data = _api("get", f"{DEFAULT_URLS['auth']}/groups", ctx.obj["profile"])
    _output(data["items"], ctx.obj["fmt"], ["id", "name", "project_id"])


@auth_group.command("add-member")
@click.argument("group")
@click.argument("user")
@click.pass_context
def group_add_member(ctx, group, user):
    _api("put", f"{DEFAULT_URLS['auth']}/groups/{group}/members/{user}", ctx.obj["profile"])
    click.echo(f"✓ User {user} added to group {group}")


@auth_group.command("remove-member")
@click.argument("group")
@click.argument("user")
@click.pass_context
def group_remove_member(ctx, group, user):
    _api("delete", f"{DEFAULT_URLS['auth']}/groups/{group}/members/{user}", ctx.obj["profile"])
    click.echo(f"✓ User {user} removed from group {group}")


@auth_group.command("delete")
@click.argument("ref")
@click.pass_context
def group_delete(ctx, ref):
    _api("delete", f"{DEFAULT_URLS['auth']}/groups/{ref}", ctx.obj["profile"])
    click.echo(f"✓ Group {ref} deleted")


# Application credential subcommands
@auth.group("appcred")
def auth_appcred():
    """Manage application credentials"""


@auth_appcred.command("rotate")
@click.argument("user")
@click.argument("cred")
@click.option("--grace-seconds", type=click.IntRange(0, 86400), default=0, show_default=True,
              help="Keep the old secret working for this long (0 = it stops working now)")
@click.pass_context
def appcred_rotate(ctx, user, cred, grace_seconds):
    """Issue a new secret for an application credential. The secret is shown ONCE."""
    data = _api("post", f"{DEFAULT_URLS['auth']}/v3/users/{user}/application_credentials/{cred}/rotate",
                ctx.obj["profile"], json={"grace_seconds": grace_seconds})
    click.echo(f"\n✓ Application credential {cred} rotated. Save the secret now — it will not be shown again!\n")
    click.echo(f"  Application Credential ID: {data['id']}")
    click.echo(f"  Secret:                    {data['secret']}\n")
    if grace_seconds:
        click.echo(f"The previous secret keeps working for {grace_seconds} seconds.")
    else:
        click.echo("The previous secret no longer works.")


# Access key subcommands
@auth.group("access-key")
def auth_access_key():
    """Manage access keys (CLI credentials)"""


@auth_access_key.command("create")
@click.option("--name", default="default")
@click.pass_context
def access_key_create(ctx, name):
    """Generate a new access key. Secret is shown ONCE."""
    data = _api("post", f"{DEFAULT_URLS['auth']}/access-keys", ctx.obj["profile"],
                json={"name": name})
    click.echo(f"\n✓ Access key created. Save the secret now — it won't be shown again!\n")
    click.echo(f"  Access Key ID:     {data['access_key_id']}")
    click.echo(f"  Secret Access Key: {data.get('secret_access_key', '(hidden)')}\n")
    click.echo(f"Add to ~/.cloudx/credentials:")
    click.echo(f"  [default]")
    click.echo(f"  access_key_id = {data['access_key_id']}")
    click.echo(f"  secret_access_key = {data.get('secret_access_key', '...')}")


@auth_access_key.command("list")
@click.pass_context
def access_key_list(ctx):
    data = _api("get", f"{DEFAULT_URLS['auth']}/access-keys", ctx.obj["profile"])
    _output(data["items"], ctx.obj["fmt"], ["id", "access_key_id", "name", "enabled", "created_at"])


@auth_access_key.command("revoke")
@click.argument("key_id")
@click.pass_context
def access_key_revoke(ctx, key_id):
    _api("delete", f"{DEFAULT_URLS['auth']}/access-keys/{key_id}", ctx.obj["profile"])
    click.echo(f"✓ Access key {key_id} revoked")
