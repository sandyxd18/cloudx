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
    """Start the copy of one disk (`target_dev` or `volume_id`, and `path`) or of several (`disks`, a list of those), all
    in one job: the copies are of one moment, the moment the job begins (status says `begun` from then on)."""
    domain = args["libvirt_domain_name"]
    disks = [(d.get("target_dev") or volume_manager._target_dev(d["volume_id"]), d["path"]) for d in (args.get("disks") or [args])]
    if libvirt_driver.domain_state(domain) in (None, "SHUTOFF", "SUSPENDED"):
        return {"state": "not-running"}
    paths = [path for _, path in disks]
    with _lock:
        if any((_jobs.get(p) or {}).get("state") == "running" for p in paths):   # the message came twice
            return {"state": "running"}
        while len(_jobs) + len(paths) > KEEP_JOBS:
            finished = next((p for p, job in _jobs.items() if job["state"] != "running"), None)
            if finished is None:
                break
            del _jobs[finished]
        job = {"state": "running", "begun": False}   # one dict for all the paths of the job
        for p in paths:
            _jobs[p] = job
        domain_lock = _domain_locks.setdefault(domain, threading.Lock())
    threading.Thread(target=_copy, args=(domain, disks, job, domain_lock),
                     name=f"disk-backup-{domain}-{'-'.join(t for t, _ in disks)}", daemon=True).start()
    return {"state": "running"}


def _copy(domain: str, disks: list[tuple[str, str]], job: dict, domain_lock: threading.Lock) -> None:
    def begun():
        with _lock:
            job["begun"] = True

    try:
        with domain_lock:
            libvirt_driver.backup_disks(domain, disks, timeout=BACKUP_TIMEOUT, begun=begun)
        result = {"state": "done"}
        log.info("copied %s of %s", ", ".join(f"{t} to {p}" for t, p in disks), domain)
    except Exception as exc:
        log.error("could not copy %s of %s: %s", ", ".join(t for t, _ in disks), domain, exc)
        result = {"state": "failed", "reason": str(exc)}
    with _lock:
        job.clear()
        job.update(result)


def status(args: dict) -> dict:
    with _lock:
        return dict(_jobs.get(args["path"]) or {"state": "unknown"})
