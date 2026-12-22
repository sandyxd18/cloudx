"""cloudx-manage: administration commands for an installed CloudX node.

    cloudx-manage db sync [service ...]                  apply database migrations (all services by default)
    cloudx-manage conf init [--path P] [--sample S]      create cloudx.conf from the sample and fill in missing secrets
    cloudx-manage catalog sync [--dry-run]               make the service catalog match the service URLs in the conf
    cloudx-manage policy check [FILE]                    validate a policy file and list the rules that differ from the defaults
    cloudx-manage policy defaults                        print the built-in policy as a commented YAML file
    cloudx-manage tls init-ca|issue|bundle|status|enable|disable|check   internal TLS: CA, node certificates, the nginx switch (docs/internal-tls.md)
    cloudx-manage tls rabbitmq|postgres enable|disable   TLS on this node's broker or database
    cloudx-manage tls libvirt enable|disable             live migration over TLS on this compute node
    cloudx-manage ha render --inventory F --secrets F --out DIR [--force]   write the HA controllers' configuration files

`conf init` never changes a secret that already has a value: rotating auth_secret_key would invalidate every token.
"""
import argparse
import os
import re
import secrets
import string
import sys
import tempfile
from pathlib import Path

from sqlalchemy.exc import SQLAlchemyError

from . import migrate, policy
from .config import load_service_config

TLS_DIR = "/etc/cloudx/tls"
CONF_PATH = "/etc/cloudx/cloudx.conf"
SAMPLE_PATH = "/usr/share/cloudx/cloudx.conf.sample"
CONF_MODE = 0o640
_ALNUM = string.ascii_letters + string.digits

SECRETS = {  # same keys and strength as scripts/install-systemd.sh
    "auth_secret_key": lambda: secrets.token_hex(32),
    "auth_admin_password": lambda: "".join(secrets.choice(_ALNUM) for _ in range(18)),
    "key_manager_master_key": lambda: secrets.token_hex(32),
    "metrics_token": lambda: secrets.token_hex(24),
    "internal_token": lambda: secrets.token_hex(24),
}


def _has_value(lines: list[str], key: str) -> bool:
    return any(re.match(rf"{key}[ \t]*=[ \t]*\S", line) for line in lines)


def init_conf(path: Path, sample: Path) -> list[str]:
    """Create `path` from `sample` if missing, then fill each absent or empty secret. Returns the keys generated."""
    path = Path(path)
    existing = path.stat() if path.exists() else None
    lines = (path if existing else Path(sample)).read_text().splitlines(keepends=True)

    missing = [key for key in SECRETS if not _has_value(lines, key)]
    if not missing and existing:
        return []

    lines = [line for line in lines if not any(re.match(rf"{key}[ \t]*=", line) for key in missing)]
    new = [f"{key} = {SECRETS[key]()}\n" for key in missing]
    at = next((i + 1 for i, line in enumerate(lines) if line.strip() == "[DEFAULT]"), None)
    if at is None:
        lines[:0] = ["[DEFAULT]\n"]
        at = 1
    if not lines[at - 1].endswith("\n"):
        lines[at - 1] += "\n"
    lines[at:at] = new

    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        os.fchmod(fd, CONF_MODE)  # before any secret is written
        with os.fdopen(fd, "w") as f:
            f.write("".join(lines))
            f.flush()
            os.fsync(f.fileno())
        if existing:
            try:
                os.chown(tmp, existing.st_uid, existing.st_gid)
            except PermissionError:
                pass
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return missing


