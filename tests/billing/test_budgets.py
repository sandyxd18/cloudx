"""Budgets: a limit for the costs of a month, and one warning for each threshold."""
import hashlib
import hmac
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from json import loads
from types import SimpleNamespace

import pytest

from tests.billing.test_costs import ADMIN, DAY, DAYS, c, m  # noqa: F401
from tests.billing.test_monthly_invoices import back
from tests.billing.test_policy_gates import INTERNAL, as_who, billing, token  # noqa: F401
from tests.billing.test_prices import b, vol  # noqa: F401
from tests.webhook_server import webhook_server

MEMBER, OTHER = token(), token(project_id="p2")


@pytest.fixture
def hook(c, monkeypatch):  # noqa: F811
    with webhook_server(monkeypatch) as h:
        yield h


@pytest.fixture
def g(c, monkeypatch):  # noqa: F811
    """`g.on(day)`: the volume of 100 GB is there until then, and the budgets are checked. `g.sent`: what went to topics."""
    def on(day, *volumes):
        c.at(day)
        monkeypatch.setattr(c.budgets, "now", lambda: back(1) + timedelta(days=day))
        monkeypatch.setattr(c.notify, "now", lambda: back(1) + timedelta(days=day))
        c.volumes(day, *(volumes or [vol()]))
        r = c.client.post("/billing/budgets/check", headers=INTERNAL)
        assert r.status_code == 200, r.text
        return r.json()["warnings"]

    def make(who=MEMBER, status=201, **body):
        r = c.client.post("/billing/budgets", headers=who, json={"name": "monthly", "amount": 10 * DAY, **body})
        assert r.status_code == status, r.text
        return r.json()

    def show(budget, who=MEMBER, status=200):
        r = c.client.get(f"/billing/budgets/{budget['id']}", headers=who)
        assert r.status_code == status, r.text
        return r.json()

    def change(budget, who=MEMBER, status=200, **body):
        r = c.client.patch(f"/billing/budgets/{budget['id']}", headers=who, json=body)
        assert r.status_code == status, r.text
        return r.json()

    c.sent, c.answer, c.down = [], (201, {}), False

    def request(method, service, path, headers=None, json=None, timeout=None):
        assert service == "messaging"
        if c.down:
            raise c.notify.catalog.requests.ConnectionError("down")
        project = loads(headers["X-Caller-Claims"])["project_id"]
        reply = lambda status, body=None: SimpleNamespace(status_code=status, ok=status < 400, json=lambda: body, text=str(body))   # noqa: E731
        if method == "POST":
            c.sent.append((path, project, json["messages"][0]["body"]))
            return reply(*c.answer)
        return reply(200, {"id": "t1", "name": "news"}) if path in ("/topics/news", "/topics/t1") and project == "p1" else reply(404)
    monkeypatch.setattr(c.notify.catalog, "request", request)
    c.volumes(0, vol())
    c.on, c.make, c.show, c.change = on, make, show, change
    c.reached = lambda budget: [r["threshold"] for r in show(budget)["reached"]]
    c.results = lambda budget: [(d["type"], d["threshold"], d["status"], d["attempts"]) for d in c.client.get(f"/billing/budgets/{budget['id']}/deliveries", headers=ADMIN).json()]
    return c


def D(x):
    return Decimal(str(x))


# ── warnings ─────────────────────────────────────────────────────────────────

def test_a_small_budget_that_is_exceeded_calls_the_webhook_once(g, hook):
    a = g.make(amount=1, notifications=[{"type": "webhook", "url": hook.url}])
    secret = a["notifications"][0]["secret"]
    assert (g.on(3), g.on(4), g.on(5)) == (1, 0, 0)
    assert g.notify.run_once() == 1 and g.notify.run_once() == 0
    (headers, raw), = hook.got
    body = json.loads(raw)
    assert headers["X-CloudX-Signature"] == "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    assert headers["X-CloudX-Event-Type"] == "billing.budget.threshold_reached" and headers["X-CloudX-Delivery-ID"] == body["delivery_id"]
    assert (body["budget_id"], body["name"], body["project_id"], body["domain_id"], body["month"]) == (a["id"], "monthly", "p1", None, f"{back(1):%Y-%m}")
    assert (body["threshold"], body["basis"], D(body["cost"]), D(body["amount"]), body["currency"], body["percent"]) == (100, "actual", 3 * DAY, 1, "IDR", 3 * DAY * 100)
    assert g.reached(a) == [50, 80, 100] and g.results(a) == [("webhook", 100, "success", 1)]


