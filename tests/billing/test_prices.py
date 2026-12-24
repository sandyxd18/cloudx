"""Prices with a history, tiers, prices for one project or volume type, and what is refused."""
from datetime import timedelta
from decimal import Decimal

import pytest

from tests.billing.test_monthly_invoices import THIS, back
from tests.billing.test_policy_gates import INTERNAL, as_who, billing, token  # noqa: F401
from tests.billing.test_segments import ADMIN, MIN, NOW, T, b, srv  # noqa: F401

HOURS = Decimal((back(0) - back(1)) // timedelta(hours=1))   # of last month


def vol(rid="v1", gb=100, project="p1", vtype="lvm", **kw):
    return {"id": rid, "project_id": project, "name": f"name-{rid}", "created_at": back(3).isoformat(), "usage": {"volume": gb}, "volume_type": vtype, **kw}


@pytest.fixture
def m(b):  # noqa: F811
    """Volumes from day to day of last month."""
    def volumes(day, *resources):
        r = b.client.post("/billing/collections/volume", headers=INTERNAL,
                          json={"taken_at": (back(1) + timedelta(days=day)).isoformat(), "resources": list(resources)})
        assert r.status_code == 200, r.text

    def full(*resources):
        """The same volumes for the whole month"""
        volumes(0, *resources)
        r = b.client.post("/billing/collections/volume", headers=INTERNAL, json={"taken_at": THIS.isoformat(), "resources": list(resources)})
        assert r.status_code == 200, r.text

    def cost(project=None, start=back(1), end=THIS, rtype="volume"):
        q = {"period_start": start.isoformat(), "period_end": end.isoformat(), "resource_type": rtype, "limit": 1000, **({"project_id": project} if project else {})}
        r = b.client.get("/billing/usage", params=q, headers=ADMIN)
        assert r.status_code == 200, r.text
        return sum(Decimal(u["total_cost"]) for u in r.json())

    def since_always(sheet, **values):
        """As if the price had been so from the beginning."""
        with b.SessionLocal() as db:
            for row in db.scalars(b.select(b.models.Rate).where(b.models.Rate.sheet_id == sheet)).all():
                db.delete(row)
            db.add(b.models.Rate(**{"sheet_id": sheet, "valid_from": b.models.ALWAYS, "rate_per_unit": Decimal(25), "is_active": True, **values})); db.commit()

    b.volumes, b.full, b.cost, b.since_always = volumes, full, cost, since_always
    return b


def make(b, status=201, **body):  # noqa: F811
    r = b.client.post("/billing/rating-sheets", json={"resource_type": "volume", "unit": "gb-hour", "rate_per_unit": 25, **body}, headers=ADMIN)
    assert r.status_code == status, r.text
    return r.json()


def sheet(b, rtype="volume"):  # noqa: F811
    return next(s for s in b.client.get("/billing/rating-sheets?active_only=false&limit=1000", headers=ADMIN).json()
                if s["resource_type"] == rtype and not s["project_id"] and not s["volume_type"])


def change(b, sheet_id, status=200, **body):  # noqa: F811
    r = b.client.patch(f"/billing/rating-sheets/{sheet_id}", json=body, headers=ADMIN)
    assert r.status_code == status, r.text
    return r.json()


# ── tiers ────────────────────────────────────────────────────────────────────

FREE100 = [{"up_to": "100", "rate": "0"}, {"up_to": "1000", "rate": "25"}]


@pytest.mark.parametrize("gb, per_hour", [(50, 0), (100, 0), (101, 25), (1000, 900 * 25), (1500, 900 * 25 + 500 * 20)])
def test_tiers_are_the_average_of_the_month(m, gb, per_hour):
    m.since_always(sheet(m)["id"], tiers=FREE100, rate_per_unit=20)
    m.full(vol(gb=gb))
    assert m.cost() == per_hour * HOURS


def test_the_volumes_of_a_project_share_its_tiers_and_other_projects_have_their_own(m):
    m.since_always(sheet(m)["id"], tiers=FREE100, rate_per_unit=20)
    m.full(vol("v1", 60), vol("v2", 60), vol("v3", 90, "p2"))
    assert m.cost("p1") == m.cost() == 20 * 25 * HOURS and m.cost("p2") == 0


def test_each_month_begins_with_the_first_tier(m):
    m.since_always(sheet(m)["id"], tiers=FREE100, rate_per_unit=20)
    m.full(vol(gb=150))
    [seg] = m.segments("volume")
    with m.SessionLocal() as db:
        db.scalars(m.select(m.models.Segment)).one().started_at = back(2); db.commit()
    both = (back(0) - back(2)) // timedelta(hours=1)
    assert m.cost(start=back(2)) == 50 * 25 * both


def test_days_add_up_to_the_month(m):
    """A period that begins in the middle of a month goes on in the tier that was reached."""
    m.since_always(sheet(m)["id"], tiers=FREE100, rate_per_unit=20)
    m.volumes(0, vol("z", 300)); m.volumes(3, vol("z", 300), vol("b", 900)); m.volumes(11, vol("b", 2000)); m.volumes(28, vol("b", 2000))
    ends = [back(1) + timedelta(days=d) for d in range(29)]
    days = [m.cost(start=x, end=y) for x, y in zip(ends, ends[1:])]
    assert sum(days) == m.cost(end=ends[-1]) > 0 and days[0] == 0


def test_a_day_of_a_type_without_tiers_is_that_day(m):
    m.since_always(sheet(m)["id"], tiers=FREE100)   # volumes have some, their usage is read from the 1st on
    m.since_always(sheet(m, "ram")["id"], rate_per_unit=50)
    m.collect(0, srv(ram=4)); m.collect(60 * 48, srv(ram=4))
    assert m.cost(start=T + timedelta(days=1), end=T + timedelta(days=2), rtype="ram") == 24 * 4 * 50


def test_a_new_price_in_the_middle_goes_on_with_the_usage_of_the_month(m):
    sid = sheet(m)["id"]
    m.since_always(sid, tiers=[{"up_to": "10", "rate": "0"}], rate_per_unit=1)
    half = back(1) + timedelta(days=14)
    with m.SessionLocal() as db:
        db.add(m.models.Rate(sheet_id=sid, valid_from=half, rate_per_unit=2, is_active=True, tiers=[{"up_to": "10", "rate": "0"}])); db.commit()
    m.full(vol(gb=100))
    first, rest = 100 * 14 * 24, 100 * (HOURS - 14 * 24)
    assert m.cost() == (first - 10 * HOURS) * 1 + rest * 2


def test_the_free_tier_is_on_the_invoice_with_its_quantity(m):
    m.since_always(sheet(m)["id"], tiers=FREE100, rate_per_unit=20)
    m.full(vol(gb=150))
    m.client.post("/billing/invoices/run", headers=INTERNAL)
    [inv] = m.client.get("/billing/invoices?project_id=p1", headers=ADMIN).json()
    items = m.client.get(f"/billing/invoices/{inv['id']}", headers=ADMIN).json()["items"]
    assert [(Decimal(i["quantity"]), Decimal(i["rate_per_unit"]), Decimal(i["total"])) for i in items] == [
        (100 * HOURS, 0, 0), (50 * HOURS, 25, 50 * HOURS * 25)]


# ── for one project, for one volume type ─────────────────────────────────────

def test_the_most_specific_price_counts(m):
    for rate, scope in ((40, {"volume_type": "ssd"}), (10, {"project_id": "p1"}), (15, {"project_id": "p1", "volume_type": "ssd"})):
        m.since_always(make(m, **scope)["id"], rate_per_unit=rate)
    m.full(vol("a", 1), vol("b", 1, vtype="ssd"), vol("c", 1, "p2"), vol("d", 1, "p2", vtype="ssd"))
    r = m.client.get("/billing/usage", params={"period_start": back(1).isoformat(), "period_end": THIS.isoformat(), "resource_type": "volume"}, headers=ADMIN)
    assert {u["resource_id"]: int(Decimal(u["rate_per_unit"])) for u in r.json()} == {"a": 10, "b": 15, "c": 25, "d": 40}


def test_the_price_of_a_project_beats_that_of_a_volume_type(m):
    m.since_always(make(m, volume_type="ssd")["id"], rate_per_unit=40)
    m.since_always(make(m, project_id="p1")["id"], rate_per_unit=10)
    m.full(vol(gb=1, vtype="ssd"))
    assert m.cost() == 10 * HOURS


def test_without_its_special_price_a_project_pays_the_general_one(m):
    sid = make(m, project_id="p1", rate_per_unit=1)["id"]
    m.since_always(sid, rate_per_unit=1, is_active=False)
    m.full(vol(gb=1))
    assert m.cost() == 25 * HOURS


def test_a_price_of_a_project_for_load_balancers_beats_the_general_alb_price(m):
    m.since_always(make(m, resource_type="load_balancer", unit="hour", project_id="p1")["id"], rate_per_unit=5)
    lb = {"id": "l1", "project_id": "p1", "created_at": back(3).isoformat(), "usage": {"load_balancer_alb": 1}}
    m.collect(0, lb, kind="load_balancer"); m.collect(60, lb, kind="load_balancer")
    assert float(m.usage(resource_type="load_balancer_alb")[0]["rate_per_unit"]) == 5


def test_a_retype_ends_the_segment(m):
    m.volumes(0, vol(vtype="lvm")); m.volumes(1, vol(vtype="ssd"))
    assert len(m.segments("volume")) == 2


def test_a_worker_that_learns_the_type_does_not_end_the_segment(m):
    old = vol(); del old["volume_type"]
    m.volumes(0, old); m.volumes(1, vol(vtype="ssd")); m.volumes(2, old)
    assert len(m.segments("volume")) == 1
    m.since_always(make(m, volume_type="ssd")["id"], rate_per_unit=40)
    assert m.cost() == 40 * 100 * 48


def test_a_price_of_another_project_is_not_shown(m):
    mine, other = make(m, project_id="p1")["id"], make(m, project_id="p2")["id"]
    who = token()
    seen = {s["id"] for s in m.client.get("/billing/rating-sheets", headers=who).json()}
    assert mine in seen and other not in seen and sheet(m)["id"] in seen
    assert m.client.get(f"/billing/rating-sheets/{mine}", headers=who).status_code == 200
    for path in (f"/billing/rating-sheets/{other}", f"/billing/rating-sheets/{other}/rates"):
        assert m.client.get(path, headers=who).status_code == 404


# ── history ──────────────────────────────────────────────────────────────────

def test_a_planned_price_waits_for_its_time(m):
    sid, then = sheet(m)["id"], NOW + timedelta(days=3)
    got = change(m, sid, rate_per_unit=30, valid_from=then.isoformat())
    assert Decimal(got["rate_per_unit"]) == 25 and [Decimal(u["rate_per_unit"]) for u in got["upcoming"]] == [30]
    got = change(m, sid, rate_per_unit=27)   # what is planned stays planned
    assert Decimal(got["rate_per_unit"]) == 27 and len(got["upcoming"]) == 1
    assert [Decimal(r["rate_per_unit"]) for r in m.client.get(f"/billing/rating-sheets/{sid}/rates", headers=ADMIN).json()] == [30, 27, 25]


def test_a_planned_price_can_be_replaced_and_dropped_but_not_the_past(m):
    sid, then = sheet(m)["id"], NOW + timedelta(days=3)
    change(m, sid, rate_per_unit=30, valid_from=then.isoformat())
    [up] = change(m, sid, rate_per_unit=31, valid_from=then.isoformat())["upcoming"]
    assert Decimal(up["rate_per_unit"]) == 31
    url = f"/billing/rating-sheets/{sid}/rates"
    assert m.client.delete(f"{url}/{up['id']}", headers=ADMIN).status_code == 204
    [first] = m.client.get(url, headers=ADMIN).json()
    assert m.client.delete(f"{url}/{first['id']}", headers=ADMIN).status_code == 409
    assert m.client.delete(f"{url}/999", headers=ADMIN).status_code == 404
    [up] = change(m, sid, rate_per_unit=31, valid_from=then.isoformat())["upcoming"]
    assert m.client.delete(f"/billing/rating-sheets/{sheet(m, 'ram')['id']}/rates/{up['id']}", headers=ADMIN).status_code == 404


def test_a_sheet_that_never_was_goes_with_its_only_price(m):
    s = make(m, project_id="p1", valid_from=(NOW + timedelta(days=3)).isoformat())
    assert not s["is_active"] and len(s["upcoming"]) == 1
    assert m.client.delete(f"/billing/rating-sheets/{s['id']}/rates/{s['upcoming'][0]['id']}", headers=ADMIN).status_code == 204
    assert m.client.get(f"/billing/rating-sheets/{s['id']}", headers=ADMIN).status_code == 404


def test_a_correction_goes_back_to_the_beginning_of_the_month_at_most(m):
    sid = sheet(m)["id"]
    change(m, sid, rate_per_unit=99)
    got = change(m, sid, rate_per_unit=26, valid_from=THIS.isoformat())   # 99 was a mistake: 26 counts from the 1st on
    assert Decimal(got["rate_per_unit"]) == 26
    assert len(m.client.get(f"/billing/rating-sheets/{sid}/rates", headers=ADMIN).json()) == 2
    assert "invoice" in change(m, sid, 422, rate_per_unit=26, valid_from=(THIS - timedelta(seconds=1)).isoformat())["detail"]


# ── what is refused ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("bad", [
    {"rate_per_unit": -1}, {"rate_per_unit": None}, {"rate_per_unit": 10 ** 9 + 1}, {"rate_per_unit": "NaN"}, {"rate_per_unit": "0.00001"},
    {"is_active": None}, {"unit": None}, {"unit": "x" * 33}, {"currency": "USD"}, {"resource_type": "ram"}, {"description": "x" * 256}, {"rate": 5},
    {"tiers": [{"up_to": 100, "rate": 0}, {"up_to": 100, "rate": 1}]}, {"tiers": [{"up_to": 0, "rate": 0}]}, {"tiers": [{"up_to": 5, "rate": -1}]},
])
def test_a_bad_change_is_refused(m, bad):
    sid = sheet(m)["id"]
    change(m, sid, 422, **bad)
    assert Decimal(sheet(m)["rate_per_unit"]) == 25