def sync_catalog(dry_run: bool) -> list[str]:
    conf = load_service_config("auth-api")  # merges cloudx.conf and auth-api.conf, and fills os.environ for auth.app.config
    missing = [k for k in ("auth_secret_key", "auth_admin_password") if not conf.get(k)]
    if missing:
        sys.exit(f"cannot sync the catalog: {', '.join(missing)} not set in the conf or the environment")
    sys.path.insert(0, str(migrate.services_dir()))
    from auth.app.catalog_sync import sync_catalog as sync
    from auth.app.db import SessionLocal

    with SessionLocal() as db:
        return sync(db, conf, dry_run=dry_run)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="cloudx-manage", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    groups = ap.add_subparsers(dest="group", required=True)

    db = groups.add_parser("db", help="database commands").add_subparsers(dest="action", required=True)
    sync = db.add_parser("sync", help="apply migrations to head")
    sync.add_argument("services", nargs="*", help="services to migrate (default: all)")

    conf = groups.add_parser("conf", help="configuration commands").add_subparsers(dest="action", required=True)
    init = conf.add_parser("init", help="create cloudx.conf and generate missing secrets")
    init.add_argument("--path", default=CONF_PATH)
    init.add_argument("--sample", default=SAMPLE_PATH)

    catalog = groups.add_parser("catalog", help="service catalog commands").add_subparsers(dest="action", required=True)
    catalog_sync = catalog.add_parser("sync", help="register the conf's service URLs in the auth catalog")
    catalog_sync.add_argument("--dry-run", action="store_true", help="print the changes without writing them")

    pol = groups.add_parser("policy", help="policy file commands").add_subparsers(dest="action", required=True)
    pol_check = pol.add_parser("check", help="validate a policy file (exit 1 when it has problems)")
    pol_check.add_argument("file", nargs="?", help="the file to check (default: the configured policy file)")
    pol.add_parser("defaults", help="print the built-in policy as a commented YAML file")

    fer = groups.add_parser("fernet", help="Fernet token keys (token_format = fernet)").add_subparsers(dest="action", required=True)
    for name, text in (("setup", "create the key repository (staged key 0, primary key 1); existing keys are kept"),
                       ("rotate", "staged key -> primary, new staged key, oldest keys removed beyond --max-active")):
        sp = fer.add_parser(name, help=text)
        sp.add_argument("--repository", default=None, help="key directory (default: [auth] fernet_key_repository or /etc/cloudx/fernet-keys)")
        if name == "rotate":
            sp.add_argument("--max-active", type=int, default=3, help="keys kept, the staged key included (at least 3)")

    tls = groups.add_parser("tls", help="internal TLS: CA, node certificates").add_subparsers(dest="action", required=True)
    tls_ca = tls.add_parser("init-ca", help="create the internal CA (keep ca.key off the nodes)")
    tls_ca.add_argument("--dir", required=True)
    tls_ca.add_argument("--days", type=int, default=3650)
    tls_ca.add_argument("--force", action="store_true")
    tls_issue = tls.add_parser("issue", help="issue a server certificate for a node")
    tls_issue.add_argument("--dir", required=True, help="the directory that holds ca.crt and ca.key")
    tls_issue.add_argument("--name", required=True, help="node name (common name and first SAN)")
    tls_issue.add_argument("--ip", action="append", default=[], help="an address clients use (repeat; include the VIP)")
    tls_issue.add_argument("--dns", action="append", default=[], help="another name clients use (repeat)")
    tls_issue.add_argument("--days", type=int, default=365)
    tls_issue.add_argument("--haproxy-pem", action="store_true", help="also write NAME.pem (certificate, CA and key in one file)")
    tls_issue.add_argument("--force", action="store_true")
    tls_issue.add_argument("--libvirt", action="store_true",
                           help="a certificate for live migration over TLS (NAME.libvirt.crt/.key, server and client, OU=libvirt)")
    tls_issue.add_argument("--signing", action="store_true",
                           help="a certificate that only signs (NAME.signing.crt/.key), for the instance identity of metadata-api")
    tls_bundle = tls.add_parser("bundle", help="write ca-bundle.pem: the system CAs plus the internal CA")
    tls_bundle.add_argument("--ca", default=TLS_DIR + "/ca.crt")
    tls_bundle.add_argument("--out", default=TLS_DIR + "/ca-bundle.pem")
    tls.add_parser("enable", help="serve TLS on this node's nginx APIs (needs node.crt and node.key in /etc/cloudx/tls)")
    tls.add_parser("disable", help="serve plain HTTP again on this node's nginx APIs")
    tls_status = tls.add_parser("status", help="show this node's certificates (exit 1 when one is close to expiry or wrong)")
    tls_status.add_argument("--dir", default=TLS_DIR)
    for server, extra in (("rabbitmq", True), ("postgres", False)):
        sp = tls.add_parser(server, help=f"TLS on this node's {server} (docs/internal-tls.md section 6)").add_subparsers(dest="server_action", required=True)
        on = sp.add_parser("enable", help="serve TLS from the node certificate (undone when the service does not accept it)")
        if extra:
            on.add_argument("--port", type=int, default=5671, help="the TLS port (default 5671)")
        sp.add_parser("disable", help="remove the TLS settings and the service's copy of the key")
    sp = tls.add_parser("libvirt", help="live migration over TLS on this compute node (docs/live-migration.md)").add_subparsers(
        dest="server_action", required=True)
    sp.add_parser("enable", help="install /etc/cloudx/tls/libvirt.crt for libvirtd (TLS on 16514) and QEMU's migration stream")
    sp.add_parser("disable", help="take the certificates and settings away again")
    tls_check = tls.add_parser("check", help="a real TLS handshake with the internal CA against a host and port (exit 1 when it fails)")
    tls_check.add_argument("--host", required=True)
    tls_check.add_argument("--port", type=int, required=True)
    tls_check.add_argument("--kind", choices=["https", "amqps", "postgres", "libvirt"], default="https")
    tls_check.add_argument("--ca", help="CA file (default: /etc/cloudx/tls/ca-bundle.pem)")

    ha = groups.add_parser("ha", help="highly available control plane").add_subparsers(dest="action", required=True)
    ha_render_cmd = ha.add_parser("render", help="write the data tier and entry point files of three controllers (nothing is run)")
    ha_render_cmd.add_argument("--inventory", required=True, help="TOML: VIP, interface, the three controllers (docs/tutorials/ha-control-plane.md)")
    ha_render_cmd.add_argument("--secrets", required=True, help="TOML: replication_password and superuser_password for Patroni")
    ha_render_cmd.add_argument("--out", required=True, help="a new directory for the files")
    ha_render_cmd.add_argument("--force", action="store_true", help="write into a directory that is not empty")

    net = groups.add_parser("networking", help="networking commands").add_subparsers(dest="action", required=True)
    spoof = net.add_parser("spoof-audit", help="packets that anti_spoofing = audit logged on this node (docs/anti-spoofing.md)")
    spoof.add_argument("--file", help="ovn-controller's log (default: /var/log/ovn/ovn-controller.log)")
    spoof.add_argument("--json", action="store_true", help="print JSON instead of a table")

    km = groups.add_parser("key-manager", help="key-manager commands").add_subparsers(dest="action", required=True)
    km.add_parser("status", help="how many secrets still use an old master key (key_manager_old_master_keys)")
    km.add_parser("rotate-master", help="write every secret again under the primary master key (docs/key-manager.md)")

    args = ap.parse_args(argv)
    if args.group == "key-manager":
        return run_key_manager(args)
    if args.group == "networking":
        return run_spoof_audit(args)
    if args.group == "ha":
        return run_ha(args)
    if args.group == "tls":
        return run_tls(args)
    if args.group == "fernet":
        return run_fernet(args)
    if (args.group, args.action) == ("db", "sync"):
        migrate.main(args.services)  # exits non-zero by itself when a migration fails
        return 0
    if (args.group, args.action) == ("conf", "init"):
        if not Path(args.path).exists() and not Path(args.sample).exists():
            sys.exit(f"cannot create {args.path}: sample {args.sample} not found")
        generated = init_conf(Path(args.path), Path(args.sample))
        print(f"{args.path}: generated {', '.join(generated)}" if generated else f"{args.path}: nothing to generate")
        return 0
    if (args.group, args.action) == ("catalog", "sync"):
        try:
            changes = sync_catalog(args.dry_run)
        except SQLAlchemyError as exc:
            sys.exit(f"cannot sync the catalog: {(str(exc.orig or exc).strip().splitlines() or [''])[0]}")
        print("\n".join(changes) if changes else "catalog already up to date")
        return 0
    if (args.group, args.action) == ("policy", "check"):
        return check_policy(args.file or policy.POLICY_FILE())
    if (args.group, args.action) == ("policy", "defaults"):
        print(policy.defaults_yaml(), end="")
        return 0
    return 2


