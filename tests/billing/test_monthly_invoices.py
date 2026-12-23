"""The invoices of all finished months, made from the usage; and usage is kept until it is on one."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from tests.billing.test_policy_gates import INTERNAL, as_who, billing, token  # noqa: F401

NOW = datetime.now(timezone.utc)
THIS = NOW.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def back(n):
    """The first day of the month that is n months ago."""
    y, m = divmod(THIS.year * 12 + THIS.month - 1 - n, 12)
    return THIS.replace(year=y, month=m + 1)


def ym(start):
    return f"year={start.year}&month={start.month}"


@pytest.fixture
def api(billing):  # noqa: F811
    def use(project, start, hours=1, rid="s1", cost="100", created=None, rtype="vcpu"):
        with billing.SessionLocal() as db:
            for h in range(hours):
                t = start + timedelta(hours=h)
                db.add(billing.models.UsageRecord(
                    project_id=project, resource_type=rtype, resource_id=rid, quantity=1, unit="hour", rate_per_unit=Decimal(cost),
                    total_cost=Decimal(cost), period_start=t, period_end=t + timedelta(hours=1), created_at=created or t + timedelta(hours=1)))
            db.commit()

    def invoices(project=None):
        q = f"&project_id={project}" if project else ""
        return billing.client.get(f"/billing/invoices?limit=1000{q}", headers=token(role="admin")).json()

    def run(query=""):
        r = billing.client.post(f"/billing/invoices/run{query}", headers=INTERNAL)
        assert r.status_code == 200, r.text
        return r.json()

    billing.use, billing.invoices, billing.run = use, invoices, run
    return billing


def test_every_project_with_usage_gets_the_invoice_of_the_month(api):
    for i in range(120):   # more than one page of projects; the billing service asks nobody which projects exist
        api.use(f"p{i}", back(1))
    assert api.run() == {"created": 120, "updated": 0}
    made = api.invoices()
    assert {i["project_id"] for i in made} == {f"p{i}" for i in range(120)}
    assert len({i["invoice_number"] for i in made}) == 120
    assert {i["period_start"][:10] for i in made} == {back(1).date().isoformat()} and {i["period_end"][:10] for i in made} == {THIS.date().isoformat()}
    assert api.run() == {"created": 0, "updated": 0}


def test_missed_months_are_made_up_for_and_the_running_month_waits(api):
    for start in (back(4), back(2), back(1), THIS):
        api.use("p1", start)
    assert api.run() == {"created": 3, "updated": 0}
    assert sorted(i["period_start"][:10] for i in api.invoices()) == sorted(b.date().isoformat() for b in (back(4), back(2), back(1)))


def test_the_run_can_stop_at_a_month(api):
    api.use("p1", back(2)); api.use("p1", back(1))
    assert api.run("?" + ym(back(2))) == {"created": 1, "updated": 0}
    assert [i["period_start"][:10] for i in api.invoices()] == [back(2).date().isoformat()]
    assert api.client.post("/billing/invoices/run?" + ym(THIS), headers=INTERNAL).status_code == 422
    assert api.client.post(f"/billing/invoices/run?year={THIS.year}", headers=INTERNAL).status_code == 422


def test_usage_of_the_last_hour_of_a_month_belongs_to_that_month_only(api):
    api.use("p1", back(1) - timedelta(hours=1), hours=2)
    api.run()
    assert [Decimal(i["subtotal"]) for i in api.invoices()] == [100, 100]


def test_an_invoice_has_one_line_for_each_resource_and_rate(api):
    api.use("p1", back(1), hours=48)
    api.use("p1", back(1), hours=10, rid="s2")
    api.use("p1", back(1) + timedelta(hours=48), hours=2, cost="150")   # the rate changed
    api.run()
    got = api.client.get(f"/billing/invoices/{api.invoices()[0]['id']}", headers=token(role="admin")).json()
    assert [(i["resource_id"], Decimal(i["quantity"]), Decimal(i["rate_per_unit"]), Decimal(i["total"])) for i in got["items"]] == [
        ("s1", 48, 100, 4800), ("s1", 2, 150, 300), ("s2", 10, 100, 1000)]
    assert Decimal(got["subtotal"]) == 6100 and Decimal(got["total"]) == Decimal("6771")


def test_a_month_that_is_not_over_is_refused(api):
    api.use("p1", THIS)
    r = api.client.post("/billing/invoices?project_id=p1&" + ym(THIS), headers=token(role="admin"))
    assert r.status_code == 422 and "not over" in r.json()["detail"]
    assert api.invoices() == []


def early(api, project="p1", status="draft"):
    """An invoice of 1.0.34 or older: made in the middle of its month, from the usage until then."""
    api.use(project, back(1), hours=2)
    with api.SessionLocal() as db:
        at = back(1) + timedelta(hours=3)
        db.add(api.models.Invoice(invoice_number="INV-OLD-0001", project_id=project, period_start=back(1), period_end=THIS, status=status,
                           subtotal=200, tax_rate=Decimal("0.11"), tax_amount=22, total=222, created_at=at, updated_at=at))
        db.commit()
    api.use(project, back(1) + timedelta(hours=2), hours=5)


def test_a_draft_that_was_made_too_early_is_completed_under_its_number(api):
    early(api)
    assert api.run() == {"created": 0, "updated": 1}
    [inv] = api.invoices()
    assert (inv["invoice_number"], Decimal(inv["subtotal"]), Decimal(inv["total"])) == ("INV-OLD-0001", 700, 777)
    assert len(api.client.get(f"/billing/invoices/{inv['id']}", headers=token(role="admin")).json()["items"]) == 1
    assert api.run() == {"created": 0, "updated": 0}


def test_a_request_completes_a_draft_that_was_made_too_early(api):
    early(api)
    r = api.client.post("/billing/invoices?" + ym(back(1)), headers=token(role="admin"))
    assert r.status_code == 201 and r.json()["invoice_number"] == "INV-OLD-0001" and Decimal(r.json()["subtotal"]) == 700
    assert api.client.post("/billing/invoices?" + ym(back(1)), headers=token(role="admin")).status_code == 409


def test_the_early_invoice_of_a_domain_is_completed_too(api, monkeypatch):
    monkeypatch.setattr("shared.domain.domain_projects", lambda d: ["p1", "p2"])
    early(api, "domain:d1")
    for p in ("p1", "p2"):
        api.use(p, back(1), hours=4)
    r = api.client.post("/billing/invoices?domain_id=d1&" + ym(back(1)), headers=token(role="admin"))
    assert r.status_code == 201 and Decimal(r.json()["subtotal"]) == 800


def test_an_invoice_that_is_no_draft_is_left_alone(api):
    early(api, status="paid")
    assert api.run() == {"created": 0, "updated": 0}
    assert Decimal(api.invoices()[0]["subtotal"]) == 200
    assert api.client.post("/billing/invoices?" + ym(back(1)), headers=token(role="admin")).status_code == 409


def test_usage_that_arrives_late_is_added(api):
    api.use("p1", back(1))
    api.run()
    api.use("p1", THIS - timedelta(hours=1), created=datetime.now(timezone.utc) + timedelta(seconds=5))
    assert api.run() == {"created": 0, "updated": 1}
    assert Decimal(api.invoices()[0]["subtotal"]) == 200


def test_an_invoice_never_shrinks_when_its_usage_was_cleaned_up(api):
    api.use("p1", back(1), hours=5)
    api.run()
    with api.SessionLocal() as db:
        db.execute(api.delete(api.models.UsageRecord)); db.commit()
    api.use("p1", back(1), created=datetime.now(timezone.utc) + timedelta(seconds=5))
    assert api.run() == {"created": 0, "updated": 0}
    assert Decimal(api.invoices()[0]["subtotal"]) == 500


def test_cleanup_makes_the_invoice_first(api):
    api.use("p1", back(5), hours=3)
    r = api.client.post("/billing/cleanup?days=90", headers=INTERNAL)
    assert r.json() == {"deleted": 3}
    [inv] = api.invoices()
    assert Decimal(inv["subtotal"]) == 300 and inv["period_start"][:10] == back(5).date().isoformat()


def test_cleanup_never_cuts_a_month_in_two_nor_touches_the_running_one(api):
    api.use("p1", back(1)); api.use("p1", THIS - timedelta(hours=1)); api.use("p1", THIS)
    days = (NOW - back(1)).days - 3   # reaches into the last month
    assert api.client.post(f"/billing/cleanup?days={max(days, 1)}", headers=INTERNAL).json()["deleted"] in (0, 2)
    with api.SessionLocal() as db:
        left = {str(r.period_start)[:10] for r in db.execute(api.select(api.models.UsageRecord)).scalars()}
    assert THIS.date().isoformat() in left and len(left) in (1, 3)
    assert api.client.post(f"/billing/cleanup?days={(NOW - back(1)).days + 1}", headers=INTERNAL).json()["deleted"] == 0


def test_numbers_go_on_after_the_highest_one(api):
    day = datetime.now(timezone.utc).strftime("%Y%m%d")
    with api.SessionLocal() as db:
        for n in ("0007", "9999", "10000"):
            db.add(api.models.Invoice(invoice_number=f"INV-{day}-{n}", project_id="x", period_start=back(9), period_end=back(8))); db.commit()
    api.use("p1", back(1))
    api.run()
    assert api.invoices("p1")[0]["invoice_number"] == f"INV-{day}-10001"


def test_only_an_admin_or_a_service_makes_the_invoices_of_all(api):
    for who in (token(), token(domain_admin=True)):
        assert api.client.post("/billing/invoices/run", headers=who).status_code == 403
    assert api.client.post("/billing/invoices/run", headers=token(role="admin")).status_code == 200