def test_each_threshold_warns_once(g, hook):
    a = g.make(notifications=[{"type": "webhook", "url": hook.url}])
    assert [g.on(d) for d in (4, 5, 6, 8, 9, 10, 12)] == [0, 1, 0, 1, 0, 1, 0]
    g.notify.run_once()
    assert [json.loads(raw)["threshold"] for _, raw in hook.got] == [50, 80, 100]
    s = g.show(a)
    assert (D(s["cost"]), s["percent"], [(r["threshold"], D(r["cost"])) for r in s["reached"]]) == (12 * DAY, 120, [(50, 5 * DAY), (80, 8 * DAY), (100, 10 * DAY)])


def test_a_percent_is_not_rounded_up(g):
    a = g.make(amount=10 * DAY + 1)
    assert g.on(10) == 1 and g.reached(a) == [50, 80] and g.show(a)["percent"] == 99.9


def test_a_forecast_warns_early(g):
    a = g.make(amount=DAYS * DAY, basis="forecast")
    assert g.on(1) == 1 and g.reached(a) == [50, 80, 100]
    s = g.show(a)
    assert (D(s["cost"]), D(s["forecast"]), s["percent"]) == (DAY, DAYS * DAY, 100)


def test_a_new_month_begins_anew(g, monkeypatch):
    a = g.make(amount=1)
    g.on(3)
    start = back(0) + timedelta(minutes=1)
    monkeypatch.setattr(g.budgets, "now", lambda: start)
    assert g.show(a)["reached"] == []
    g.record(back(0), 5)
    assert g.client.post("/billing/budgets/check", headers=INTERNAL).json() == {"warnings": 1}
    assert g.reached(a) == [50, 80, 100]


def test_a_budget_counts_its_project_only(g):
    a, other = g.make(), g.make(OTHER)
    g.on(5)
    assert g.reached(a) == [50] and g.show(other, OTHER)["reached"] == [] and D(g.show(other, OTHER)["cost"]) == 0


def test_the_budget_of_a_domain(g, monkeypatch):
    import shared.domain
    monkeypatch.setattr(shared.domain, "domain_projects", lambda d: ["p1", "p2"] if d == "d1" else [])
    monkeypatch.setattr(g.budgets, "domain_projects", lambda d: ["p1", "p2"] if d == "d1" else [])
    boss = token(domain_admin=True)
    g.make(MEMBER, 403, domain_id="d1"); g.make(boss, 403, domain_id="d2"); g.make(boss, 422, domain_id="d1", project_id="p1")
    a = g.make(boss, domain_id="d1")
    assert (a["project_id"], a["domain_id"]) == (None, "d1")
    assert g.on(4, vol(), vol("v2", project="p2")) == 0
    assert g.on(5, vol(), vol("v2", project="p2")) == 1
    assert D(g.show(a, boss)["cost"]) == 6 * DAY and [r["threshold"] for r in g.show(a, boss)["reached"]] == [50]
    g.show(a, MEMBER, 404)
    assert g.client.get("/billing/budgets", headers=MEMBER).json() == [] and len(g.client.get("/billing/budgets", headers=boss).json()) == 1
    alone = token(domain_admin=True, scope_type="domain", project_id=None)
    assert g.make(alone, name="own")["domain_id"] == "d1"


# ── changes ──────────────────────────────────────────────────────────────────