def run_key_manager(args) -> int:
    load_service_config("key-manager-api")   # the master keys and the database of the service, from the conf files
    from .migrate import services_dir
    root = str(services_dir().parent)   # /opt/cloudx: `services.<name>.app` imports from there, as cloudx-db-migrate does
    if root not in sys.path:
        sys.path.insert(0, root)
    try:
        from services.key_manager.app import rotation
        from services.key_manager.app.db import SessionLocal
    except ModuleNotFoundError as exc:
        print(f"cloudx-manage key-manager: key-manager-api is not installed on this node ({exc.name})", file=sys.stderr)
        return 1
    with SessionLocal() as db:
        result = rotation.rotate(db) if args.action == "rotate-master" else rotation.status(db)
    if args.action == "rotate-master":
        print(f"rotated {result['rotated']} of {result['payloads']} payloads to the primary master key")
    else:
        print(f"{result['stale']} of {result['payloads']} payloads still use an old key")
    if result["unreadable"]:
        print(f"WARNING: {result['unreadable']} payloads are not opened by any key: put back the master key they were written with", file=sys.stderr)
    return 1 if result["unreadable"] else 0


def run_spoof_audit(args) -> int:
    import json

    from . import spoof_audit
    path = args.file or spoof_audit.DEFAULT_LOG
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            rows = spoof_audit.summarize(handle)
    except OSError as exc:
        print(f"cloudx-manage networking spoof-audit: cannot read {path}: {exc.strerror or exc}. "
              "The log is on the node that hosts the guest: run it on the compute node, as root (or give --file).", file=sys.stderr)
        return 1
    print(json.dumps(rows, indent=2) if args.json else spoof_audit.render(rows))
    return 0


