"""draft -> issued -> paid, or void; who may do it, which periods there are, and what is handed out."""
import base64
import csv
import io
from datetime import timedelta
from decimal import Decimal

import pytest

from tests.billing.test_monthly_invoices import THIS, api, back, ym  # noqa: F401
from tests.billing.test_policy_gates import INTERNAL, as_who, billing, token  # noqa: F401

ADMIN = token(role="admin")


@pytest.fixture
def inv(api):  # noqa: F811
    """The draft of last month, and do(action, status)."""
    api.init_db()
    api.use("p1", back(1), hours=2)
    api.run()
    [draft] = api.invoices()

    def do(action, status=200, who=ADMIN, id=draft["id"]):
        r = api.client.post(f"/billing/invoices/{id}/{action}", headers=who)
        assert r.status_code == status, r.text
        return r.json()

    api.do, api.draft = do, draft
    return api


def test_an_invoice_is_issued_and_paid(inv):
    got = inv.do("issue")
    assert got["status"] == "issued" and got["issued_at"] and not got["paid_at"]
    got = inv.do("pay")
    assert got["status"] == "paid" and got["paid_at"]


@pytest.mark.parametrize("before, action", [([], "pay"), (["issue"], "issue"), (["issue", "pay"], "issue"), (["issue", "pay"], "pay"), (["void"], "issue"), (["void"], "pay"), (["void"], "void")])
def test_steps_that_make_no_sense_are_refused(inv, before, action):
    for a in before:
        inv.do(a)
    status = inv.invoices()[0]["status"]
    assert status in inv.do(action, 409)["detail"] and inv.invoices()[0]["status"] == status


@pytest.mark.parametrize("before", [[], ["issue"], ["issue", "pay"]])
def test_a_void_invoice_comes_back_only_on_request(inv, before):
    for a in [*before, "void"]:
        inv.do(a)
    assert inv.run() == {"created": 0, "updated": 0}
    r = inv.client.post("/billing/invoices?project_id=p1&" + ym(back(1)), headers=ADMIN)
    assert r.status_code == 201 and r.json()["invoice_number"] != inv.draft["invoice_number"]
    assert sorted(i["status"] for i in inv.invoices()) == ["draft", "void"]
    inv.use("p1", back(1) + timedelta(days=2))   # the new draft is completed like any other
    assert inv.run() == {"created": 0, "updated": 1}


def test_an_issued_invoice_does_not_change(inv):
    inv.do("issue")
    inv.use("p1", back(1) + timedelta(days=2), hours=5)
    assert inv.run() == {"created": 0, "updated": 0} and Decimal(inv.invoices()[0]["subtotal"]) == 200


def test_a_draft_that_misses_usage_is_completed_and_not_issued_unseen(inv):
    inv.use("p1", back(1) + timedelta(days=2), hours=5)
    assert "700" in inv.do("issue", 409)["detail"]
    assert Decimal(inv.do("issue")["subtotal"]) == 700


def test_a_draft_of_a_month_that_is_not_over_is_not_issued(inv):
    with inv.SessionLocal() as db:
        db.get(inv.models.Invoice, inv.draft["id"]).period_end = THIS + timedelta(days=32); db.commit()
    assert "not over" in inv.do("issue", 409)["detail"]


def test_only_admins_make_and_change_invoices(inv):
    for who in (token(), token(domain_admin=True)):
        for action in ("issue", "pay", "void"):
            inv.do(action, 403, who)
        assert inv.client.post("/billing/invoices?" + ym(back(1)), headers=who).status_code == 403
    assert inv.client.get(f"/billing/invoices/{inv.draft['id']}", headers=token()).status_code == 200
    for action in ("issue", "pay", "void"):
        inv.do(action, 404, id=999)


# ── periods ──────────────────────────────────────────────────────────────────

def ask(inv, start, end):
    return inv.client.post("/billing/invoices", params={"project_id": "p1", "period_start": start.isoformat(), "period_end": end.isoformat()}, headers=ADMIN)


def test_an_invoice_is_for_whole_months(inv):
    for start, end in ((back(2) + timedelta(days=1), back(1)), (back(2), back(1) - timedelta(days=1)), (back(1), back(1)), (back(1), back(2)), (back(2), THIS + timedelta(days=32)), (THIS, back(-1))):
        assert ask(inv, start, end).status_code == 422, (start, end)
    assert ask(inv, back(3), back(1)).status_code == 201