@pytest.mark.parametrize("bad", [{"rate_per_unit": -1}, {"resource_type": ""}, {"resource_type": "a b"}, {"currency": "USD"}, {"resource_type": "vcpu", "volume_type": "ssd"}, {"project_id": ""}])
def test_a_bad_price_is_refused(m, bad):
    make(m, 422, **{"project_id": "p9", **bad})


def test_there_is_one_active_price_for_a_type_and_scope(m):
    assert "already" in make(m, 409)["detail"]
    first = make(m, project_id="p1")["id"]
    make(m, 409, project_id="p1")
    make(m, 409, project_id="p1", valid_from=(NOW + timedelta(days=9)).isoformat())
    change(m, first, is_active=False)
    second = make(m, project_id="p1")["id"]
    assert str(second) in change(m, first, 409, is_active=True)["detail"]
    make(m, project_id="p2", valid_from=(NOW + timedelta(days=9)).isoformat())
    make(m, 409, project_id="p2")   # one that is planned counts too


def test_tiers_can_be_set_and_taken_away(m):
    sid = sheet(m)["id"]
    assert change(m, sid, tiers=[{"up_to": 100, "rate": 0}])["tiers"] == [{"up_to": "100", "rate": "0"}]
    assert len(change(m, sid, rate_per_unit=30)["tiers"]) == 1   # not named, not changed
    assert change(m, sid, tiers=None)["tiers"] is None


