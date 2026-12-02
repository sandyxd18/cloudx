"""Switch a node's nginx APIs between plain HTTP and TLS (`cloudx-manage tls enable|disable`).

Each nginx-fronted API has one include, /etc/cloudx/tls/listen/<unit>.inc, that holds its `listen` line (the package snippet includes
it). Switching rewrites those includes, asks nginx to test the result and only then reloads; a failed test puts every include back.
"""
import re
from pathlib import Path

from .proc import run as _run

TLS_DIR = Path("/etc/cloudx/tls")
NGINX_CONF_DIR = Path("/etc/nginx/conf.d")
DIRECT_UNITS = ["cloudx-dashboard.service", "cloudx-object-store-api.service"]   # no nginx in front: they serve the certificate themselves
_LISTEN = re.compile(r"^\s*listen\s+((?:[\w.\[\]:-]+:)?\d+)\s*(?:ssl)?\s*;", re.M)   # `8002`, `172.20.0.171:8002` or `[::1]:8002`


def _plain(port: str, tls_dir: Path) -> str:
    return f"listen {port};\n"


def _tls(port: str, tls_dir: Path) -> str:
    return (f"listen {port} ssl;\nssl_certificate {tls_dir}/node.crt;\nssl_certificate_key {tls_dir}/node.key;\n"
            "ssl_protocols TLSv1.2 TLSv1.3;\n")


def _switch(render, tls_dir: Path | None, conf_dir: Path | None, run, marker: bool) -> list[str]:
    tls_dir, conf_dir, run = Path(tls_dir or TLS_DIR), Path(conf_dir or NGINX_CONF_DIR), run or _run
    if marker:
        for name in ("node.crt", "node.key"):
            if not (tls_dir / name).exists():
                raise FileNotFoundError(f"{tls_dir / name} is missing: copy this node's certificate and key there first")
    changed: dict[Path, str] = {}
    lines = []
    for inc in sorted((tls_dir / "listen").glob("*.inc")):
        old = inc.read_text()
        found = _LISTEN.search(old)
        if not found:
            lines.append(f"skipped: {inc} (no listen line)")
            continue
        new = render(found.group(1), tls_dir)
        if new != old:
            changed[inc] = old
            inc.write_text(new)
            lines.append(f"{inc.name}: {'tls' if marker else 'plain'}")
    if conf_dir.exists():
        for snippet in sorted(conf_dir.glob("cloudx-*.conf")):
            name = snippet.stem.removeprefix("cloudx-")
            if f"/listen/{name}.inc;" not in snippet.read_text():
                lines.append(f"skipped: {snippet} (old snippet without the listen include; reinstall the package)")
    if changed:
        test = run(["nginx", "-t"], check=False)
        if test.returncode != 0:
            for inc, old in changed.items():
                inc.write_text(old)
            raise RuntimeError("nginx -t refused the new listen lines, nothing was changed:\n" + (test.stderr or test.stdout or "").strip())
        run(["systemctl", "reload", "nginx"])   # raises CommandError when it fails
    was_on = (tls_dir / "enabled").exists()
    if marker:
        (tls_dir / "enabled").write_text("")
    else:
        (tls_dir / "enabled").unlink(missing_ok=True)
    if was_on != marker:   # the direct services read the marker when they start
        run(["systemctl", "try-restart", *DIRECT_UNITS], check=False)
    return lines


def enable(tls_dir: Path | None = None, conf_dir: Path | None = None, run=None) -> list[str]:
    return _switch(_tls, tls_dir, conf_dir, run, marker=True)


def disable(tls_dir: Path | None = None, conf_dir: Path | None = None, run=None) -> list[str]:
    return _switch(_plain, tls_dir, conf_dir, run, marker=False)
