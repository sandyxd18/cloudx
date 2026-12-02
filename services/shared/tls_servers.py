"""TLS on the RabbitMQ and PostgreSQL servers (`cloudx-manage tls rabbitmq|postgres enable|disable`, `tls check`).

Each service gets its own copy of the node certificate and key (it cannot read /etc/cloudx/tls) and one drop-in file, so the undo is
removing that file. A change that the service does not accept is taken back before the command returns.
"""
import re
import shutil
import ssl
import socket
import datetime as dt
from pathlib import Path

from .proc import run as _run

TLS_DIR = Path("/etc/cloudx/tls")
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
