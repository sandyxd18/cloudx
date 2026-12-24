"""The nodes that hold shares: which are there, where a share network goes, and how it gets to another one.

lvm: the disks are in the volume group of one node, so the share network stays there. ceph: any node can open them, so it moves
  - when its node was silent for a minute. The new node cuts the old one off from the disks in Ceph before it opens them;
  - on request, and when the node is drained. Then the old node lets go first, and is not waited for longer than a minute.
The address and its MAC go along: clients wait and go on.
"""
import json
import logging
import threading
import time
from collections import Counter
from datetime import datetime, timedelta

from fastapi import HTTPException
from shared import segments
from shared.events import about
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import access, db as settings, peers
from .models import Node, Share, ShareNetwork

log = logging.getLogger("file-store-api")
INTERVAL = 5   # seconds between two rounds
SILENT = timedelta(seconds=60)   # then a node is taken for dead
BREAK = timedelta(seconds=20)    # workers speak every 5 seconds
AWAY = "its storage node {} does not answer"


def now() -> datetime:
    return datetime.utcnow()


def heard(db: Session, host: str, chassis: str | None = None, room: dict | None = None, protocols: list[str] = ("nfs",)) -> None:
    """A worker spoke. Without `room` it only asked for its work: one of before says no more than that, and has lvm."""
    n = db.get(Node, host, with_for_update=True)
    if not n:
        n = Node(host=host, last_seen=now(), up_since=now(), room=json.dumps({"lvm": 0}))
        db.add(n)
    if n.last_seen < now() - BREAK:
        n.up_since = now()
    n.last_seen = now()
    if room is not None:
        n.chassis, n.room, n.protocols = chassis or n.chassis, json.dumps(room), ",".join(protocols)
    try:
        db.commit()
    except IntegrityError:   # its other call made the row
        db.rollback()


def up(n: Node) -> bool:
    return n.last_seen > now() - SILENT


def steady(n: Node) -> bool:
    """Heard for as long as it takes to call another one silent. When this service, or the way to it, was away, nobody was heard,
    and the first one that is back must not be taken for the only one left."""
    return n.last_seen > now() - BREAK and n.up_since <= now() - SILENT


def pick(db: Session, share_type: str, protocol: str, reach: list[str] | None = None, exclude=(), usable=up) -> Node | None:
    """The node for a share network. lvm: the one with the most room; the room of ceph is the same everywhere, so there the one with
    the fewest share networks. `reach`: on a routed network, the nodes that reach the segment."""
    nodes = {n.host: n for n in db.scalars(select(Node).where(Node.enabled)) if n.host not in exclude and usable(n) and share_type in json.loads(n.room) and protocol in n.protocols.split(",")}
    used = Counter(dict(db.execute(select(ShareNetwork.host, func.count()).group_by(ShareNetwork.host)).all()))
    def order(host):
        return (-json.loads(nodes[host].room)["lvm"] if share_type == "lvm" else 0, used[host], host)
    return nodes.get(min(segments.reaching(list(nodes), reach), key=order, default=None))


def place(db: Session, share_type: str, protocol: str, reach: list[str] | None) -> str:
    """The node of a new share network."""
    free = lambda n: up(n) and n.host not in drained   # noqa: E731
    drained = peers.draining() if db.scalar(select(func.count()).select_from(Node)) else set()
    node = pick(db, share_type, protocol, reach, usable=free) or pick(db, share_type, protocol, usable=free)   # networking says why a segment is not reached
    if node:
        return node.host
    if (share_type, protocol) == ("lvm", "nfs") and settings.HOST and not db.scalar(select(func.count()).select_from(Node)):
        return settings.HOST
    raise HTTPException(409, f"no file store node can take {protocol.upper()} shares of the type {share_type} now")


# --- moves

def _reach(n: ShareNetwork) -> tuple[bool, list[str] | None]:
    try:
        return True, segments.ask(peers.net, [("port", n.port_id)])
    except peers.AWAY as exc:
        log.warning("share network %s: cannot ask networking-api which nodes reach it, it stays where it is: %s", n.id, exc)
        return False, None


def _hand_over(db: Session, n: ShareNetwork, to: str) -> None:
    """`n` is locked. From now on `to` serves it, and what the old node says is not heard."""
    old = n.host
    n.host, n.move_to, n.move_at, n.status_reason = to, None, None, None
    if n.status != "deleting":
        n.status = "moving"
    event = {"share_network_id": n.id, "name": n.name, "old_host": old, "new_host": to, **about(n.project_id, None)}
    nid = n.id
    db.commit()
    log.info("share network %s goes from %s to %s", nid, old, to)
    access.publish_event("share_network.move", event)
    peers.sync_port(nid)


def left(db: Session, n: ShareNetwork) -> None:
    """The old node has let go of it. `n` is locked."""
    if n.move_to:
        _hand_over(db, n, n.move_to)


