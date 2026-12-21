"""TLS on the RabbitMQ and PostgreSQL servers (`cloudx-manage tls rabbitmq|postgres enable|disable`, `tls check`).

Each service gets its own copy of the node certificate and key (it cannot read /etc/cloudx/tls) and one drop-in file, so the undo is
removing that file. A change that the service does not accept is taken back before the command returns.
"""
import re
import shutil
import socket
import ssl
import time
from pathlib import Path

from .proc import run as _run

TLS_DIR = Path("/etc/cloudx/tls")
PKI_ROOT = Path("/etc/pki")
LIBVIRT_DIR = Path("/etc/libvirt")
RABBIT_DIR = Path("/etc/rabbitmq")
DROP_IN = "90-cloudx-tls.conf"
_TCP_LISTENER = re.compile(r"^\s*listeners\.tcp\.\S+\s*=\s*(\S+)\s*$", re.M)


def _chown(path: Path, owner: str) -> None:
    shutil.chown(path, user=owner, group=owner)


def _need(tls_dir: Path, *names: str) -> None:
    for name in names:
        if not (tls_dir / name).exists():
            raise FileNotFoundError(f"{tls_dir / name} is missing: copy this node's certificate and key there first")


def _copy(src: Path, dst: Path, mode: int, owner: str, chown) -> None:
    dst.write_bytes(src.read_bytes())
    dst.chmod(mode)
    chown(dst, owner)


def _rabbit_listeners(rabbit_dir: Path, port: int) -> list[str]:
    conf = rabbit_dir / "rabbitmq.conf"
    plain = _TCP_LISTENER.findall(conf.read_text()) if conf.exists() else []
    if not plain:
        return [f"listeners.ssl.default = {port}"]
    lines = []
    for i, value in enumerate(plain, 1):
        address = value.rpartition(":")[0]   # a bare port has no address: listen on every address
        lines.append(f"listeners.ssl.{i} = {address}:{port}" if address else f"listeners.ssl.{i} = {port}")
    return lines


def rabbitmq_enable(port: int = 5671, tls_dir: Path | None = None, rabbit_dir: Path | None = None, run=None, chown=None) -> list[str]:
    tls_dir, rabbit_dir, run, chown = Path(tls_dir or TLS_DIR), Path(rabbit_dir or RABBIT_DIR), run or _run, chown or _chown
    _need(tls_dir, "ca.crt", "node.crt", "node.key")
    mine = rabbit_dir / "tls"
    drop_in = rabbit_dir / "conf.d" / DROP_IN
    conf = "\n".join([
        *_rabbit_listeners(rabbit_dir, port),
        f"ssl_options.cacertfile = {mine}/ca.crt",
        f"ssl_options.certfile = {mine}/server.crt",
        f"ssl_options.keyfile = {mine}/server.key",
        "ssl_options.verify = verify_none",
        "ssl_options.fail_if_no_peer_cert = false",
        "ssl_options.versions.1 = tlsv1.3",
        "ssl_options.versions.2 = tlsv1.2",
    ]) + "\n"
    same_files = all((mine / dst).exists() and (mine / dst).read_bytes() == (tls_dir / src).read_bytes()
                     for src, dst in (("ca.crt", "ca.crt"), ("node.crt", "server.crt"), ("node.key", "server.key")))
    if drop_in.exists() and drop_in.read_text() == conf and same_files:
        return []
    mine.mkdir(parents=True, exist_ok=True)
    mine.chmod(0o750)
    chown(mine, "rabbitmq")
    _copy(tls_dir / "ca.crt", mine / "ca.crt", 0o644, "rabbitmq", chown)
    _copy(tls_dir / "node.crt", mine / "server.crt", 0o644, "rabbitmq", chown)
    _copy(tls_dir / "node.key", mine / "server.key", 0o600, "rabbitmq", chown)
    drop_in.parent.mkdir(parents=True, exist_ok=True)
    drop_in.write_text(conf)
    run(["systemctl", "restart", "rabbitmq-server"])   # listeners are only read at start
    check = run(["rabbitmq-diagnostics", "-q", "check_port_listener", str(port)], check=False)
    if check.returncode != 0:
        drop_in.unlink()
        shutil.rmtree(mine, ignore_errors=True)
        run(["systemctl", "restart", "rabbitmq-server"], check=False)
        raise RuntimeError(f"the broker does not listen on {port} with the new settings; they were removed and the broker restarted:\n"
                           + (check.stderr or check.stdout or "").strip())
    return [f"rabbitmq: TLS on port {port} ({drop_in})", "the plain listener is still open: close it after the clients moved"]


