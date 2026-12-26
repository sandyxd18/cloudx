"""Collections become segments: what a resource used, from when until when, at the price of the time."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from tests.billing.test_policy_gates import INTERNAL, as_who, billing, token  # noqa: F401

NOW = datetime.now(timezone.utc).replace(microsecond=0)
T = (NOW - timedelta(days=40)).replace(day=5, hour=10, minute=0, second=0)   # inside a month that is over
ADMIN = token(role="admin")
MIN = timedelta(minutes=1)


def srv(rid="s1", vcpu=2, ram=4, project="p1", made=T - timedelta(days=3), **kw):
    usage = {"vcpu": vcpu, "ram": ram} if vcpu else {}
    return {"id": rid, "project_id": project, "name": f"name-{rid}", "created_at": made.isoformat(), "usage": usage, **kw}


@pytest.fixture
def b(billing, monkeypatch):  # noqa: F811
    billing.init_db()
    billing.deleted, billing.asked = {}, []

    def ends(ids):
        billing.asked.extend(ids)
        return {i: billing.deleted[i] for i in ids if i in billing.deleted}

    def collect(minutes, *resources, kind="server", status=200):
        r = billing.client.post(f"/billing/collections/{kind}", headers=INTERNAL,
                                json={"taken_at": (T + minutes * MIN).isoformat(), "resources": list(resources)})
        assert r.status_code == status, r.text
        return r.json()

    def segments(rtype="vcpu"):
        """(resource, amount, first minute, last minute)"""
        with billing.SessionLocal() as db:
            rows = db.scalars(billing.select(billing.models.Segment).where(billing.models.Segment.resource_type == rtype).order_by(billing.models.Segment.id)).all()
            at = lambda t: None if t is None else (billing.utc(t) - T) / MIN
            return [(s.resource_id, float(s.amount), at(s.started_at), at(s.ended_at)) for s in rows]

    def usage(start=0, end=60 * 24, **q):
        q = {"period_start": (T + start * MIN).isoformat(), "period_end": (T + end * MIN).isoformat(), **q}
        r = billing.client.get("/billing/usage", params=q, headers=ADMIN)
        assert r.status_code == 200, r.text
        return r.json()

    monkeypatch.setattr(billing.measure, "_deletion_times", ends)
    billing.collect, billing.segments, billing.usage = collect, segments, usage
    return billing


# ── from when until when ─────────────────────────────────────────────────────

def test_a_server_that_does_not_change_is_one_segment(b):
    for m in range(0, 60, 5):
        b.collect(m, srv())
    assert b.segments() == [("s1", 2, 0, None)] and b.segments("ram") == [("s1", 4, 0, None)]
    [cpu] = b.usage(resource_type="vcpu")
    assert (cpu["resource_name"], Decimal(cpu["quantity"]), Decimal(cpu["total_cost"])) == ("name-s1", Decimal("1.8333"), Decimal("183.33"))   # 55 minutes


def test_a_new_server_counts_from_its_creation(b):
    b.collect(0)
    b.collect(5, srv(made=T + 2 * MIN))
    assert b.segments() == [("s1", 2, 2, None)]


def test_a_resize_ends_one_segment_and_begins_the_next(b):
    b.collect(0, srv()); b.collect(5, srv(vcpu=4))
    assert b.segments() == [("s1", 2, 0, 5), ("s1", 4, 5, None)] and b.segments("ram") == [("s1", 4, 0, None)]


def test_a_stopped_server_is_free_until_it_runs_again(b):
    b.collect(0, srv()); b.collect(5, srv(vcpu=0)); b.collect(10, srv(vcpu=0)); b.collect(15, srv())
    assert b.segments() == [("s1", 2, 0, 5), ("s1", 2, 15, None)]
    assert b.asked == []   # it is still there


def test_a_deleted_server_ends_at_its_event(b):
    b.collect(0, srv()); b.collect(5, srv())
    b.deleted["s1"] = T + 7 * MIN
    b.collect(10)
    assert b.segments() == [("s1", 2, 0, 7)]


def test_without_an_event_it_ends_when_it_was_last_seen(b):
    b.collect(0, srv()); b.collect(5, srv()); b.collect(10)
    assert b.segments() == [("s1", 2, 0, 5)]


@pytest.mark.parametrize("event, end", [(-600, 5), (3, 5), (500, 10)])
def test_an_event_that_cannot_be_true_is_bounded(b, event, end):
    b.collect(0, srv()); b.collect(5, srv())
    b.deleted["s1"] = T + event * MIN
    b.collect(10)
    assert b.segments() == [("s1", 2, 0, end)]


def test_another_project_starts_anew(b):
    b.collect(0, srv()); b.collect(5, srv(project="p2"))
    assert b.segments() == [("s1", 2, 0, 5), ("s1", 2, 5, None)]
    assert [u["project_id"] for u in b.usage(resource_type="vcpu")] == ["p1"]   # nothing seen of p2 yet


def test_a_state_that_says_nothing_keeps_the_segment(b):
    vol = {"id": "v1", "project_id": "p1", "created_at": T.isoformat(), "usage": {"volume": 10}}
    b.collect(0, vol, kind="volume"); b.collect(5, {**vol, "usage": None}, {**vol, "id": "new", "usage": None}, kind="volume"); b.collect(10, vol, kind="volume")
    assert b.segments("volume") == [("v1", 10, 0, None)]


def test_hours_without_a_worker_are_not_lost(b):
    b.collect(0, srv())
    assert b.usage() == []   # seen once: no time has passed yet
    b.collect(300, srv(), srv("s2", made=T + 100 * MIN))
    assert b.segments() == [("s1", 2, 0, None), ("s2", 2, 100, None)]
    assert [float(u["quantity"]) for u in b.usage(resource_type="vcpu")] == [10, pytest.approx(6.6667)]


def test_an_older_collection_is_ignored(b):
    b.collect(10, srv())
    assert b.collect(5, srv("s2")) == {"applied": False, "opened": 0, "closed": 0} and b.collect(10)["applied"] is False
    assert b.segments() == [("s1", 2, 10, None)]


def test_kinds_do_not_touch_each_other(b):
    b.collect(0, srv()); b.collect(5, kind="volume")
    assert b.segments() == [("s1", 2, 0, None)]
    assert set(b.client.get("/billing/collections", headers=INTERNAL).json()) == {"server", "volume"}


def test_what_has_no_owner_is_not_measured(b):
    b.collect(0, {**srv(), "project_id": None})
    assert b.segments() == []


def test_bad_collections_are_refused(b):
    b.collect(0, kind="spaceship", status=404)
    b.collect(0, {**srv(), "usage": {"volume": 1}}, status=422)
    b.collect(0, {**srv(), "usage": {"vcpu": -1}}, status=422)
    b.collect(60 * 24 * 90, status=422)   # a clock that is ahead
    r = b.client.post("/billing/collections/server", json={"taken_at": T.isoformat(), "resources": []}, headers=token())
    assert r.status_code in (401, 403)


# ── the change from the hourly records of 1.0 ────────────────────────────────

def hourly(b, first, last, rid="s1"):
    items = [{"project_id": "p1", "resource_type": "vcpu", "resource_id": rid, "quantity": "2", "period_start": (T + m * MIN).isoformat(),
              "period_end": (T + (m + 60) * MIN).isoformat()} for m in range(first, last, 60)]
    r = b.client.post("/billing/usage-records/batch", headers=INTERNAL, json=items)
    return r.json()


def test_the_first_collection_goes_on_where_the_records_stop(b):
    assert hourly(b, -120, 0)["created"] == 2
    b.collect(35, srv(), srv("s2", made=T + 10 * MIN))
    assert b.segments() == [("s1", 2, 0, None), ("s2", 2, 10, None)]
    b.collect(60, srv(), srv("s2"))
    assert [(u["resource_id"], float(u["quantity"])) for u in b.usage(-120, resource_type="vcpu")] == [("s1", 6), ("s2", pytest.approx(1.6667))]


def test_an_old_worker_does_not_bill_the_same_hour_again(b):
    b.collect(0, srv())
    assert [s["reason"] for s in hourly(b, 0, 60)["skipped"]] == ["measured"]
    assert hourly(b, 0, 60, "other")["created"] == 1


def test_billing_that_starts_on_an_old_cloud_does_not_bill_the_past(b):
    hourly(b, -60 * 24 * 5, -60 * 24 * 5 + 60)   # billing was off for days
    b.collect(0, srv())
    assert b.segments() == [("s1", 2, 0, None)]


# ── prices ───────────────────────────────────────────────────────────────────

def rate(b, rtype, value, minute, active=True):
    with b.SessionLocal() as db:
        sheet = db.scalar(b.select(b.models.RatingSheet).where(b.models.RatingSheet.resource_type == rtype).order_by(b.models.RatingSheet.id.desc()))
        db.add(b.models.Rate(sheet_id=sheet.id, valid_from=T + minute * MIN, rate_per_unit=value, is_active=active)); db.commit()


def test_a_new_price_leaves_the_past_alone(b):
    b.collect(0, srv()); b.collect(120, srv())
    rate(b, "vcpu", 300, 60)
    assert [(float(u["quantity"]), float(u["rate_per_unit"]), float(u["total_cost"])) for u in b.usage(resource_type="vcpu")] == [(2, 100, 200), (2, 300, 600)]


def test_changing_a_sheet_writes_its_history(b):
    [sheet] = b.client.get("/billing/rating-sheets?resource_type=vcpu", headers=ADMIN).json()
    b.client.patch(f"/billing/rating-sheets/{sheet['id']}", json={"rate_per_unit": 250}, headers=ADMIN)
    b.client.patch(f"/billing/rating-sheets/{sheet['id']}", json={"description": "x"}, headers=ADMIN)
    with b.SessionLocal() as db:
        steps = b.costs.Rates(db).of("vcpu")
    assert [float(p.rate) for _, p in steps] == [100, 250] and steps[1][0] > NOW - MIN


def test_the_new_types_are_measured_but_free_until_activated(b):
    snap = {"id": "x", "project_id": "p1", "created_at": T.isoformat(), "usage": {"snapshot": 10}}
    b.collect(0, snap, kind="snapshot"); b.collect(120, snap, kind="snapshot")
    [u] = b.usage()
    assert u["rate_per_unit"] is None and float(u["quantity"]) == 20 and float(u["total_cost"]) == 0
    assert b.client.post("/billing/invoices/run", headers=INTERNAL).json() == {"created": 0, "updated": 0}
    rate(b, "snapshot", 15, 60)
    assert [(u["rate_per_unit"] and float(u["rate_per_unit"]), float(u["total_cost"])) for u in b.usage()] == [(None, 0), (15, 150)]


def test_a_load_balancer_without_a_price_of_its_type_takes_the_common_one(b):
    rate(b, "load_balancer_alb", 0, 60, active=False)
    lb = {"id": "l", "project_id": "p1", "created_at": T.isoformat(), "usage": {"load_balancer_alb": 1}}
    b.collect(0, lb, kind="load_balancer"); b.collect(120, lb, kind="load_balancer")
    assert [float(u["rate_per_unit"]) for u in b.usage()] == [1000, 750]


# ── invoices and summary ─────────────────────────────────────────────────────

def month(t):
    return f"year={t.year}&month={t.month}"


def test_an_invoice_takes_segments_and_records(b):
    hourly(b, -60, 0)
    b.collect(0, srv()); b.collect(600, srv())
    rec = {"project_id": "p1", "resource_type": "support", "quantity": 1, "unit": "case", "rate_per_unit": 5000,
           "period_start": T.isoformat(), "period_end": (T + MIN).isoformat()}
    assert b.client.post("/billing/usage-records", json=rec, headers=ADMIN).status_code == 201
    assert b.client.post("/billing/invoices/run", headers=INTERNAL).json() == {"created": 1, "updated": 0}
    [inv] = b.client.get("/billing/invoices", headers=ADMIN).json()
    items = b.client.get(f"/billing/invoices/{inv['id']}", headers=ADMIN).json()["items"]
    got = {(i["resource_type"], i["unit"]): (float(i["quantity"]), float(i["total"])) for i in items}
    assert got == {("ram", "gb-hour"): (40, 2000), ("support", "case"): (1, 5000), ("vcpu", "vcpu-hour"): (22, 2200)}
    assert float(inv["subtotal"]) == 9200 and any("name-s1" in i["description"] for i in items)
    assert b.client.post("/billing/invoices/run", headers=INTERNAL).json() == {"created": 0, "updated": 0}


def test_an_open_segment_is_cut_at_the_month_and_its_invoice_grows_with_the_collections(b):
    end = (T.replace(day=28) + timedelta(days=5)).replace(day=1, hour=0)
    m = int((end - T) / MIN)
    b.collect(m - 120, srv()); b.collect(m - 5, srv())
    b.client.post("/billing/invoices/run", headers=INTERNAL)
    b.collect(m + 60, srv())
    out = b.client.post(f"/billing/invoices/run?{month(T)}", headers=INTERNAL).json()
    assert out == {"created": 0, "updated": 1}
    [inv] = [i for i in b.client.get("/billing/invoices", headers=ADMIN).json() if i["period_end"][:10] == end.date().isoformat()]
    assert float(inv["subtotal"]) == 2 * (2 * 100 + 4 * 50)


def test_cleanup_drops_old_segments_but_not_open_ones(b):
    b.collect(0, srv("gone"), srv("stays")); b.collect(30, srv("gone"), srv("stays")); b.collect(60, srv("stays"))
    assert b.client.post("/billing/cleanup?days=1", headers=INTERNAL).json()["deleted"] == 2   # vCPU and RAM
    assert b.segments() == [("stays", 2, 0, None)]
    assert len(b.client.get("/billing/invoices", headers=ADMIN).json()) == 1


def test_summary_of_a_month(b):
    b.collect(0, srv()); b.collect(60, srv())
    got = b.client.get(f"/billing/summary/p1?{month(T)}", headers=ADMIN).json()
    assert float(got["total_cost"]) == 400 and float(got["total_vcpu_hours"]) == 2 and got["period_start"][:10] == T.replace(day=1).date().isoformat()
    assert b.client.get("/billing/summary/p1?year=2026", headers=ADMIN).status_code == 422


def test_a_member_sees_the_usage_of_the_own_project_only(b):
    b.collect(0, srv(), srv("s2", project="p2")); b.collect(60, srv(), srv("s2", project="p2"))
    q = {"period_start": T.isoformat(), "period_end": (T + 60 * MIN).isoformat()}
    for more in ({}, {"project_id": "p2"}):
        assert {u["project_id"] for u in b.client.get("/billing/usage", params={**q, **more}, headers=token()).json()} == {"p1"}
    assert len(b.usage()) == 4 and len(b.usage(limit=1, offset=3)) == 1


# ── the time of a deletion ───────────────────────────────────────────────────

def test_the_time_of_a_deletion_comes_from_a_system_event(billing, monkeypatch):  # noqa: F811
    m, asked = billing.measure, []
    at = "2026-10-01T10:10:00Z"

    def get(url, params, **kw):
        asked.append(params)
        rows = {"v1": [{"event_type": "volume.delete.end", "source": "system", "timestamp": at}],
                "v2": [{"event_type": "volume.delete.end", "source": "user", "timestamp": at}, {"event_type": "volume.update", "source": "system", "timestamp": at}]}
        if params["resource_id"] == "down":
            raise m.requests.ConnectionError("away")
        return type("R", (), {"raise_for_status": lambda s: None, "json": lambda s: rows.get(params["resource_id"], [])})()

    monkeypatch.setenv("EVENT_API_URL", "http://event.test:8012")
    monkeypatch.setattr(m.requests, "get", get)
    assert m._deletion_times(["v1", "v2", "v3"]) == {"v1": datetime(2026, 10, 1, 10, 10, tzinfo=timezone.utc)}
    assert set(asked[0]["event_type"]) == {"compute.instance.delete.end", "volume.delete.end", "network.floating_ip.delete", "load_balancer.delete", "share.delete", "container.delete", "lease.end", "lease.delete"}
    del asked[:]
    assert m._deletion_times(["down", "v1", "v2"]) == {} and len(asked) == 1   # they all would fail


def test_a_period_inside_a_segment_counts_only_its_own_time(b):
    b.collect(0, srv()); b.collect(600, srv())
    [cpu] = b.usage(120, 180, resource_type="vcpu")
    assert float(cpu["quantity"]) == 2 and cpu["period_start"][:16] == (T + 120 * MIN).isoformat()[:16]


def test_the_newest_active_sheet_of_a_type_counts(b):
    """1.0 allowed more than one."""
    with b.SessionLocal() as db:
        db.add(b.models.RatingSheet(resource_type="vcpu", unit="vcpu-hour", rate_per_unit=7)); db.commit()
    rate(b, "vcpu", 7, 0)
    b.collect(0, srv()); b.collect(60, srv())
    assert float(b.usage(resource_type="vcpu")[0]["rate_per_unit"]) == 7
