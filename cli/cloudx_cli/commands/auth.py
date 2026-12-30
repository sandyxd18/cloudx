import configparser
import sys
import time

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
@click.option("--sso", "sso", default=None, metavar="IDP",
              help="Sign in at an identity provider (device code: open the link shown, enter the code); the token is saved, no access key")
@click.pass_context
def auth_login(ctx, username, password, project, auth_url, totp, scope, sso):
    """Authenticate with username + password (or --sso) and configure CLI credentials"""
    if sso:
        if username or password or totp or scope:
            click.echo("❌ --sso takes no username, password, --totp or --scope: the identity provider asks for them", err=True)
            sys.exit(2)
        from click.core import ParameterSource

        wanted = project if ctx.get_parameter_source("project") != ParameterSource.DEFAULT else None
        _sso_login(sso, wanted, auth_url or DEFAULT_URLS["auth"])
        return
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

        # an access key when the server made one; otherwise the token itself
        _save_login(target_auth_url, project, token, ak_resp.json() if ak_resp is not None and ak_resp.status_code == 201 else None)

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


def _save_login(auth_url: str, project: str, token: str, access_key: dict | None = None) -> None:
    CLOUDX_DIR.mkdir(parents=True, exist_ok=True)
    crd = configparser.ConfigParser()
    if CREDS_FILE.exists():
        crd.read(CREDS_FILE)
    if not crd.has_section("default"):
        crd["default"] = {}
    if access_key:
        crd["default"]["access_key_id"] = access_key["access_key_id"]
        crd["default"]["secret_access_key"] = access_key["secret_access_key"]
    else:
        crd["default"]["token"] = token
    with open(CREDS_FILE, "w") as f:
        crd.write(f)
    CREDS_FILE.chmod(0o600)

    cfg = configparser.ConfigParser()
    if CONFIG_FILE.exists():
        cfg.read(CONFIG_FILE)
    if not cfg.has_section("default"):
        cfg["default"] = {}
    cfg["default"]["auth_url"] = auth_url
    cfg["default"]["project"] = project
    cfg["default"]["output"] = "table"
    with open(CONFIG_FILE, "w") as f:
        cfg.write(f)
    CONFIG_FILE.chmod(0o600)


def _sso_login(idp: str, project: str | None, auth_url: str) -> None:
    """Device-code login: auth-api asks the provider for a code, the user approves it in a browser, the CLI polls."""
    click.echo(f"☁  cloudx auth login --sso {idp}\n")
    try:
        r = requests.post(f"{auth_url}/auth/sso/{idp}/device", json={"project": project} if project else {}, timeout=15)
    except requests.RequestException as exc:
        click.echo(f"❌ auth-api unreachable: {exc}", err=True)
        sys.exit(1)
    if r.status_code != 200:
        click.echo(f"❌ SSO login could not start: {_detail(r) or r.status_code}", err=True)
        sys.exit(1)
    start = r.json()
    click.echo("Open this link in a browser and sign in:")
    click.echo(f"    {start.get('verification_uri_complete') or start['verification_uri']}")
    click.echo(f"Code: {start['user_code']}\n")
    interval, left = int(start.get("interval") or 5), int(start.get("expires_in") or 600)
    click.echo("Waiting for the sign-in...", nl=False)
    while left > 0:
        time.sleep(interval)
        left -= interval
        try:
            r = requests.post(f"{auth_url}/auth/sso/device/token", json={"request_id": start["request_id"]}, timeout=15)
        except requests.RequestException as exc:
            click.echo(f" ✗\n❌ auth-api unreachable: {exc}", err=True)
            sys.exit(1)
        if r.status_code == 201:
            data = r.json()
            project_name = (data.get("project") or {}).get("name") or project or ""
            _save_login(auth_url, project_name, data["token"])
            click.echo(" ✓")
            click.echo(f"\n✓ Logged in as '{(data.get('user') or {}).get('username', '?')}' in project '{project_name}'")
            click.echo(f"✓ Token saved to {CREDS_FILE} (no access key: sign in again when it expires)")
            return
        reason = _detail(r)
        if reason == "authorization_pending":
            continue
        if reason == "slow_down":
            interval += 5
            continue
        click.echo(f" ✗\n❌ SSO login failed: {reason or r.status_code}", err=True)
        sys.exit(1)
    click.echo(" ✗\n❌ The code expired before the sign-in; run the command again", err=True)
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


@auth_project.group("quota")
def project_quota():
    """How much a project may have"""