def test_another_amount_warns_anew(g):
    a = g.make()
    g.on(5)
    g.change(a, name="other", thresholds=[50, 90])
    assert g.on(6) == 0 and g.show(a)["thresholds"] == [50, 90]
    g.change(a, amount=5 * DAY)
    assert g.reached(a) == [] and g.on(7) == 1 and g.reached(a) == [50, 90]
    g.change(a, amount=5 * DAY, basis="actual")   # as it was
    assert g.reached(a) == [50, 90]
    g.change(a, basis="forecast")
    assert g.reached(a) == [] and g.on(7) == 1


def test_a_notification_that_stays_keeps_its_secret(g, hook):
    a = g.make(notifications=[{"type": "webhook", "url": hook.url}])
    n = a["notifications"][0]
    assert "secret" not in g.show(a)["notifications"][0]
    changed = g.change(a, notifications=[{"id": n["id"], "type": "webhook", "url": hook.url + "2"}, {"type": "topic", "topic": "news"}])["notifications"]
    assert "secret" not in changed[0] and changed[0]["id"] == n["id"] and changed[1]["topic_id"] == "t1"
    g.on(5); g.notify.run_once()
    (headers, raw), = hook.got
    assert headers["X-CloudX-Signature"] == "sha256=" + hmac.new(n["secret"].encode(), raw, hashlib.sha256).hexdigest()
    g.change(a, status=404, notifications=[{"id": "nope", "type": "webhook", "url": hook.url}])
    assert g.change(a, notifications=[])["notifications"] == []


def test_a_deleted_budget_is_silent(g, hook):
    a = g.make(amount=1, notifications=[{"type": "webhook", "url": hook.url}])
    g.on(3)
    assert g.client.delete(f"/billing/budgets/{a['id']}", headers=OTHER).status_code == 404
    assert g.client.delete(f"/billing/budgets/{a['id']}", headers=MEMBER).status_code == 204
    assert g.notify.run_once() == 0 and g.on(4) == 0 and hook.got == []
    g.show(a, status=404)


# ── deliveries ───────────────────────────────────────────────────────────────

def test_a_topic(g):
    a = g.make(notifications=[{"type": "topic", "topic": "news"}])
    g.on(5); g.notify.run_once()
    (path, project, body), = g.sent
    assert (path, project, body["threshold"], body["budget_id"]) == ("/topics/t1/messages", "p1", 50, a["id"]) and g.results(a) == [("topic", 50, "success", 1)]


@pytest.mark.parametrize("answer, down, then", [((500, {}), False, "pending"), ((429, {}), False, "pending"), ((404, {"detail": "no topic"}), False, "failed"), ((201, {}), True, "pending")])
def test_a_topic_that_does_not_take_it(g, answer, down, then):
    a = g.make(notifications=[{"type": "topic", "topic": "news"}])
    g.answer, g.down = answer, down
    g.on(5); g.notify.run_once()
    assert g.results(a) == [("topic", 50, then, 1)]


def test_a_webhook_that_fails_is_tried_again(g, hook, monkeypatch):
    a = g.make(notifications=[{"type": "webhook", "url": hook.url}])
    g.on(5)
    hook.status = 500
    for at in (0, 11, 72, 373, 2174, 9000):
        monkeypatch.setattr(g.notify, "now", lambda: back(1) + timedelta(days=5, seconds=at))
        g.notify.run_once()
    assert len(hook.got) == 5 and g.results(a) == [("webhook", 50, "failed", 5)]


def test_a_sender_that_died_is_replaced(g, hook, monkeypatch):
    a = g.make(notifications=[{"type": "webhook", "url": hook.url}])
    g.on(5)
    job, = g.notify.pick(10)
    assert g.notify.pick(10) == [] == g.notify.pick(0)
    monkeypatch.setattr(g.notify, "now", lambda: back(1) + timedelta(days=5, seconds=91))
    again, = g.notify.pick(10)
    g.notify.finish(job, "success", 200, None)   # too late, it has another holder
    assert g.results(a) == [("webhook", 50, "pending", 0)]
    g.notify.deliver(again)
    assert len(hook.got) == 1 and g.results(a) == [("webhook", 50, "success", 1)]


