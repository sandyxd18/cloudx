"""The rounds of billing-worker: what fails is tried again soon and its hours are made up for."""
from datetime import datetime, timedelta, timezone

import pytest

from services.billing_worker.app import main as w

H = datetime(2026, 11, 1, 10, tzinfo=timezone.utc)   # the round at 11:00:05 bills 10:00-11:00


def srv(rid="s1", **kw):
    return {"id": rid, "project_id": "p", "status": "ACTIVE", "vcpus": 1, "ram_mb": 1024, "created_at": "2026-10-01T00:00:00", **kw}


VOL = {"id": "v1", "project_id": "p", "status": "available", "size_gb": 10, "created_at": "2026-10-01T00:00:00"}


@pytest.fixture
def world(monkeypatch, tmp_path):
    class World:
        now, sent, up = H + timedelta(hours=1, seconds=5), [], True
        lists = {"servers": [srv()], "volumes": [VOL], "fips": [], "lbs": []}
        deleted = {}

        def hours(self, kind="vcpu"):
            """The hours that billing-api got for a kind, and how much for each."""
            return {r["period_start"][11:13]: float(r["quantity"]) for r in self.sent if r["resource_type"] == kind}

        def round(self, **later):
            self.now += timedelta(**later)
            return w.aggregate_usage()

    x = World()
    x.sent, x.lists, x.deleted = [], dict(World.lists), {}
    monkeypatch.setattr(w, "STATE_FILE", str(tmp_path / "seen.json"))
    monkeypatch.setattr(w.time, "time", lambda: x.now.timestamp())
    monkeypatch.setattr(w, "_get_active_servers", lambda: x.lists["servers"])
    monkeypatch.setattr(w, "_get_volumes", lambda: x.lists["volumes"])
    monkeypatch.setattr(w, "_get_floating_ips", lambda: x.lists["fips"])
    monkeypatch.setattr(w, "_get_load_balancers", lambda: x.lists["lbs"])
    monkeypatch.setattr(w, "_event_api_resolvable", lambda old, now: True)
    monkeypatch.setattr(w, "_lookup_deleted_at", lambda rid: x.deleted.get(rid))
    monkeypatch.setattr(w, "_send_usage_records", lambda recs: bool(x.up and (x.sent.extend(recs) or True)))
    return x


def test_a_round_that_succeeds_bills_the_hour_once(world):
    assert world.round() is True
    assert world.hours() == {"10": 1}
    assert world.round(minutes=10) is True and len(world.sent) == 3   # a restart in the same hour sends nothing again


def test_what_could_not_be_listed_is_billed_later_and_the_rest_not_twice(world):
    world.lists["servers"] = None
    assert world.round() is False
    assert world.hours() == {} and world.hours("volume") == {"10": 10}
    world.lists["servers"] = [srv()]
    assert world.round(minutes=1) is True
    assert world.hours() == {"10": 1} and len(world.sent) == 3


def test_hours_are_made_up_for_after_an_outage(world):
    world.round()
    world.lists = dict.fromkeys(world.lists)
    assert world.round(hours=1) is False and world.round(hours=1) is False
    world.lists = {"servers": [srv(), srv("new", created_at="2026-11-01T12:30:00")], "volumes": [VOL], "fips": [], "lbs": []}
    assert world.round(hours=1) is True
    assert world.hours("volume") == {"10": 10, "11": 10, "12": 10, "13": 10}
    new = {r["period_start"][11:13]: float(r["quantity"]) for r in world.sent if r["resource_id"] == "new" and r["resource_type"] == "vcpu"}
    assert new == {"12": 0.5, "13": 1}


def test_a_server_deleted_in_an_outage_is_billed_until_its_end(world):
    world.round()
    world.lists["servers"] = []
    world.deleted["s1"] = "2026-11-01T12:15:00+00:00"
    assert world.round(hours=3) is True
    assert world.hours() == {"10": 1, "11": 1, "12": 0.25}


