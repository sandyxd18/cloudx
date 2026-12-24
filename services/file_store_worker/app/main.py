"""file-store-worker: serves the file shares of this node.

Per share network it keeps (network.py):
  netns qfs-<id>   holding an OVS internal port on br-int whose iface-id is the share network's OVN port, so the port IP
                   (the mount target) answers from inside the namespace and OVN ACLs see the real client address;
  ganesha.nfsd     NFSv4 only, no rpcbind, bound to that IP, config rendered by shared.ganesha_cfg; or
  smbd             SMB3 only, encrypted, for a share network of the protocol smb (smb.py).
Per share: a disk with ext4, in the volume group of this node (disks.py) or in Ceph (ceph.py), mounted under the mount root and
exported at its UUID.
It polls file-store-api (/internal/fs-agent/<host>) and reconciles idempotently: what plan.py says that a share needs. What the API
does not name any more is of another node by now, and this one lets go of it. Beside that it says every few seconds that it is alive.
ponytail: poll every 5s; one ganesha per share network; a failed config keeps the previous one running.
"""
from __future__ import annotations

from shared.config import load_service_config

load_service_config("file-store-worker")

import logging
import os
import shutil
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor, wait

import requests
from shared import catalog
from shared.internal import internal_headers

from . import ceph, disks, network
from .disks import Damaged, Refused, sh
from .plan import GB, plan, pool_mb, why

log = logging.getLogger("file-store-worker")
HOST = os.getenv("FILE_STORE_HOST") or os.getenv("NODE_NAME", "")
INTERVAL = int(os.getenv("FILE_STORE_WORKER_INTERVAL", "5"))
STORES = {"lvm": disks, "ceph": ceph}
TYPES = [t.strip() for t in (os.getenv("FILE_STORE_TYPES") or "lvm").split(",") if t.strip()]
USAGE_EVERY = 60   # seconds
PATIENCE = 3.0     # seconds a round waits for work on a share; what takes longer goes on beside the rounds
OFFLINE = ("delete", "revert", "shrink", "reopen")

_workers = ThreadPoolExecutor(max_workers=8)
_jobs: dict[str, Future] = {}
_usage: dict[str, tuple[float, int]] = {}   # share id -> when it was last measured, and what was said
_room: dict[str, int] = {}   # type -> free GB, for each type this node can hold now
_measured = float("-inf")
_waiting: set[str] = set()   # share networks whose clients wait until their disks are open: then the next round comes at once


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


def open_all(store, shares: list[dict], have: dict) -> set[str]:
    """Start with every disk that has to be opened, so that they do not wait for one another. Returns their shares."""
    closed = {s["id"] for s in shares if have.get(f"fs-{s['id']}", {}).get("state") == "closed" and s["id"] not in _jobs}
    todo = {s["id"] for s in shares if s["id"] in closed and plan(s, have[f"fs-{s['id']}"]) in ("open", "extend")}
    for sid in todo:
        _jobs[sid] = _workers.submit(store.mount, sid)
    return todo


def work(store, s: dict, snaps: list[dict], have: dict, patience: float = 0) -> str | None:
    """Bring the disk of a share to what is wanted. Returns "deleted", or None when it can be served."""
    sid, room = s["id"], pool_mb(s["size_gb"], snaps)
    if sid in _jobs:
        finish(sid, patience)
        have = store.have([s])
    if store.settle(sid, have):
        have = store.have([s])
    act = plan(s, have.get(f"fs-{sid}"))
    if act:
        log.info("share %s: %s", sid, act)
    if act == "delete":
        store.remove(sid)
        _usage.pop(sid, None)
        return "deleted"
    if act == "gone":
        raise RuntimeError(f"disk of share {sid} is not in its place")
    if act == "create":
        beside(sid, store.create, s)
    elif act == "extend":
        beside(sid, store.extend, sid, s["size_gb"], room)   # in use meanwhile
    elif act == "reopen":
        beside(sid, store.reopen, sid)
    elif act in OFFLINE:
        disks.umount(sid)
        beside(sid, store.shrink, sid, s["size_gb"]) if act == "shrink" else beside(sid, store.revert, sid, s["revert_to"], s["task"], room)
    return None