# ── the cloud's currency and tax ─────────────────────────────────────────────

def settings(b, status=200, **body):  # noqa: F811
    r = b.client.patch("/billing/settings", json=body, headers=ADMIN)
    assert r.status_code == status, r.text
    return r.json()


def test_currency_and_tax_are_of_the_whole_cloud(m):
    assert m.client.get("/billing/settings", headers=token()).json() == {"currency": "IDR", "tax_rate": "0.1100"}
    settings(m, currency="USD", tax_rate="0.2")
    m.full(vol(gb=1))
    m.client.post("/billing/invoices/run", headers=INTERNAL)
    settings(m, tax_rate=0)
    [inv] = m.client.get("/billing/invoices", headers=ADMIN).json()
    assert (inv["currency"], Decimal(inv["tax_rate"]), Decimal(inv["tax_amount"])) == ("USD", Decimal("0.2"), 5 * HOURS)
    assert {s["currency"] for s in m.client.get("/billing/rating-sheets", headers=ADMIN).json()} == {"USD"}
    assert m.client.get("/billing/summary/p1", headers=ADMIN).json()["currency"] == "USD"
    assert make(m, project_id="p1")["currency"] == "USD"


@pytest.mark.parametrize("bad", [{"currency": "usd"}, {"currency": "EURO"}, {"currency": None}, {"tax_rate": 11}, {"tax_rate": -0.1}, {"tax_rate": None}, {"tax": 1}])
def test_bad_settings_are_refused(m, bad):
    settings(m, 422, **bad)