def test_cleanup_forgets_old_results(g, hook):
    a = g.make(notifications=[{"type": "webhook", "url": hook.url}])
    g.on(5); g.notify.run_once()
    with g.SessionLocal() as db:
        d = db.scalar(g.select(g.models.BudgetDelivery)); d.created_at = back(3); d.status = "pending"; db.commit()
    assert g.client.post("/billing/cleanup?days=60", headers=INTERNAL).status_code == 200
    assert len(g.results(a)) == 1   # not sent yet
    with g.SessionLocal() as db:
        db.scalar(g.select(g.models.BudgetDelivery)).status = "success"
        db.scalar(g.select(g.models.BudgetWarning)).month = (datetime.now(timezone.utc) - timedelta(days=60)).date().replace(day=1); db.commit()
    assert g.client.post("/billing/cleanup?days=60", headers=INTERNAL).status_code == 200
    with g.SessionLocal() as db:
        assert db.scalar(g.select(g.models.BudgetWarning))   # of the first month that is kept
        db.scalar(g.select(g.models.BudgetWarning)).month = back(5).date(); db.commit()
    assert g.client.post("/billing/cleanup?days=60", headers=INTERNAL).status_code == 200
    assert g.results(a) == []
    with g.SessionLocal() as db:
        assert db.scalars(g.select(g.models.BudgetWarning)).all() == []


# ── what is refused, and who sees what ───────────────────────────────────────

@pytest.mark.parametrize("body", [
    {"amount": 0}, {"amount": -1}, {"amount": None}, {"amount": "1e30"}, {"name": ""}, {"name": " "}, {"name": "a\x00"}, {"thresholds": []}, {"thresholds": [0]}, {"thresholds": [1001]},
    {"thresholds": [50.5]}, {"thresholds": list(range(1, 12))}, {"basis": "guess"}, {"other": 1}, {"notifications": [{"type": "webhook"}]},
    {"notifications": [{"type": "topic", "topic": "news", "url": "https://example.org"}]}, {"notifications": [{"type": "topic", "topic": "../x"}]},
    {"notifications": [{"type": "webhook", "url": "http://10.0.0.1/"}]}, {"notifications": [{"type": "webhook", "url": "ftp://example.org"}]}])
def test_what_is_no_budget(g, body):
    g.make(status=422, **body)
    if "project_id" not in body:
        g.change(g.make(), status=422, **body)


def test_thresholds_are_sorted_and_there_once(g):
    assert g.make(thresholds=[80, 50, 80])["thresholds"] == [50, 80]


def test_a_topic_that_is_not_there(g):
    g.make(status=404, notifications=[{"type": "topic", "topic": "nope"}])
    g.make(OTHER, 404, notifications=[{"type": "topic", "topic": "news"}])
    g.down = True
    g.make(status=503, notifications=[{"type": "topic", "topic": "news"}])


def test_the_number_of_budgets_is_limited(g, monkeypatch):
    monkeypatch.setattr(g.budgets, "MAX_BUDGETS", 2)
    g.make(); g.make(); g.make(status=413)
    g.make(OTHER)


def test_who_sees_and_changes_what(g):
    a = g.make()
    g.make(MEMBER, 403, project_id="p2")
    assert g.make(ADMIN, project_id="p2")["project_id"] == "p2"
    g.show(a, OTHER, 404); g.change(a, OTHER, 404, name="x")
    assert g.client.get(f"/billing/budgets/{a['id']}/deliveries", headers=OTHER).status_code == 404
    seen = lambda who, q="": [x["project_id"] for x in g.client.get(f"/billing/budgets{q}", headers=who).json()]   # noqa: E731
    assert (seen(MEMBER), seen(OTHER), seen(ADMIN), seen(ADMIN, "?project_id=p2")) == (["p1"], ["p2"], ["p1", "p2"], ["p2"])
    g.change(a, status=422); g.change(a, status=422, project_id="p2")
    assert g.client.post("/billing/budgets/check", headers=MEMBER).status_code == 403
