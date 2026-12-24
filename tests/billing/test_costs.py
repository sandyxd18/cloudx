"""What a month costs until now, what it will cost, and where that comes from."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from tests.billing.test_monthly_invoices import back
from tests.billing.test_policy_gates import INTERNAL, as_who, billing, token  # noqa: F401
from tests.billing.test_prices import ADMIN, FREE100, HOURS, b, m, sheet, vol  # noqa: F401

DAY = 100 * 25 * 24   # of 100 GB
DAYS = int(HOURS) // 24


@pytest.fixture
def c(m, monkeypatch):  # noqa: F811
    """Now is a day of last month: c.at(10) is its 11th, 00:00."""
    def at(day):
        monkeypatch.setattr(m.costview, "now", lambda: back(1) + timedelta(days=day))

    def costs(who=ADMIN, status=200, **q):
        r = m.client.get("/billing/costs", params=q, headers=who)
        assert r.status_code == status, r.text
        return r.json()

    def record(start, cost, project="p1", rtype="vcpu", rid="s1", hours=1):
        with m.SessionLocal() as db:
            db.add(m.models.UsageRecord(project_id=project, resource_type=rtype, resource_id=rid, quantity=hours, unit="vcpu-hour", rate_per_unit=Decimal(cost) / hours,
                                        total_cost=Decimal(cost), period_start=start, period_end=start + timedelta(hours=hours)))
            db.commit()
    m.at, m.costs, m.record = at, costs, record
    at(10)
    return m


def D(x):
    return Decimal(str(x))


def test_the_costs_until_now_and_the_forecast(c):
    c.volumes(0, vol()); c.volumes(10, vol())
    got = c.costs()
    assert (D(got["total"]), D(got["forecast"])) == (10 * DAY, DAYS * DAY)
    assert [(d["date"], D(d["total"]), {k: D(v) for k, v in d["by_type"].items()}) for d in got["days"]] == [
        (f"{back(1) + timedelta(days=i):%Y-%m-%d}", DAY, {"volume": DAY}) for i in range(10)]
    assert got["period_start"].startswith(f"{back(1):%Y-%m-%d}") and got["currency"] == "IDR"


def test_what_is_deleted_costs_nothing_more(c):
    c.volumes(0, vol("v1"), vol("v2")); c.volumes(4, vol("v1")); c.volumes(10, vol("v1"))
    got = c.costs()
    assert D(got["total"]) < 14 * DAY + 1 and D(got["forecast"]) - D(got["total"]) == (DAYS - 10) * DAY


def test_a_planned_price_is_in_the_forecast(c):
    c.volumes(0, vol()); c.volumes(10, vol())
    with c.SessionLocal() as db:
        db.add(c.models.Rate(sheet_id=sheet(c)["id"], valid_from=back(1) + timedelta(days=20), rate_per_unit=Decimal(50), is_active=True)); db.commit()
    assert D(c.costs()["forecast"]) == 20 * DAY + (DAYS - 20) * 2 * DAY


def test_days_go_through_the_tiers_in_order_and_add_up(c):
    c.since_always(sheet(c)["id"], tiers=[{"up_to": "10", "rate": "0"}], rate_per_unit=25)
    c.volumes(0, vol("v1", 60), vol("v2", 40)); c.volumes(10, vol("v1", 60), vol("v2", 40))
    got = c.costs()
    days = [D(d["total"]) for d in got["days"]]
    assert days[:3] == [0, 0, 0] and days[-1] == DAY and sum(days) == D(got["total"]) == 25 * (100 * 240 - 10 * HOURS)


def test_a_part_of_a_day_and_records_with_their_own_price(c):
    c.at(9.5)
    c.volumes(0, vol()); c.volumes(9.5, vol())
    c.record(back(1) + timedelta(days=2, hours=5), 777)
    got = c.costs()
    assert len(got["days"]) == 10 and D(got["days"][-1]["total"]) == DAY / 2 and D(got["days"][2]["total"]) == DAY + 777
    assert sum(D(d["total"]) for d in got["days"]) == D(got["total"])


def test_odd_amounts_and_times_add_up_too(c):
    c.volumes(0.3331, vol(gb="33.3333")); c.volumes(9.777, vol(gb="33.3333")); c.at(9.99)
    got = c.costs()
    assert sum(D(d["total"]) for d in got["days"]) == D(got["total"]) > 0


def test_the_month_before(c):
    c.record(back(2) + timedelta(days=3), 100); c.record(back(2) + timedelta(days=9, hours=23), 10); c.record(back(2) + timedelta(days=10), 1)
    got = c.costs()["previous"]
    assert (D(got["total"]), D(got["same_time"])) == (111, 110) and got["period_start"].startswith(f"{back(2):%Y-%m-%d}")


def test_a_long_month_compares_with_the_whole_of_a_short_one(c, monkeypatch):
    c.record(datetime(2026, 2, 1, 1, tzinfo=timezone.utc), 5); c.record(datetime(2026, 3, 1, 1, tzinfo=timezone.utc), 7)
    monkeypatch.setattr(c.costview, "now", lambda: datetime(2026, 3, 30, tzinfo=timezone.utc))
    got = c.costs()["previous"]
    assert D(got["total"]) == D(got["same_time"]) == 5


def test_a_month_that_is_over(c):
    c.record(back(2) + timedelta(days=1), 100)
    got = c.costs(year=back(2).year, month=back(2).month)
    assert (D(got["total"]), got["forecast"], got["previous"]["same_time"]) == (100, None, None)
    assert len(got["days"]) == (back(1) - back(2)).days


@pytest.mark.parametrize("q", [{"year": 2026}, {"month": 2}, {"year": 2026, "month": 13}, {"year": 9998, "month": 1}, {"year": 8999, "month": 1}, {"year": 0, "month": 1}])
def test_a_month_that_is_none(c, q):
    c.costs(status=422, **q)


def test_by_type_and_what_has_no_price(c):
    r = c.client.post("/billing/collections/snapshot", headers=INTERNAL, json={"taken_at": back(1).isoformat(), "resources": []})
    snap = {"id": "n1", "project_id": "p1", "name": "snap", "created_at": back(1).isoformat(), "usage": {"snapshot": 10}}
    r = c.client.post("/billing/collections/snapshot", headers=INTERNAL, json={"taken_at": (back(1) + timedelta(days=10)).isoformat(), "resources": [snap]})
    assert r.status_code == 200
    c.volumes(0, vol()); c.volumes(10, vol())
    got = c.costs()
    assert [(t["resource_type"], D(t["quantity"]), t["unit"], t["cost"] and D(t["cost"])) for t in got["by_type"]] == [
        ("volume", 24000, "gb-hour", 10 * DAY), ("snapshot", 2400, "gb-hour", None)]
    assert "snapshot" not in got["days"][0]["by_type"] and [r["resource_id"] for r in got["resources"]] == ["v1"]


def test_the_resources_that_cost_most(c):
    c.record(back(1), 100, rid="s1"); c.record(back(1), 50, rid="s1", rtype="ram"); c.record(back(1), 120, rid="s2"); c.record(back(1), 1, rid="s3")
    got = c.costs(top=2)
    assert [(r["resource_id"], r["types"], D(r["cost"])) for r in got["resources"]] == [("s1", ["ram", "vcpu"], 150), ("s2", ["vcpu"], 120)]


def test_by_project_and_who_sees_what(c, monkeypatch):
    c.record(back(1), 100); c.record(back(1), 900, project="p2"); c.record(back(1), 5, project="p3")
    everything = c.costs()
    assert D(everything["total"]) == 1005 and [(p["project_id"], D(p["cost"])) for p in everything["by_project"]] == [("p2", 900), ("p1", 100), ("p3", 5)]
    assert D(c.costs(project_id="p2")["total"]) == 900
    member = token()
    assert D(c.costs(member)["total"]) == D(c.costs(member, project_id="p1")["total"]) == 100
    c.costs(member, 403, project_id="p2"); c.costs(member, 403, domain_id="d1")
    import shared.domain
    monkeypatch.setattr(shared.domain, "domain_projects", lambda d: {"d1": ["p1", "p3"]}.get(d, []))
    boss = token(domain_admin=True)
    assert D(c.costs(boss)["total"]) == D(c.costs(boss, domain_id="d1")["total"]) == 105 and D(c.costs(boss, project_id="p3")["total"]) == 5
    c.costs(boss, 403, project_id="p2"); c.costs(boss, 403, domain_id="d2")
    assert D(c.costs(ADMIN, domain_id="d1")["total"]) == 105
    c.costs(ADMIN, 422, domain_id="d1", project_id="p1")