def test_a_batch_that_did_not_arrive_is_sent_again(world):
    world.up = False
    assert world.round() is False
    world.up = True
    assert world.round(minutes=1) is True and world.hours() == {"10": 1}


def test_a_long_outage_is_made_up_for_one_day_only(world):
    world.round()
    del world.sent[:]
    assert world.round(days=3) is True
    assert len([r for r in world.sent if r["resource_type"] == "vcpu"]) == 24


def test_the_state_file_of_an_older_worker_is_read(world):
    w._save_state({"servers": {"gone": srv("gone")}, "volumes": {}, "fips": {}, "lbs": {}})
    assert world.round() is True
    assert {r["resource_id"]: float(r["quantity"]) for r in world.sent if r["resource_type"] == "vcpu"} == {"s1": 1, "gone": 0.5}


# ── the loop ─────────────────────────────────────────────────────────────────

class Stop(BaseException):
    pass


@pytest.fixture
def loop(monkeypatch):
    log, clock = [], [H.timestamp() + 1800]

    def run(rounds, answers, invoices=True):
        answers = iter(answers)

        def sleep(s):
            log.append(round(s)); clock[0] += s
            if sum(isinstance(e, int) for e in log) == rounds:
                raise Stop

        monkeypatch.setattr(w.time, "time", lambda: clock[0])
        monkeypatch.setattr(w.time, "sleep", sleep)
        monkeypatch.setattr(w, "aggregate_usage", lambda: next(answers))
        monkeypatch.setattr(w, "_make_invoices", lambda: log.append("invoices") or invoices)
        monkeypatch.setattr(w, "_cleanup_old_records", lambda: log.append("cleanup"))
        with pytest.raises(Stop):
            w.main_loop()
        return log
    return run


def test_rounds_start_right_after_each_hour(loop):
    log = loop(3, [True] * 3)
    assert [e for e in log if isinstance(e, int)] == [1805, 3600, 3600]
    assert log.count("invoices") == 3 and log.count("cleanup") == 1


def test_a_failed_round_is_tried_again_after_a_minute_and_then_less_often(loop):
    waits = [e for e in loop(8, [False] * 7 + [True]) if isinstance(e, int)]
    assert waits[:4] == [60, 120, 240, 480] and max(waits[:7]) <= 900 and waits[7] <= 3605


def test_without_the_invoices_nothing_is_cleaned_up_and_they_are_tried_again_soon(loop):
    assert loop(2, [True] * 2, invoices=False) == ["invoices", 60, "invoices", 120]


# ── the request for the invoices ─────────────────────────────────────────────

@pytest.mark.parametrize("now, day, month", [
    ((2026, 11, 1), 1, (2026, 10)), ((2026, 11, 20), 1, (2026, 10)), ((2027, 1, 3), 1, (2026, 12)),
    ((2026, 11, 4), 5, (2026, 9)), ((2026, 11, 5), 5, (2026, 10)), ((2027, 1, 4), 5, (2026, 11)),
])
def test_the_invoices_are_asked_for_up_to_the_last_month(monkeypatch, now, day, month):
    asked = []

    class R:
        status_code, text = 200, ""
        def json(self): return {"created": 1, "updated": 0}

    monkeypatch.setattr(w.time, "time", lambda: datetime(*now, 0, 0, 5, tzinfo=timezone.utc).timestamp())
    monkeypatch.setattr(w, "INVOICE_GENERATION_DAY", day)
    monkeypatch.setattr(w, "_billing_api", lambda: "http://b")
    monkeypatch.setattr(w, "_request", lambda method, url, **kw: asked.append((method, url, kw["params"])) or R())
    assert w._make_invoices() is True
    assert asked == [("POST", "http://b/billing/invoices/run", {"year": month[0], "month": month[1]})]


def test_an_older_billing_api_is_no_success(monkeypatch):
    class R:
        status_code, text = 405, "Method Not Allowed"
    monkeypatch.setattr(w, "_billing_api", lambda: "http://b")
    monkeypatch.setattr(w, "_request", lambda *a, **kw: R())
    assert w._make_invoices() is False
