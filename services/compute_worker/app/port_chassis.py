"""OVN multi-chassis binding of a server's ports during a live migration, through networking-api: both chassis carry
the port while the guest moves, and OVN lets the target's copy pass traffic once the guest announces itself there."""
import logging

import requests

from shared.internal import internal_headers

log = logging.getLogger("compute-worker")

TIMEOUT = 10


def _url(base: str, port_id: str) -> str:
    return f"{base.rstrip('/')}/internal/ports/{port_id}/migration"


def start(base: str, port_ids: list[str], chassis: list[str]) -> str | None:
    """Bind every port on both chassis (source first). None when all were set, else what failed; the caller then
    takes the options away again with end() (a port set before the failure keeps them until then)."""
    for port_id in port_ids:
        try:
            resp = requests.put(_url(base, port_id), json={"chassis": list(chassis)}, headers=internal_headers(), timeout=TIMEOUT)
        except Exception as exc:
            return f"port {port_id}: {exc}"
        if resp.status_code >= 400:
            return f"port {port_id}: networking-api answered {resp.status_code}: {resp.text[:200]}"
    return None


def end(base: str, port_ids: list[str]) -> list[str]:
    """Take the multi-chassis options from every port. Tries all of them; returns what failed (a port that is gone
    counts as done)."""
    failures = []
    for port_id in port_ids:
        try:
            resp = requests.delete(_url(base, port_id), headers=internal_headers(), timeout=TIMEOUT)
        except Exception as exc:
            failures.append(f"port {port_id}: {exc}")
            continue
        if resp.status_code >= 400 and resp.status_code != 404:
            failures.append(f"port {port_id}: networking-api answered {resp.status_code}: {resp.text[:200]}")
    if failures:
        log.warning("could not take the multi-chassis options from %s", "; ".join(failures))
    return failures