def rabbitmq_disable(rabbit_dir: Path | None = None, run=None) -> list[str]:
    rabbit_dir, run = Path(rabbit_dir or RABBIT_DIR), run or _run
    drop_in, mine = rabbit_dir / "conf.d" / DROP_IN, rabbit_dir / "tls"
    if not drop_in.exists() and not mine.exists():
        return []
    drop_in.unlink(missing_ok=True)
    shutil.rmtree(mine, ignore_errors=True)
    run(["systemctl", "restart", "rabbitmq-server"])
    return ["rabbitmq: TLS settings removed, broker restarted"]


PG_CONF_ROOT = Path("/etc/postgresql")
PG_TLS_DIR = Path("/etc/postgresql-common/cloudx-tls")
PATRONI_CFG = Path("/etc/patroni/config.yml")
_PATRONI = f"sudo -u postgres patronictl -c {PATRONI_CFG} edit-config"


def _pg_clusters(run) -> list[tuple[str, str, str, str]]:
    """(version, name, port, status) of every Debian cluster."""
    out = run(["pg_lsclusters", "--no-header"], check=False).stdout or ""
    return [(f[0], f[1], f[2], f[3]) for f in (line.split() for line in out.splitlines()) if len(f) >= 4]


def _pg_ssl_on(run, port: str) -> bool:
    out = run(["runuser", "-u", "postgres", "--", "psql", "-p", port, "-Atc", "show ssl"], check=False)
    return out.returncode == 0 and (out.stdout or "").strip() == "on"


def postgres_enable(tls_dir: Path | None = None, conf_root: Path | None = None, mine: Path | None = None,
                    patroni_cfg: Path | None = None, run=None, chown=None) -> list[str]:
    tls_dir, conf_root, mine = Path(tls_dir or TLS_DIR), Path(conf_root or PG_CONF_ROOT), Path(mine or PG_TLS_DIR)
    patroni_cfg, run, chown = Path(patroni_cfg or PATRONI_CFG), run or _run, chown or _chown
    _need(tls_dir, "node.crt", "node.key")
    params = {"ssl": "on", "ssl_cert_file": f"{mine}/server.crt", "ssl_key_file": f"{mine}/server.key", "ssl_min_protocol_version": "TLSv1.2"}
    clusters = [] if patroni_cfg.exists() else _pg_clusters(run)
    if not patroni_cfg.exists() and not clusters:
        raise RuntimeError("no PostgreSQL cluster found (pg_lsclusters lists none)")
    mine.mkdir(parents=True, exist_ok=True)
    mine.chmod(0o750)
    chown(mine, "postgres")
    _copy(tls_dir / "node.crt", mine / "server.crt", 0o644, "postgres", chown)
    _copy(tls_dir / "node.key", mine / "server.key", 0o600, "postgres", chown)
    if patroni_cfg.exists():   # the settings belong to the whole cluster (they live in etcd): print, never apply
        sets = " ".join(f"-s postgresql.parameters.{k}={v}" for k, v in params.items())
        return [f"postgresql: files copied to {mine} on this node",
                "Patroni owns the settings. When every node has its files, run this once, on any node:",
                f"  {_PATRONI} {sets}",
                "Patroni reloads the nodes; to refuse plain connections add `hostssl` lines to postgresql.pg_hba the same way."]
    conf = "".join(f"{k} = {v if v in ('on',) else repr(v)}\n" for k, v in params.items())
    lines = []
    for version, name, port, status in clusters:
        if status != "online":
            lines.append(f"skipped: cluster {version}/{name} is {status}")
            continue
        drop_in = conf_root / version / name / "conf.d" / DROP_IN
        drop_in.parent.mkdir(parents=True, exist_ok=True)
        before = drop_in.read_text() if drop_in.exists() else None
        if before == conf and _pg_ssl_on(run, port):
            continue
        drop_in.write_text(conf)
        run(["pg_ctlcluster", version, name, "reload"])
        if not _pg_ssl_on(run, port):
            drop_in.unlink()
            run(["pg_ctlcluster", version, name, "reload"], check=False)
            raise RuntimeError(f"cluster {version}/{name} does not report ssl on after the reload; the drop-in was removed and the cluster reloaded")
        lines.append(f"postgresql {version}/{name}: TLS on port {port} ({drop_in})")
    return lines


