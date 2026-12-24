"""file-store-worker: serves the NFS shares of this node.

Per share network it keeps (network.py):
  netns qfs-<id>   holding an OVS internal port on br-int whose iface-id is the share network's OVN port, so the port IP
                   (the mount target) answers from inside the namespace and OVN ACLs see the real client address;
  ganesha.nfsd     NFSv4 only, no rpcbind, bound to that IP, config rendered by shared.ganesha_cfg.
Per share: a disk with ext4 (disks.py), mounted under the mount root and exported at its UUID.
It polls file-store-api (/internal/fs-agent/<host>) and reconciles idempotently: what plan.py says that a share needs.
ponytail: poll every 5s; one ganesha per share network; a failed config keeps the previous one running.
"""
from __future__ import annotations

from shared.config import load_service_config

load_service_config("file-store-worker")

import logging
import os
import time
from concurrent.futures import Future, ThreadPoolExecutor, wait

import requests
from shared import catalog
from shared.internal import internal_headers

from . import disks, network
from .disks import Damaged, Refused
from .plan import GB, plan, pool_mb, why

log = logging.getLogger("file-store-worker")
HOST = os.getenv("FILE_STORE_HOST") or os.getenv("NODE_NAME", "")
INTERVAL = int(os.getenv("FILE_STORE_WORKER_INTERVAL", "5"))
USAGE_EVERY = 60   # seconds
PATIENCE = 3.0     # seconds a round waits for work on a share; what takes longer goes on beside the rounds
OFFLINE = ("delete", "revert", "shrink")

_workers = ThreadPoolExecutor(max_workers=4)
_jobs: dict[str, Future] = {}
_usage: dict[str, tuple[float, int]] = {}   # share id -> when it was last measured, and what was said


class Busy(Exception):
    """The work on a share goes on."""


def finish(sid: str, patience: float = 0) -> None:
    """The end of the work on a share, or Busy; its failure is raised here."""
    f = _jobs[sid]
    wait([f], timeout=patience)
    if not f.done():
        raise Busy
    _jobs.pop(sid).result()


def beside(sid: str, fn, *args) -> None:
    """Copies and file system checks may take long, and the other shares do not wait for them.
    ponytail: they are not called off, so a share deleted meanwhile goes when they end."""
    _jobs[sid] = _workers.submit(fn, *args)
    finish(sid, PATIENCE)


class Report:
    """What the API is told: only what is new to it."""
    def __init__(self):
        self.body: dict[str, dict] = {"share_networks": {}, "shares": {}, "snapshots": {}}

    def say(self, kind: str, row: dict, status: str, reason: str | None = None, **more) -> None:
        if status != row["status"] or (reason and reason != row.get("status_reason")):
            self.body[kind][row["id"]] = {"was": row["status"], "status": status, "status_reason": reason, **more}

    def used(self, s: dict) -> None:
        at, said = _usage.get(s["id"], (-USAGE_EVERY, -1))
        if time.monotonic() - at >= USAGE_EVERY:
            now = disks.used_bytes(s["id"])
            _usage[s["id"]] = (time.monotonic(), now)
            if now != said:
                self.body["shares"].setdefault(s["id"], {})["used_bytes"] = now


def work(s: dict, snaps: list[dict], have: dict) -> str | None:
    """Bring the disk of a share to what is wanted. Returns "deleted", or None when it can be served."""
    sid, room = s["id"], pool_mb(s["size_gb"], snaps)
    if sid in _jobs:
        finish(sid)
        have = disks.have()
    if disks.settle(sid, have):
        have = disks.have()
    act = plan(s, have.get(f"fs-{sid}"))
    if act:
        log.info("share %s: %s", sid, act)
    if act == "delete":
        disks.remove(sid)
        _usage.pop(sid, None)
        return "deleted"
    if act == "gone":
        raise RuntimeError(f"disk of share {sid} is not in {disks.VG}")
    if act == "create":
        beside(sid, disks.create, s)
    elif act == "extend":
        beside(sid, disks.extend, sid, s["size_gb"], room)   # in use meanwhile
    elif act in OFFLINE:
        disks.umount(sid)
        beside(sid, disks.shrink, sid, s["size_gb"]) if act == "shrink" else beside(sid, disks.revert, sid, s["revert_to"], s["task"], room)
    return None


def serve_snapshots(shares: list[dict], snaps: list[dict], have: dict, report: Report) -> None:
    for x in snaps:
        there, of = f"fss-{x['id']}" in have, next(s for s in shares if s["id"] == x["share_id"])
        try:
            if x["status"] == "deleting":
                disks.drop(f"fss-{x['id']}", have)
                report.say("snapshots", x, "deleted")
            elif x["status"] == "creating":
                if not there:
                    disks.snapshot(of["id"], x["id"], pool_mb(of["size_gb"], [y for y in snaps if y["share_id"] == of["id"]]))
                report.say("snapshots", x, "available")
            elif not there and x["status"] == "available":
                report.say("snapshots", x, "error", "its disk is not on the storage node")
        except Exception as exc:  # best-effort: the others go on
            log.error("snapshot %s of share %s: %s", x["id"], of["id"], exc)
            if x["status"] == "creating":   # not tried again: it would be of another moment than the one that was asked for
                report.say("snapshots", x, "error", why(exc).replace(", and it is tried again", ""))