def serve_snapshots(store, shares: list[dict], snaps: list[dict], have: dict, report: Report) -> None:
    for x in snaps:
        there, of = f"fss-{x['id']}" in have, next(s for s in shares if s["id"] == x["share_id"])
        try:
            if x["status"] == "deleting":
                store.drop(f"fss-{x['id']}", have)
                report.say("snapshots", x, "deleted")
            elif x["status"] == "creating":
                if not there and have.get(f"fs-{of['id']}", {}).get("state") == "closed":
                    continue   # the node has only just got this share
                if not there:
                    store.snapshot(of["id"], x["id"], pool_mb(of["size_gb"], [y for y in snaps if y["share_id"] == of["id"]]))
                report.say("snapshots", x, "available")
            elif not there and x["status"] == "available":
                report.say("snapshots", x, "error", "its disk is not on the storage node")
        except Exception as exc:  # best-effort: the others go on
            log.error("snapshot %s of share %s: %s", x["id"], of["id"], exc)
            if x["status"] == "creating":   # not tried again: it would be of another moment than the one that was asked for
                report.say("snapshots", x, "error", why(exc).replace(", and it is tried again", ""))


def reconcile_network(n: dict, shares: list[dict], snaps: list[dict], have: dict, report: Report) -> None:
    nid, store, up = n["id"], STORES[n.get("share_type", "lvm")], network.running(n["id"])
    if n["status"] == "deleting" and not shares:
        network.stop(nid)
        if store is ceph:
            ceph.remove_recovery(nid)
        return report.say("share_networks", n, "deleted")
    if n.get("leave"):
        return leave(n, shares, report)
    if n["status"] == "deleting":
        return
    if store is ceph:
        have = ceph.have(shares)
        if not network.speaks_smb(n):   # samba remembers nothing that a client asks for after a move
            ceph.open_recovery(nid)
    if up:
        network.ensure_netns(n)
    opened = open_all(store, shares, have)
    serve_snapshots(store, shares, snaps, have, report)
    away = {s["id"] for s in shares if s["id"] in _jobs or plan(s, have.get(f"fs-{s['id']}")) in OFFLINE}
    if up and any(disks.options(sid) for sid in away):   # ganesha has to let go of them first
        network.hold(n, [s for s in shares if s["id"] in away and s["status"] != "deleting"])
        network.serve(n, [s for s in shares if s["id"] not in away and disks.options(s["id"])])
    failed: dict[str, str] = {}
    kept: dict[str, str] = {}
    busy, serving, held = set(), [], []
    for s in shares:
        sid = s["id"]
        try:
            if work(store, s, [x for x in snaps if x["share_id"] == sid], have, PATIENCE if sid in opened else 0) == "deleted":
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
            failed[sid] = "its disk is not on the storage node" if "is not in its place" in str(exc) else why(exc)
        try:   # what mounts is served, also a share that could not be changed
            if s["status"] != "deleting" and f"fs-{sid}" in store.have([s]):
                store.mount(sid)
                serving.append(s)
        except Exception as exc:  # best-effort: the others keep being served, with the rules their owners want now
            log.error("share %s: %s", sid, exc)
            failed.setdefault(sid, "its disk does not mount; it is tried again")
    for s in shares:
        if s["id"] in failed and s["status"] != "deleting":
            report.say("shares", s, "error", failed[s["id"]])
    if not up:
        if any(s["id"] in _jobs for s in shares if s["ready"] and s["status"] not in ("shrinking", "reverting", "deleting")):
            _waiting.add(nid)
            return   # a server that starts without a share tells its clients that their files are gone; so they wait for all of them
        network.ensure_netns(n)
        network.hold(n, held)
    bad = network.serve(n, serving)
    network.hold(n, held)
    for s in serving:
        sid = s["id"]
        if sid in bad:
            report.say("shares", s, "error", "the server refuses to export it; it is asked again")
        elif sid in failed or sid in busy:
            continue
        elif sid in kept:
            report.say("shares", s, "available", kept[sid], size_gb=store.have([s])[f"fs-{sid}"]["mb"] // GB)
        else:
            report.say("shares", s, "available")
            report.used(s)
    report.say("share_networks", n, "active")


def leave(n: dict, shares: list[dict], report: Report) -> None:
    """Another node takes it over: everything is written and closed before that is said."""
    if any(s["id"] in _jobs and not _jobs[s["id"]].done() for s in shares):
        return   # what goes on now is not cut off for a move; the API waits a minute for it
    network.stop(n["id"])
    for s in shares:
        _jobs.pop(s["id"], None)
        ceph.close(f"fs-{s['id']}")
    ceph.close(f"fsr-{n['id']}")
    log.info("share network %s: this node has let go of it", n["id"])
    report.say("share_networks", n, "left")


def ask() -> dict:
    r = requests.get(f"{catalog.url('file-store').rstrip('/')}/internal/fs-agent/{HOST}", headers=internal_headers(), timeout=10)
    r.raise_for_status()
    state = r.json()
    if "snapshots" not in state:
        raise RuntimeError("file-store-api is older than this worker")
    return state


def still_mine(image: str) -> bool:
    """Asked again right before somebody else is cut off: this node may have slept since it asked for its work."""
    state, owner = ask(), image.partition("-")[2].removeprefix("r-")
    return owner in {x["id"] for kind in ("share_networks", "shares") for x in state[kind]}


ceph.mine = still_mine


def let_go(state: dict) -> None:
    """What is open here and went to another node while this one was away. The disks were cut off by then; this puts them away."""
    nets, shares = ({x["id"] for x in state[kind]} for kind in ("share_networks", "shares"))
    for nid in set(network.in_ceph()) - nets:
        log.warning("share network %s is not of this node any more", nid)
        network.stop(nid)
    for sid in [x for x, f in _jobs.items() if x not in shares and f.done()]:
        _jobs.pop(sid)
    for image in ceph.mapped():
        kind, _, x = image.partition("-")
        if x not in _jobs and ((kind in ("fs", "fsnew") and x.removeprefix("r-") not in shares | nets) or (kind == "fsr" and x not in nets)):
            log.warning("%s is not of this node any more: it is closed", image)
            ceph.close(image, lost=True)


def measure() -> None:
    global _measured
    if time.monotonic() - _measured < USAGE_EVERY:
        return
    for kind in TYPES:
        try:
            _room[kind] = STORES[kind].room_gb()
        except Exception as exc:   # then nothing new comes here
            log.warning("this node has no room for shares of the type %s: %s", kind, exc)
            _room.pop(kind, None)
    _measured = time.monotonic()


def protocols() -> list[str]:
    return ["nfs", *(["smb"] if shutil.which("smbd") else [])]


def say_alive() -> None:
    """In a thread of its own: a node that is busy with a disk is not dead."""
    chassis = ""
    while True:
        try:
            chassis = chassis or sh("ovs-vsctl", "--if-exists", "get", "Open_vSwitch", ".", "external_ids:system-id").strip().strip('"')
            requests.post(f"{catalog.url('file-store').rstrip('/')}/internal/fs-agent/{HOST}/alive", json={"chassis": chassis or None, "room": dict(_room), "protocols": protocols()},
                          headers=internal_headers(), timeout=5).raise_for_status()
        except Exception as exc:  # best-effort: the next one is in a moment
            log.warning("could not say that this node is alive: %s", exc)
        time.sleep(INTERVAL)


def tick() -> None:
    state = ask()
    _waiting.clear()
    if "ceph" in TYPES or any(n.get("share_type") == "ceph" for n in state["share_networks"]):
        try:
            let_go(state)
        except Exception as exc:  # best-effort: it is tried again
            log.error("what is not of this node any more is not put away: %s", exc)
    # when this fails nothing is changed: "no disks" would take every export away
    have = disks.have() if any(n.get("share_type", "lvm") == "lvm" for n in state["share_networks"]) else {}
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
        requests.post(f"{catalog.url('file-store').rstrip('/')}/internal/fs-agent/{HOST}/report", json=report.body, headers=internal_headers(),
                      timeout=10).raise_for_status()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(name)s] %(levelname)s  %(message)s")
    if not HOST:
        raise SystemExit("file-store-worker: file_store_host is not set")
    network.STATE.mkdir(parents=True, exist_ok=True)
    disks.MOUNTS.mkdir(parents=True, exist_ok=True)
    if wrong := [t for t in TYPES if t not in STORES]:
        raise SystemExit(f"file-store-worker: file_store_types: {', '.join(wrong)} is not a type; there are lvm and ceph")
    measure()
    threading.Thread(target=say_alive, daemon=True).start()
    while True:
        try:
            measure()
            tick()
        except Exception as exc:  # best-effort: API restarting or briefly unreachable; retry next tick
            log.warning("tick failed: %s", exc)
        time.sleep(1 if _waiting else INTERVAL)


if __name__ == "__main__":
    main()