def test_without_a_period_it_is_the_last_month(inv):
    inv.use("p2", back(1))
    r = inv.client.post("/billing/invoices?project_id=p2", headers=ADMIN)
    assert r.status_code == 201 and (r.json()["period_start"][:10], r.json()["period_end"][:10]) == (str(back(1).date()), str(THIS.date()))


def test_periods_do_not_overlap(inv):
    r = ask(inv, back(3), THIS)
    assert r.status_code == 409 and inv.draft["invoice_number"] in r.json()["detail"]
    inv.do("void")
    assert ask(inv, back(3), THIS).status_code == 201
    assert inv.run() == {"created": 0, "updated": 0}   # the longer one has the months already
    inv.use("p1", back(2))
    inv.do("void", id=next(i["id"] for i in inv.invoices() if i["status"] == "draft"))
    assert inv.run() == {"created": 1, "updated": 0}   # and then not: only last month had one of its own that is void


# ── what is handed out ───────────────────────────────────────────────────────

@pytest.fixture
def named(inv):
    with inv.SessionLocal() as db:
        item = db.get(inv.models.Invoice, inv.draft["id"]).items[0]
        item.description = '=HYPERLINK("http://x")<img src="http://169.254.169.254/">'; db.commit()
    return inv


def test_csv(named):
    r = named.client.get(f"/billing/invoices/{named.draft['id']}/csv", headers=token())
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv") and named.draft["invoice_number"] + ".csv" in r.headers["content-disposition"]
    [row] = csv.DictReader(io.StringIO(r.text))
    assert (row["invoice_number"], row["resource_id"], Decimal(row["quantity"]), Decimal(row["total"]), row["currency"]) == (named.draft["invoice_number"], "s1", 2, 200, "IDR")
    assert row["description"].startswith("'=")   # a name is no formula
    assert named.client.get(f"/billing/invoices/{named.draft['id']}/csv", headers=token(project_id="p2")).status_code == 404


def test_the_document_escapes_names_and_shows_the_status(named, monkeypatch):
    monkeypatch.setattr(named.invoicing, "WEASYPRINT_AVAILABLE", False)
    html = named.client.post(f"/billing/invoices/{named.draft['id']}/pdf", headers=token()).json()["html"]
    assert "<img" not in html and "&lt;img" in html and "DRAFT" in html and "IDR 222.00" in html and "11%" in html
    named.do("issue")
    assert "DRAFT" not in named.client.post(f"/billing/invoices/{named.draft['id']}/pdf", headers=token()).json()["html"]


def test_the_pdf(named, monkeypatch):
    if not named.invoicing.WEASYPRINT_AVAILABLE:
        pytest.skip("WeasyPrint or Pango is not there")
    url = f"/billing/invoices/{named.draft['id']}/pdf"
    made = named.client.post(url, headers=token()).json()
    assert base64.b64decode(made["pdf_base64"]).startswith(b"%PDF-")
    monkeypatch.setattr(named.invoicing, "PDF_LINES", 0)   # one that is too long for the time of a request
    long = named.client.post(url, headers=token()).json()
    assert "pdf_base64" not in long and "<html" in long["html"] and "more than" in long["note"]


def test_the_pdf_loads_nothing_from_anywhere(named, monkeypatch, tmp_path):
    """Also when a page would ask for it: not a file of the server and not an address that only the server reaches."""
    if not named.invoicing.WEASYPRINT_AVAILABLE:
        pytest.skip("WeasyPrint or Pango is not there")
    asked = []
    monkeypatch.setattr("urllib.request.OpenerDirector.open", lambda self, *a, **k: asked.append(a))
    page = named.invoicing.Environment().from_string('<img src="file:///etc/hostname"><img src="http://169.254.169.254/"><link rel=stylesheet href="http://x/">')
    monkeypatch.setattr(named.invoicing, "PAGE", page)
    assert "pdf_base64" in named.client.post(f"/billing/invoices/{named.draft['id']}/pdf", headers=token()).json()
    assert asked == []


def test_amounts_are_whole_cents_that_add_up(inv):
    inv.use("p3", back(1), hours=3, cost="0.3333")
    inv.run()
    [i] = inv.invoices("p3")
    assert [Decimal(i[k]) for k in ("subtotal", "tax_amount", "total")] == [Decimal("1.00"), Decimal("0.11"), Decimal("1.11")]
    assert inv.run() == {"created": 0, "updated": 0}