def postgres_disable(conf_root: Path | None = None, mine: Path | None = None, patroni_cfg: Path | None = None, run=None) -> list[str]:
    conf_root, mine, patroni_cfg, run = Path(conf_root or PG_CONF_ROOT), Path(mine or PG_TLS_DIR), Path(patroni_cfg or PATRONI_CFG), run or _run
    if patroni_cfg.exists():   # the cluster still points at the files: they stay until Patroni lets go of them
        return ["Patroni owns the settings. Run this once, on any node:", f"  {_PATRONI} -s postgresql.parameters.ssl=off",
                f"The copies in {mine} stay; remove them by hand afterwards."] if mine.exists() else []
    lines = []
    for version, name, port, status in _pg_clusters(run):
        drop_in = conf_root / version / name / "conf.d" / DROP_IN
        if drop_in.exists():
            drop_in.unlink()
            run(["pg_ctlcluster", version, name, "reload"])
            lines.append(f"postgresql {version}/{name}: TLS settings removed, cluster reloaded")
    if mine.exists():
        shutil.rmtree(mine)
    return lines


_SSL_REQUEST = (8).to_bytes(4, "big") + (80877103).to_bytes(4, "big")   # PostgreSQL asks for TLS before any handshake


def probe(host: str, port: int, kind: str = "https", ca: Path | None = None, timeout: float = 5.0) -> str:
    """A real handshake with the internal CA. Returns one line (protocol, certificate name, days left); RuntimeError says what failed.
    `libvirt`: libvirtd's TLS listener, which wants a client certificate: this node's own (tls libvirt enable)."""
    if kind == "libvirt":
        ca = ca or PKI_ROOT / "CA" / "cacert.pem"
    ca = ca or (TLS_DIR / "ca-bundle.pem" if (TLS_DIR / "ca-bundle.pem").exists() else None)
    ctx = ssl.create_default_context(cafile=str(ca) if ca else None)
    if kind == "libvirt":
        ctx.load_cert_chain(str(PKI_ROOT / "libvirt" / "clientcert.pem"), str(PKI_ROOT / "libvirt" / "private" / "clientkey.pem"))
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            if kind == "postgres":
                sock.sendall(_SSL_REQUEST)
                if sock.recv(1) != b"S":
                    raise RuntimeError(f"{host}:{port} does not offer TLS (PostgreSQL answered no to the SSL request)")
            with ctx.wrap_socket(sock, server_hostname=host) as tls:
                cert = tls.getpeercert()
                left = int((ssl.cert_time_to_seconds(cert["notAfter"]) - time.time()) // 86400)
                subject = ",".join(f"CN={v}" for rdn in cert["subject"] for k, v in rdn if k == "commonName")
                return f"{host}:{port}: {tls.version()}, {subject}, name matches, expires in {left} days"
    except ssl.SSLCertVerificationError as exc:
        raise RuntimeError(f"{host}:{port}: certificate verification failed: {exc.verify_message}") from None
    except (ssl.SSLError, OSError) as exc:
        raise RuntimeError(f"{host}:{port}: {exc}") from None


# ── libvirt: live migration over TLS ──

LIBVIRT_BEGIN, LIBVIRT_END = "# cloudx-tls begin (cloudx-manage tls libvirt)", "# cloudx-tls end"
LIBVIRT_STATE = "cloudx-tls-files"   # in /etc/libvirt: the files enable wrote, so disable removes only those
ORIGINAL = ".cloudx-orig"
MADE_DIR = "dir:"   # a state entry for a folder enable made (disable removes it when it is empty)
# libvirtd lets in only certificates of the CloudX CA made with `tls issue --libvirt`. It compares the subject's fields
# in the certificate's own order (`virt-pki-query-dn` on libvirt 10.0: O=CloudX,OU=libvirt,CN=comp01), and the
# wildcard stays last, so a common name with an escaped comma cannot make up the unit.
LIBVIRT_ALLOWED_DN = "O=CloudX,OU=libvirt,CN=*"


def _libvirt_files(pki: Path) -> list[tuple[str, Path, int, tuple[str, str] | None]]:
    """(source in /etc/cloudx/tls, target, mode, owner) of every file libvirtd and QEMU read."""
    return [
        ("ca.crt", pki / "CA" / "cacert.pem", 0o644, None),
        ("libvirt.crt", pki / "libvirt" / "servercert.pem", 0o644, None),
        ("libvirt.crt", pki / "libvirt" / "clientcert.pem", 0o644, None),
        ("libvirt.key", pki / "libvirt" / "private" / "serverkey.pem", 0o600, None),
        ("libvirt.key", pki / "libvirt" / "private" / "clientkey.pem", 0o600, None),
        ("ca.crt", pki / "qemu" / "ca-cert.pem", 0o644, None),
        ("libvirt.crt", pki / "qemu" / "server-cert.pem", 0o644, None),
        ("libvirt.crt", pki / "qemu" / "client-cert.pem", 0o644, None),
        # QEMU runs as libvirt-qemu:kvm and reads the keys itself
        ("libvirt.key", pki / "qemu" / "server-key.pem", 0o640, ("root", "kvm")),
        ("libvirt.key", pki / "qemu" / "client-key.pem", 0o640, ("root", "kvm")),
    ]


def _libvirt_blocks(pki: Path) -> dict[str, list[str]]:
    return {
        "libvirtd.conf": [f'tls_allowed_dn_list = ["{LIBVIRT_ALLOWED_DN}"]'],
        "qemu.conf": [f'migrate_tls_x509_cert_dir = "{pki / "qemu"}"', "migrate_tls_x509_verify = 1"],
    }


def _without_block(text: str) -> str:
    start = text.find(LIBVIRT_BEGIN)
    if start < 0:
        return text
    end = text.find(LIBVIRT_END, start)
    end = len(text) if end < 0 else end + len(LIBVIRT_END)
    if text[end:end + 1] == "\n":
        end += 1
    return text[:start] + text[end:]


def _with_block(text: str, lines: list[str]) -> str:
    text = _without_block(text)
    return text + ("" if not text or text.endswith("\n") else "\n") + "\n".join([LIBVIRT_BEGIN, *lines, LIBVIRT_END]) + "\n"


def _undo_libvirt(pki: Path, etc: Path) -> list[str]:
    """Remove the files enable wrote (putting back what was there before) and the settings blocks."""
    lines = []
    state = etc / LIBVIRT_STATE
    names = state.read_text().split() if state.exists() else []
    for name in names:
        if name.startswith(MADE_DIR):
            continue
        path = Path(name)
        path.unlink(missing_ok=True)
        backup = path.with_name(path.name + ORIGINAL)
        if backup.exists():
            backup.rename(path)
            lines.append(f"restored {path}")
        else:
            lines.append(f"removed {path}")
    # the folders enable made, deepest first, when nothing else was put in them
    for folder in sorted((Path(n[len(MADE_DIR):]) for n in names if n.startswith(MADE_DIR)), key=lambda p: len(p.parts), reverse=True):
        try:
            folder.rmdir()
        except OSError:
            pass
    state.unlink(missing_ok=True)
    for conf in _libvirt_blocks(pki):
        path = etc / conf
        if path.exists() and LIBVIRT_BEGIN in path.read_text():
            path.write_text(_without_block(path.read_text()))
            lines.append(f"removed the CloudX TLS settings from {path}")
    return lines


def _listens(run, port: int) -> bool:
    out = run(["ss", "-Hltn", f"sport = :{port}"], check=False)
    return bool(out.stdout.strip())


def libvirt_enable(tls_dir: Path | None = None, pki_root: Path | None = None, libvirt_dir: Path | None = None,
                   run=None, chown=None) -> list[str]:
    """Install this node's libvirt certificate (/etc/cloudx/tls/libvirt.crt and .key, from `tls issue --libvirt`) for
    libvirtd and QEMU, let libvirtd listen with TLS on 16514, and make QEMU verify the peer of a migration stream.
    Nothing changes when all is in place already. When the listener does not come up, all of it is taken back."""
    tls_dir, pki, etc = Path(tls_dir or TLS_DIR), Path(pki_root or PKI_ROOT), Path(libvirt_dir or LIBVIRT_DIR)
    run = run or _run
    chown = chown or (lambda path, user, group: shutil.chown(path, user=user, group=group))
    _need(tls_dir, "ca.crt", "libvirt.crt", "libvirt.key")
    state = etc / LIBVIRT_STATE
    ours = set(state.read_text().split()) if state.exists() else set()
    files = _libvirt_files(pki)
    blocks = _libvirt_blocks(pki)
    same_files = all(str(t) in ours and t.exists() and t.read_bytes() == (tls_dir / src).read_bytes() for src, t, _m, _o in files)
    same_conf = all((etc / conf).exists() and (etc / conf).read_text() == _with_block((etc / conf).read_text(), lines)
                    for conf, lines in blocks.items())
    if same_files and same_conf:
        return []
    lines = []
    for src, target, mode, owner in files:
        ours.update(MADE_DIR + str(d) for d in (target.parent, *target.parent.parents) if d.is_relative_to(pki) and not d.exists())
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists() and str(target) not in ours:
            target.rename(target.with_name(target.name + ORIGINAL))   # disable puts it back
            lines.append(f"kept the old {target} as {target.name}{ORIGINAL}")
        target.write_bytes((tls_dir / src).read_bytes())
        target.chmod(mode)
        if owner:
            chown(target, *owner)
        ours.add(str(target))
        state.write_text("\n".join(sorted(ours)) + "\n")
        lines.append(f"wrote {target}")
    for conf, conf_lines in blocks.items():
        path = etc / conf
        path.write_text(_with_block(path.read_text() if path.exists() else "", conf_lines))
        lines.append(f"set {', '.join(line.split(' =')[0] for line in conf_lines)} in {path}")
    # socket activation (Ubuntu 24.04): the TLS socket hands its fd to libvirtd when libvirtd starts
    run(["systemctl", "enable", "libvirtd-tls.socket"])
    run(["systemctl", "stop", "libvirtd.service"])   # running guests keep running; libvirtd reconnects to them
    run(["systemctl", "start", "libvirtd-tls.socket"])
    run(["systemctl", "start", "libvirtd.service"])
    if not _listens(run, 16514):
        _undo_libvirt(pki, etc)
        run(["systemctl", "disable", "--now", "libvirtd-tls.socket"], check=False)
        run(["systemctl", "restart", "libvirtd.service"], check=False)
        raise RuntimeError("libvirtd does not listen on 16514 after the change; it was taken back (see journalctl -u libvirtd)")
    lines.append("libvirtd listens with TLS on 16514")
    return lines


def libvirt_disable(pki_root: Path | None = None, libvirt_dir: Path | None = None, run=None) -> list[str]:
    """Undo libvirt_enable: the files (old ones put back), the settings, the TLS socket."""
    pki, etc = Path(pki_root or PKI_ROOT), Path(libvirt_dir or LIBVIRT_DIR)
    run = run or _run
    lines = _undo_libvirt(pki, etc)
    if not lines:
        return []
    run(["systemctl", "disable", "--now", "libvirtd-tls.socket"], check=False)
    run(["systemctl", "restart", "libvirtd.service"])
    return lines + ["libvirtd no longer listens with TLS"]