def test_the_first_settings_come_from_the_config(billing, monkeypatch):  # noqa: F811
    monkeypatch.setenv("BILLING_CURRENCY", "EUR"); monkeypatch.setenv("BILLING_TAX_RATE", "0.19")
    billing.init_db()
    assert billing.client.get("/billing/settings", headers=token()).json() == {"currency": "EUR", "tax_rate": "0.1900"}
    monkeypatch.setenv("BILLING_CURRENCY", "CHF")   # later it is changed with the API
    billing.init_db()
    assert billing.client.get("/billing/settings", headers=token()).json()["currency"] == "EUR"


def test_records_with_impossible_numbers_are_refused(m):
    rec = {"project_id": "p1", "resource_type": "vcpu", "quantity": 1, "unit": "hour", "rate_per_unit": 1, "period_start": T.isoformat(), "period_end": (T + 60 * MIN).isoformat()}
    for bad in ({"quantity": 10 ** 12}, {"quantity": 10 ** 9, "rate_per_unit": 10 ** 9}, {"period_end": T.isoformat()}, {"rate_per_unit": "NaN"}):
        assert m.client.post("/billing/usage-records", json={**rec, **bad}, headers=ADMIN).status_code == 422, bad
    assert m.client.post("/billing/usage-records", json={**rec, "rate_per_unit": -5}, headers=ADMIN).status_code == 201   # a credit
