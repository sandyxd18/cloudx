"""Changes of a scaling group at certain times, such as `0 8 * * 1-5` in the time zone of its users.

The upkeep of a group (scaling.py) asks for what is due. A time that passed while no controller worked is made up for once, and several of
them in their order. The clock may be put forward or back: a time that a day does not have comes an hour later, of one that it has twice the
first counts.
"""
from __future__ import annotations

import re
import zoneinfo
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from . import main as own
from . import scaling

MAX = 20                    # of one group
DAYS = 8 * 366 + 1          # a 29th of February can be that far away
_FIELDS = (("minute", 0, 59, ()), ("hour", 0, 23, ()), ("day", 1, 31, ()),
           ("month", 1, 12, ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")),
           ("weekday", 0, 7, ("sun", "mon", "tue", "wed", "thu", "fri", "sat")))
_PART = re.compile(r"(\*|[0-9]{1,2}|[a-z]{3})(?:-([0-9]{1,2}|[a-z]{3}))?(?:/([0-9]{1,2}))?")


def _values(text: str, name: str, low: int, high: int, names: tuple) -> set[int]:
    out = set()

    def number(word: str) -> int:
        n = names.index(word) + low if word in names else int(word) if word.isdigit() else -1
        if not low <= n <= high:
            raise ValueError(f"cron: {word!r} is no {name}")
        return n
    for part in text.lower().split(","):
        m = _PART.fullmatch(part)
        if not m or (m[1] == "*" and m[2]) or (m[3] and int(m[3]) == 0):
            raise ValueError(f"cron: {part!r} in {text!r} is no {name}")
        first = low if m[1] == "*" else number(m[1])
        last = high if m[1] == "*" or (m[3] and not m[2]) else number(m[2] or m[1])
        if first > last:
            raise ValueError(f"cron: {part!r} ends before it begins")
        out.update(range(first, last + 1, int(m[3] or 1)))
    return out


def parse(cron: str) -> tuple:
    """(minutes, hours, does a day match). ValueError says what is wrong."""
    parts = cron.split()
    if len(parts) != 5:
        raise ValueError("cron has five fields: minute, hour, day of the month, month, day of the week")
    minutes, hours, days, months, weekdays = (_values(p, *f) for p, f in zip(parts, _FIELDS))
    either = not parts[2].startswith("*") and not parts[4].startswith("*")   # cron: when both are given, one of them is enough
    weekdays = {d % 7 for d in weekdays}

    def on(day) -> bool:
        a, b = day.day in days, day.isoweekday() % 7 in weekdays
        return day.month in months and (a or b if either else a and b)
    return sorted(minutes), sorted(hours), on


def zone(name: str) -> zoneinfo.ZoneInfo:
    try:
        return zoneinfo.ZoneInfo(name)
    except (KeyError, ValueError, OSError):
        raise ValueError(f"there is no time zone {name!r}; one is Asia/Jakarta") from None


def following(cron: str, timezone_name: str, after: datetime) -> datetime | None:
    """The first time after `after`, in UTC; None when there is none."""
    minutes, hours, on = parse(cron)
    tz = zone(timezone_name)
    day = after.astimezone(tz).date()
    for _ in range(DAYS):
        if on(day):
            times = [datetime(day.year, day.month, day.day, h, m, tzinfo=tz).astimezone(timezone.utc) for h in hours for m in minutes]
            if later := [t for t in times if t > after]:
                return min(later)
        day += timedelta(days=1)
    return None


def run_due(group_id: str) -> None:
    """Do what is due for a group. All controllers may ask at once: who has the row of the group does it, the others find nothing left."""
    S, told = own.GroupSchedule, []
    late = (S.group_id == group_id, S.next_at <= scaling._now())
    with own.SessionLocal() as db:
        if not db.scalar(select(S.id).where(*late).limit(1)):
            return
        db.rollback()
        g = scaling._locked(db, group_id)
        if not g or g.status == "deleting":
            return
        for s in db.scalars(select(S).where(*late).order_by(S.next_at)).all():
            s.last_at, s.next_at = scaling._now(), following(s.cron, s.timezone, scaling._now())
            s.problem = None
            try:
                told += _do(g, s)
            except ValueError as exc:
                s.problem = str(exc)[:255]
        db.commit()
    for kind, payload in told:
        scaling.publish_event(kind, payload)


def _do(g, s) -> list[tuple[str, dict]]:
    low = g.min_instances if s.min_instances is None else s.min_instances
    high = g.max_instances if s.max_instances is None else s.max_instances
    if low > high:
        raise ValueError(f"min_instances ({low}) is more than max_instances ({high})")
    why, before, told = f'Schedule "{s.cron}" ({s.timezone})', g.desired_instances, []
    changed = [k for k, v in (("max_instances", high), ("min_instances", low)) if getattr(g, k) != v]
    g.min_instances, g.max_instances = low, high
    if changed:
        g.updated_at, g.tries, g.retry_at = scaling._now(), 0, None
        told.append(("scaling_group.update", scaling.event(g, change=", ".join(changed), reason=why)))
    wanted = before if s.desired_instances is None else s.desired_instances
    if scaling.want(g, min(max(wanted, low), high), why):
        scaling.moved(g, before)
        told.append(("scaling_group.scale", scaling.event(g, before=before, reason=why)))
    return told