@project_quota.command("show")
@click.argument("project")
@click.pass_context
def project_quota_show(ctx, project):
    _output(_api("get", f"{DEFAULT_URLS['auth']}/projects/{project}/quota", ctx.obj["profile"]), ctx.obj["fmt"])


QUOTAS = ("max_instances", "max_vcpus", "max_ram_mb", "max_volume_gb", "max_networks", "max_subnets", "max_ports", "max_routers", "max_floating_ips",
          "max_security_groups", "max_zones", "max_recordsets", "max_buckets", "max_object_gb", "max_queues", "max_message_mb", "max_load_balancers",
          "max_shares", "max_share_gb", "max_share_snapshots",
          "max_containers", "max_container_vcpus", "max_container_ram_mb", "max_leases", "max_lease_instances", "max_clusters", "max_databases", "max_scaling_groups")


@project_quota.command("set")
@click.argument("project")
@click.argument("limits", nargs=-1, required=True, metavar="NAME=NUMBER...")
@click.pass_context
def project_quota_set(ctx, project, limits):
    """Change limits of a project (admin), such as max_buckets=20 max_object_gb=1000; "quota show" has the names"""
    body = {}
    for limit in limits:
        name, _, number = limit.partition("=")
        if name not in QUOTAS or not number.isdigit():
            raise click.BadParameter(f"{limit!r}: use NAME=NUMBER with one of {', '.join(QUOTAS)}")
        body[name] = int(number)
    _output(_api("put", f"{DEFAULT_URLS['auth']}/projects/{project}/quota", ctx.obj["profile"], json=body), ctx.obj["fmt"])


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


# Identity providers (SSO)
@auth.group("idp")
def auth_idp():
    """Identity providers for SSO (OpenID Connect) and their group mappings"""


_IDP_COLUMNS = ["id", "name", "domain_id", "issuer", "client_id", "enabled", "mfa_trusted"]


@auth_idp.command("list")
@click.pass_context
def idp_list(ctx):
    data = _api("get", f"{DEFAULT_URLS['auth']}/identity-providers", ctx.obj["profile"])
    _output(data["items"], ctx.obj["fmt"], _IDP_COLUMNS)


@auth_idp.command("show")
@click.argument("ref")
@click.pass_context
def idp_show(ctx, ref):
    _output(_api("get", f"{DEFAULT_URLS['auth']}/identity-providers/{ref}", ctx.obj["profile"]), ctx.obj["fmt"])


@auth_idp.command("create")
@click.argument("name")
@click.option("--protocol", type=click.Choice(["oidc", "saml"]), default="oidc", show_default=True)
@click.option("--domain", required=True, help="Domain (id or name) whose users sign in through this provider")
@click.option("--issuer", required=True, help="OIDC: issuer URL, exactly as in the id_tokens. SAML: the provider's entity ID")
@click.option("--client-id", required=True, help="OIDC: the client id. SAML: CloudX's entity ID at the provider")
@click.option("--client-secret", default=None, help="OIDC only. Kept in key-manager; asked for when not given")
@click.option("--redirect-uri", "redirect_uris", multiple=True, required=True,
              help="Dashboard callback, e.g. https://cloud.example/api/auth/session/sso/callback; "
                   "SAML: the ACS, https://cloud.example/api/auth/session/sso/saml/acs (repeatable)")
@click.option("--display-name", default=None, help="Text of the login button")
@click.option("--discovery-url", default=None, help="OIDC: where to fetch the discovery document, if not at the issuer")
@click.option("--metadata-url", default=None, help="SAML: the provider's metadata (e.g. .../protocol/saml/descriptor)")
@click.option("--scopes", default=None, help="Default: openid profile email")
@click.option("--groups-claim", default=None, help="Default: groups")
@click.option("--username-claim", default=None, help="Default: preferred_username")
@click.option("--mfa-trusted/--no-mfa-trusted", default=False, help="Logins through it satisfy mfa_required (the provider does MFA)")
@click.pass_context
def idp_create(ctx, name, protocol, domain, issuer, client_id, client_secret, redirect_uris, display_name, discovery_url,
               metadata_url, scopes, groups_claim, username_claim, mfa_trusted):
    """Register an OpenID Connect or SAML provider for a domain (admin)"""
    if protocol == "saml" and (client_secret or discovery_url or scopes):
        raise click.UsageError("a SAML provider takes --metadata-url, not --client-secret, --discovery-url or --scopes")
    if protocol == "oidc" and metadata_url:
        raise click.UsageError("--metadata-url is for --protocol saml (OpenID Connect uses --discovery-url)")
    if protocol == "saml" and not metadata_url:
        raise click.UsageError("a SAML provider needs --metadata-url")
    if protocol == "oidc" and not client_secret:
        client_secret = click.prompt("Client secret", hide_input=True)
    body = {"name": name, "protocol": protocol, "domain": domain, "issuer": issuer, "client_id": client_id,
            "redirect_uris": list(redirect_uris), "mfa_trusted": mfa_trusted}
    body.update({k: v for k, v in {"client_secret": client_secret, "display_name": display_name, "discovery_url": discovery_url,
                                   "metadata_url": metadata_url, "scopes": scopes, "groups_claim": groups_claim,
                                   "username_claim": username_claim}.items() if v is not None})
    _output(_api("post", f"{DEFAULT_URLS['auth']}/identity-providers", ctx.obj["profile"], json=body), ctx.obj["fmt"])