def run_fernet(args) -> int:
    from . import fernet_tokens

    if args.repository:
        repo = Path(args.repository)
    else:
        load_service_config("auth-api")   # [auth] fernet_key_repository -> AUTH_FERNET_KEY_REPOSITORY
        repo = fernet_tokens.repository()
    try:
        done = fernet_tokens.setup(repo) if args.action == "setup" else fernet_tokens.rotate(repo, args.max_active)
    except (OSError, ValueError) as exc:
        print(f"cloudx-manage fernet {args.action}: {exc}", file=sys.stderr)
        return 1
    _give_to_service_user(repo)
    if not done:
        print(f"{repo}: keys already present")
        return 0
    print("\n".join(done))
    print(f"copy {repo} to every node that runs an API service (same files, mode 0600, owner cloudx)")
    return 0


def _give_to_service_user(repo: Path) -> None:
    """Run as root (sudo cloudx-manage): the services run as `cloudx` and must read the keys."""
    if os.geteuid() != 0:
        return
    try:
        import pwd
        pw = pwd.getpwnam("cloudx")
    except KeyError:
        return
    for p in [repo, *repo.iterdir()]:
        os.chown(p, pw.pw_uid, pw.pw_gid)


def run_ha(args) -> int:
    from . import ha_render
    try:
        inventory = ha_render.load_inventory(Path(args.inventory))
        files = ha_render.render(inventory, ha_render.load_secrets(Path(args.secrets)))
        ha_render.write(files, Path(args.out), args.force)
    except (OSError, ValueError) as exc:
        sys.exit(str(exc))
    print(f"{len(files)} files written to {args.out}; nothing else was changed. Read {args.out}/README.txt")
    return 0


def run_tls(args) -> int:
    from . import tls_pki   # cryptography is only needed here
    try:
        if args.action == "init-ca":
            tls_pki.init_ca(Path(args.dir), args.days, args.force)
            print(f"{args.dir}/ca.crt and ca.key written; copy only ca.crt to the nodes")
        elif args.action == "issue":
            for path in tls_pki.issue(Path(args.dir), args.name, args.ip, args.dns, args.days, args.haproxy_pem, args.force,
                                      libvirt=args.libvirt, signing=args.signing):
                print(f"wrote {path}")
        elif args.action == "bundle":
            tls_pki.make_bundle(Path(args.ca), Path(args.out))
            print(f"wrote {args.out}")
        elif args.action in ("enable", "disable"):
            from . import tls_switch
            print("\n".join(getattr(tls_switch, args.action)()) or f"nothing to change ({args.action}d already)")
        elif args.action in ("rabbitmq", "postgres"):
            from . import tls_servers
            if args.action == "rabbitmq":
                lines = tls_servers.rabbitmq_enable(args.port) if args.server_action == "enable" else tls_servers.rabbitmq_disable()
            else:
                lines = tls_servers.postgres_enable() if args.server_action == "enable" else tls_servers.postgres_disable()
            print("\n".join(lines) or f"nothing to change ({args.action} {args.server_action}d already)")
        elif args.action == "libvirt":
            from . import tls_servers
            lines = tls_servers.libvirt_enable() if args.server_action == "enable" else tls_servers.libvirt_disable()
            print("\n".join(lines) or f"nothing to change (libvirt TLS {args.server_action}d already)")
        elif args.action == "check":
            from . import tls_servers
            print(tls_servers.probe(args.host, args.port, args.kind, Path(args.ca) if args.ca else None))
        elif args.action == "status":
            lines, code = tls_pki.status(Path(args.dir))
            print("\n".join(lines))
            return code
    except (OSError, ValueError, RuntimeError) as exc:
        sys.exit(str(exc))
    return 0


def check_policy(path: str) -> int:
    problems = policy.check_file(path)
    changed = policy.overrides(path)
    for line in problems:
        print(line)
    if any("Permission denied" in line for line in problems):
        # /etc/cloudx is root:cloudx 750 and the policy file root:cloudx 640: a plain user cannot read either.
        print("hint: run it with sudo, or as a user in the cloudx group (the services run as cloudx and read the same file)")
    for action, rule in changed.items():
        print(f"differs from the default: {action}: {rule}")
    if not problems and not changed:
        print(f"{path}: no overrides" if os.path.exists(path) else f"{path}: not found, the defaults apply")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
