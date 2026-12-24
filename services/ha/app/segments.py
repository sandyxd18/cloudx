"""Segments: hosts that stand in for each other. A server of a host that is down stays in its segment, and hosts that are
kept empty for that (reserved ones) are used as the segment says."""
from datetime import datetime

from shared.ha_logic import is_stale
from sqlalchemy import select

from .models import Host, Notification, Segment, alive_at

METHODS = ("auto", "reserved_host", "auto_priority", "rh_priority")
LIMIT_FROM = 3   # hosts; in a smaller segment one lost host is half of it


def members(db, segment_id: str) -> list[Host]:
    return list(db.scalars(select(Host).where(Host.segment_id == segment_id).order_by(Host.host)))


def usable(h: Host, now: datetime) -> bool:
    return h.state == "up" and not h.maintenance and not h.faults and not is_stale(h.last_seen, now)


def too_many(db, h: Host, now: datetime) -> str | None:
    """Why the recovery of `h` is held back: more of its segment is silent than the limit allows, which is more likely
    its network than that many dead hosts. Those that were lost before, or are in maintenance, do not count."""
    s = db.get(Segment, h.segment_id) if h.segment_id else None
    if not s:
        return None
    there = [x for x in members(db, s.id) if x.state not in ("fenced", "down") and not x.maintenance]
    silent = sum(is_stale(alive_at(x), now) for x in there)
    if len(there) < LIMIT_FROM or silent * 100 <= s.max_down_percent * len(there):
        return None
    return f"{silent} of {len(there)} hosts of the segment {s.name} are silent (limit {s.max_down_percent}%)"


def targets(db, api, h: Host, n: Notification, rows: list, now: datetime, publish_event) -> dict[str, list[str] | None]:
    """For each server of `rows` the hosts it may go to; None: any. Takes a reserved host into service when it is time to."""
    s = db.get(Segment, h.segment_id) if h.segment_id else None
    if not s:
        return {r.server_id: None for r in rows}
    hosts = members(db, s.id)
    taken = [x for x in (n.reserves or "").split(",") if x]
    common = [x.host for x in hosts if x.host != h.host and x.host not in taken and not x.reserved and usable(x, now)]
    if s.recovery_method != "auto":
        enough = len(taken) + (1 if s.recovery_method == "auto_priority" and common else 0)   # refusals before the next one is taken
        spare = [x for x in hosts if x.reserved and usable(x, now)]
        if spare and any(r.refused >= enough for r in rows):
            new = spare[0]
            api.open(new.host)
            new.reserved, taken = False, [*taken, new.host]
            n.reserves = ",".join(taken)
            db.commit()
            publish_event("host.reserved_used", {"host": new.host, "segment": s.name, "for_host": h.host, "left": len(spare) - 1})
    up = {x.host for x in hosts if usable(x, now)}
    taken = [x for x in taken if x in up]
    both = sorted({*common, *taken})

    def of(r) -> list[str]:
        if s.recovery_method == "auto":
            return common
        if s.recovery_method == "reserved_host":
            return taken
        first = common if s.recovery_method == "auto_priority" else taken
        return both if r.refused or not first else first
    return {r.server_id: of(r) for r in rows}