@auth_idp.command("set")
@click.argument("ref")
@click.option("--display-name", default=None)
@click.option("--issuer", default=None)
@click.option("--client-id", default=None)
@click.option("--client-secret", default=None, help="A new client secret (the old one is deleted from key-manager)")
@click.option("--metadata-url", default=None, help="SAML: a new metadata URL")
@click.option("--redirect-uri", "redirect_uris", multiple=True, help="Replaces the list (repeatable)")
@click.option("--scopes", default=None)
@click.option("--groups-claim", default=None)
@click.option("--username-claim", default=None)
@click.option("--enable/--disable", default=None)
@click.option("--mfa-trusted/--no-mfa-trusted", default=None)
@click.pass_context
def idp_set(ctx, ref, display_name, issuer, client_id, client_secret, metadata_url, redirect_uris, scopes, groups_claim,
            username_claim, enable, mfa_trusted):
    """Change an identity provider (admin)"""
    body = {k: v for k, v in {"display_name": display_name, "issuer": issuer, "client_id": client_id,
                              "client_secret": client_secret, "metadata_url": metadata_url, "scopes": scopes, "groups_claim": groups_claim,
                              "username_claim": username_claim, "enabled": enable, "mfa_trusted": mfa_trusted}.items()
            if v is not None}
    if redirect_uris:
        body["redirect_uris"] = list(redirect_uris)
    if not body:
        raise click.UsageError("nothing to change")
    _output(_api("patch", f"{DEFAULT_URLS['auth']}/identity-providers/{ref}", ctx.obj["profile"], json=body), ctx.obj["fmt"])


@auth_idp.command("delete")
@click.argument("ref")
@click.pass_context
def idp_delete(ctx, ref):
    """Delete an identity provider: its mappings go, its users are disabled (admin)"""
    _api("delete", f"{DEFAULT_URLS['auth']}/identity-providers/{ref}", ctx.obj["profile"])
    click.echo(f"✓ Identity provider {ref} deleted")


@auth_idp.group("mapping")
def idp_mapping():
    """Which provider groups get which role in which project"""


@idp_mapping.command("list")
@click.argument("ref")
@click.pass_context
def idp_mapping_list(ctx, ref):
    data = _api("get", f"{DEFAULT_URLS['auth']}/identity-providers/{ref}/mappings", ctx.obj["profile"])
    _output(data["items"], ctx.obj["fmt"], ["id", "group", "project_id", "role"])


@idp_mapping.command("add")
@click.argument("ref")
@click.option("--group", required=True, help='A value of the groups claim, or "*" for every user of the provider')
@click.option("--project", required=True, help="A project of the provider's domain (id or name)")
@click.option("--role", type=click.Choice(["member", "reader"]), default="member", show_default=True)
@click.pass_context
def idp_mapping_add(ctx, ref, group, project, role):
    body = {"group": group, "project": project, "role": role}
    _output(_api("post", f"{DEFAULT_URLS['auth']}/identity-providers/{ref}/mappings", ctx.obj["profile"], json=body), ctx.obj["fmt"])


@idp_mapping.command("remove")
@click.argument("ref")
@click.argument("mapping_id")
@click.pass_context
def idp_mapping_remove(ctx, ref, mapping_id):
    _api("delete", f"{DEFAULT_URLS['auth']}/identity-providers/{ref}/mappings/{mapping_id}", ctx.obj["profile"])
    click.echo(f"✓ Mapping {mapping_id} removed")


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