def ask_to_move(db: Session, n: ShareNetwork, host: str | None = None, exclude=()) -> None:
    """`n` is locked. The old node lets go first; when it is silent there is nobody to wait for."""
    if n.share_type != "ceph":
        raise HTTPException(409, f"its shares are of the type {n.share_type}: their disks are on {n.host}")
    if n.status not in ("active", "error"):
        raise HTTPException(409, f"Share network is {n.status}, not active")
    if host == n.host:
        raise HTTPException(409, f"it is already on {host}")
    known, reach = _reach(n)
    if not known:
        raise HTTPException(503, "networking-api does not say which nodes reach it; try again")
    node = pick(db, "ceph", n.protocol, reach, {n.host, *exclude}, usable=lambda x: up(x) and host in (None, x.host))
    if not node:
        raise HTTPException(409, f"{host or 'no other file store node'} cannot take it: it has to be up, enabled, have the type ceph{' and Samba' if n.protocol == 'smb' else ''}, and reach the network")
    here = db.get(Node, n.host)
    if here and not up(here):
        return _hand_over(db, n, node.host)
    n.status, n.status_reason, n.move_to, n.move_at = "moving", None, node.host, now()
    db.commit()


def _cannot_move(db: Session, n: ShareNetwork) -> None:
    """`n` is locked."""
    why = AWAY.format(n.host)
    if n.status == "deleting" or n.status_reason == why:
        return db.rollback()
    n.status, n.status_reason, n.move_to, n.move_at = "error", why, None, None
    events = []
    for s in db.scalars(select(Share).where(Share.share_network_id == n.id, Share.status == "available").with_for_update()):
        s.status, s.status_reason = "error", why
        events.append(access.event(s, reason=why))
    db.commit()
    log.warning("share network %s: %s", n.id, why)
    for e in events:
        access.publish_event("share.error", e)


def fail_over() -> None:
    """What was on a node that is silent goes to another one, or says why it does not."""
    with settings.SessionLocal() as db:
        nodes = list(db.scalars(select(Node)))
        dead = [n.host for n in nodes if not up(n)]
        if not dead or not any(steady(n) for n in nodes):
            return
        for nid in list(db.scalars(select(ShareNetwork.id).where(ShareNetwork.host.in_(dead)))):
            n = db.get(ShareNetwork, nid, populate_existing=True)
            node = None
            if n and n.share_type == "ceph":
                known, reach = _reach(n)
                node = pick(db, "ceph", n.protocol, reach, dead, usable=steady) if known else None
            n = db.get(ShareNetwork, nid, with_for_update=True, populate_existing=True)
            if not n or n.host not in dead:
                db.rollback()
            elif node:
                _hand_over(db, n, node.host)
            else:
                _cannot_move(db, n)


def leave_drained() -> None:
    """Share networks of ceph leave a node that is emptied with `cloudx host drain`, as its servers do."""
    with settings.SessionLocal() as db:
        if not db.scalar(select(func.count()).select_from(ShareNetwork).where(ShareNetwork.share_type == "ceph")):
            return
        drained = peers.draining()
        for nid in list(db.scalars(select(ShareNetwork.id).where(ShareNetwork.share_type == "ceph", ShareNetwork.status == "active", ShareNetwork.host.in_(drained)))):
            n = db.get(ShareNetwork, nid, with_for_update=True, populate_existing=True)
            try:
                ask_to_move(db, n, exclude=drained)
            except HTTPException as exc:
                db.rollback()
                log.warning("share network %s stays on %s, which is being drained: %s", nid, n.host, exc.detail)


def end_moves() -> None:
    """A node that was asked to let go and does not is cut off by the next one."""
    with settings.SessionLocal() as db:
        for nid in list(db.scalars(select(ShareNetwork.id).where(ShareNetwork.move_to.is_not(None), ShareNetwork.move_at < now() - SILENT))):
            n = db.get(ShareNetwork, nid, with_for_update=True, populate_existing=True)
            log.warning("share network %s: %s did not let go of it", nid, n.host)
            left(db, n)


_failing: dict[str, str] = {}


def round_() -> None:
    with settings.controller() as mine:
        for step in (fail_over, end_moves, leave_drained) if mine else ():
            try:
                step()
                if _failing.pop(step.__name__, None):
                    log.info("%s works again", step.__name__)
            except Exception as exc:   # the other steps go on
                if _failing.get(step.__name__) != str(exc):
                    log.warning("%s failed, trying again: %s", step.__name__, exc)
                _failing[step.__name__] = str(exc)


def _loop() -> None:
    while True:
        time.sleep(INTERVAL)
        try:
            round_()
        except Exception as exc:   # the database is away
            log.warning("round failed, trying again: %s", exc)


def start() -> None:
    threading.Thread(target=_loop, daemon=True).start()