def reconcile_network(n: dict, shares: list[dict], snaps: list[dict], have: dict, report: Report) -> None:
    if n["status"] == "deleting":
        if not shares:
            network.stop(n["id"])
            report.say("share_networks", n, "deleted")
        return
    network.ensure_netns(n)
    serve_snapshots(shares, snaps, have, report)
    away = {s["id"] for s in shares if s["id"] in _jobs or plan(s, have.get(f"fs-{s['id']}")) in OFFLINE}
    if any(disks.options(sid) for sid in away):   # ganesha has to let go of them first
        network.hold(n, [s for s in shares if s["id"] in away and s["status"] != "deleting"])
        network.apply_ganesha(n, [s for s in shares if s["id"] not in away and disks.options(s["id"])])
    failed: dict[str, str] = {}
    kept: dict[str, str] = {}
    busy, serving, held = set(), [], []
    for s in shares:
        sid = s["id"]
        try:
            if work(s, [x for x in snaps if x["share_id"] == sid], have) == "deleted":
                report.say("shares", s, "deleted")
                continue
        except Busy:
            if s["status"] != "deleting" and disks.options(sid):
                serving.append(s)   # it grows while it is in use
                busy.add(sid)
            elif s["status"] in ("shrinking", "reverting"):
                held.append(s)
            continue
        except Refused as exc:
            log.warning("share %s: %s", sid, exc)
            kept[sid] = str(exc)
        except Damaged as exc:
            log.error("share %s: %s", sid, exc)
            report.say("shares", s, "error", str(exc))
            continue
        except Exception as exc:  # best-effort: one broken share must not stop the others
            log.error("share %s: %s", sid, exc)
            failed[sid] = "its disk is not on the storage node" if "is not in" in str(exc) else why(exc)
        try:   # what mounts is served, also a share that could not be changed
            if s["status"] != "deleting" and f"fs-{sid}" in disks.have():
                disks.mount(sid)
                serving.append(s)
        except Exception as exc:  # best-effort: the others keep being served, with the rules their owners want now
            log.error("share %s: %s", sid, exc)
            failed.setdefault(sid, "its disk does not mount; it is tried again")
    for s in shares:
        if s["id"] in failed and s["status"] != "deleting":
            report.say("shares", s, "error", failed[s["id"]])
    bad = network.apply_ganesha(n, serving)
    network.hold(n, held)
    for s in serving:
        sid = s["id"]
        if sid in bad:
            report.say("shares", s, "error", "the NFS server refuses to export it; it is asked again")
        elif sid in failed or sid in busy:
            continue
        elif sid in kept:
            report.say("shares", s, "available", kept[sid], size_gb=disks.have()[f"fs-{sid}"]["mb"] // GB)
        else:
            report.say("shares", s, "available")
            report.used(s)
    report.say("share_networks", n, "active")


def tick() -> None:
    api = catalog.url("file-store").rstrip("/")
    r = requests.get(f"{api}/internal/fs-agent/{HOST}", headers=internal_headers(), timeout=10)
    r.raise_for_status()
    state = r.json()
    if "snapshots" not in state:
        raise RuntimeError("file-store-api is older than this worker")
    have = disks.have()   # when this fails nothing is changed: "no disks" would take every export away
    report = Report()
    for n in state["share_networks"]:
        mine = [s for s in state["shares"] if s["share_network_id"] == n["id"]]
        ids = {s["id"] for s in mine}
        try:
            reconcile_network(n, mine, [x for x in state["snapshots"] if x["share_id"] in ids], have, report)
        except Exception as exc:  # best-effort: one broken share network must not stop the others
            log.error("share network %s: %s", n["id"], exc)
            if n["status"] != "deleting":
                report.say("share_networks", n, "error", why(exc))
    if any(report.body.values()):
        requests.post(f"{api}/internal/fs-agent/{HOST}/report", json=report.body, headers=internal_headers(),
                      timeout=10).raise_for_status()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(name)s] %(levelname)s  %(message)s")
    if not HOST:
        raise SystemExit("file-store-worker: file_store_host is not set")
    network.STATE.mkdir(parents=True, exist_ok=True)
    disks.MOUNTS.mkdir(parents=True, exist_ok=True)
    while True:
        try:
            tick()
        except Exception as exc:  # best-effort: API restarting or briefly unreachable; retry next tick
            log.warning("tick failed: %s", exc)
        time.sleep(INTERVAL)


if __name__ == "__main__":
    main()
