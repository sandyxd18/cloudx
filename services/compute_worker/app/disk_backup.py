"""Copies of a running guest's disk to a file, for snapshots of NFS volumes.

A copy can take hours and the consumer runs one handler at a time, so it runs in its own thread; block-store's worker starts it
and asks how it goes. A worker that restarts forgets its copies: their status is then `unknown`, and the snapshot fails."""
from __future__ import annotations

import logging
import threading

from . import libvirt_driver, volume_manager

log = logging.getLogger(__name__)

BACKUP_TIMEOUT = 6 * 3600
KEEP_JOBS = 200

_jobs: dict[str, dict] = {}                  # the file written -> {"state": running|done|failed, "reason"}
_domain_locks: dict[str, threading.Lock] = {}   # libvirt runs one such job per guest at a time
_lock = threading.Lock()


def start(args: dict) -> dict:
    domain, path = args["libvirt_domain_name"], args["path"]
    target = args.get("target_dev") or volume_manager._target_dev(args["volume_id"])
    if libvirt_driver.domain_state(domain) in (None, "SHUTOFF", "SUSPENDED"):
        return {"state": "not-running"}
    with _lock:
        if (_jobs.get(path) or {}).get("state") == "running":   # the message came twice
            return {"state": "running"}
        while len(_jobs) >= KEEP_JOBS:
            finished = next((p for p, job in _jobs.items() if job["state"] != "running"), None)
            if finished is None:
                break
            del _jobs[finished]
        _jobs.pop(path, None)
        _jobs[path] = {"state": "running"}
        domain_lock = _domain_locks.setdefault(domain, threading.Lock())
    threading.Thread(target=_copy, args=(domain, target, path, domain_lock), name=f"disk-backup-{domain}-{target}", daemon=True).start()
    return {"state": "running"}


def _copy(domain: str, target: str, path: str, domain_lock: threading.Lock) -> None:
    try:
        with domain_lock:
            libvirt_driver.backup_disk(domain, target, path, timeout=BACKUP_TIMEOUT)
        result = {"state": "done"}
        log.info("copied %s of %s to %s", target, domain, path)
    except Exception as exc:
        log.error("could not copy %s of %s to %s: %s", target, domain, path, exc)
        result = {"state": "failed", "reason": str(exc)}
    with _lock:
        _jobs[path] = result


def status(args: dict) -> dict:
    with _lock:
        return dict(_jobs.get(args["path"]) or {"state": "unknown"})
