"""billing-worker: what counts as used, and rounds that lose nothing."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from services.billing_worker.app import main as w
from shared import catalog


# ── what a resource uses ─────────────────────────────────────────────────────

@pytest.mark.parametrize("status, billed", [
    ("ACTIVE", True), ("PAUSED", True), ("REBOOT", True), ("RESIZE", True), ("VERIFY_RESIZE", True), ("MIGRATING", True), ("RESCUE", True),
    ("SHUTOFF", False), ("SUSPENDED", False), ("SHELVED_OFFLOADED", False), ("BUILD", False), ("ERROR", False), ("DELETING", False)])
def test_a_server_pays_while_it_holds_its_host(status, billed):
    assert w._server({"status": status, "vcpus": 2, "ram_mb": 1536}) == ({"vcpu": 2, "ram": 1.5} if billed else {})


@pytest.mark.parametrize("status, usage", [
    ("available", {"volume": 7}), ("in-use", {"volume": 7}), ("extending", {"volume": 7}), ("migrating", {"volume": 7}), ("backing-up", {"volume": 7}),
    ("creating", {}), ("deleting", {}), ("error", None), ("error_deleting", None)])
def test_a_volume_pays_while_it_is_there(status, usage):
    assert w.KINDS["volume"].usage({"status": status, "size_gb": 7}) == usage


def test_the_other_kinds():
    use = {k: v.usage for k, v in w.KINDS.items()}
    assert use["snapshot"]({"status": "available", "size_gb": 3}) == {"snapshot": 3} and use["backup"]({"status": "restoring", "size_gb": 3}) == {"backup": 3}
    assert use["share"]({"status": "extending", "size_gb": 3}) == {"share": 3}
    assert use["floating_ip"]({"port_id": "p"}) == {"floating_ip": 1} and use["floating_ip"]({"port_id": None}) == {}
    lb = {"provisioning_status": "ACTIVE"}
    assert [use["load_balancer"]({**lb, "lb_type": t}) for t in ("ALB", "nlb", None)] == [{"load_balancer_alb": 1}, {"load_balancer_nlb": 1}, {"load_balancer": 1}]
    assert use["load_balancer"]({"provisioning_status": "ERROR"}) is None and use["load_balancer"]({"provisioning_status": "PENDING_CREATE"}) == {}
    assert use["image"]({"status": "ACTIVE", "size": 3 * 2 ** 29}) == {"image": 1.5} and use["image"]({"status": "deactivated", "size": 1}) is None
    assert use["bucket"]({"bytes": 5 * 2 ** 30 + 1}) == {"object_storage": 5}
    assert use["container"]({"status": "running", "cpu": 0.5, "memory_mb": 512}) == {"container_vcpu": 0.5, "container_ram": 0.5}
    assert use["container"]({"status": "stopped", "cpu": 1, "memory_mb": 1}) == {}
    assert use["lease"]({"vcpus": 4, "ram_mb": 1536}) == {"vcpu": 4, "ram": 1.5}


# ── rounds ───────────────────────────────────────────────────────────────────

ITEM = {"id": "x", "project_id": "p", "name": "n", "status": "ACTIVE", "vcpus": 1, "ram_mb": 1024, "created_at": "2026-12-01T00:00:00"}


@pytest.fixture
def cloud(monkeypatch):
    """The other services: `lists` by path, `seen` as billing-api has it; posts are kept in `posted`."""
    c = SimpleNamespace(lists={}, seen={}, posted={}, asked=[], refuse=None, down=set())

    def answer(body, status=200):
        def check():
            if status >= 400:
                raise w.requests.HTTPError(f"{status}")
        return SimpleNamespace(status_code=status, text=str(body), json=lambda: body, raise_for_status=check)

    def request(method, url, json=None, **kw):
        host, path = url[7:].split("/", 1)
        if host in c.down:
            raise w.requests.ConnectionError(host)
        if host == "billing":
            if method == "GET":
                return answer(c.seen)
            if c.refuse:
                return answer("no", c.refuse)
            c.posted[path.rsplit("/", 1)[1]] = json
            return answer({"applied": True, "opened": 0, "closed": 0})
        c.asked.append(path)
        return answer(c.lists.get(path, {"items": []}))

    def all_servers(url):
        if "compute" in c.down:
            raise w.requests.ConnectionError("compute")
        return c.lists.get("servers", [])

    monkeypatch.setattr(catalog, "url", lambda service, interface="internal": f"http://{service}/")
    monkeypatch.setattr(w.requests, "request", request)
    monkeypatch.setattr(w.servers, "all_servers", all_servers)
    monkeypatch.setattr(w, "_failing", {})
    return c


def test_a_round_sends_every_kind_as_it_is(cloud):
    cloud.lists = {"servers": [ITEM], "volumes?all_tenants=true": {"items": [{"id": "v", "os-vol-tenant-attr:tenant_id": "p2", "name": "", "status": "in-use", "size_gb": 5, "type": "ssd", "created_at": None}]},
                   "load-balancers?all_tenants=true": {"load_balancers": [{"id": "l", "project_id": "p", "name": "lb", "provisioning_status": "ACTIVE", "lb_type": "ALB"}]}}
    before = datetime.now(timezone.utc)
    assert w.collect_once() == dict.fromkeys(w.KINDS, True)
    assert set(cloud.posted) == set(w.KINDS)
    assert cloud.posted["server"]["resources"] == [{"id": "x", "project_id": "p", "name": "n", "created_at": "2026-12-01T00:00:00", "usage": {"vcpu": 1, "ram": 1}}]
    assert cloud.posted["volume"]["resources"] == [{"id": "v", "project_id": "p2", "name": None, "created_at": None, "usage": {"volume": 5}, "volume_type": "ssd"}]
    assert cloud.posted["load_balancer"]["resources"][0]["usage"] == {"load_balancer_alb": 1}
    assert before <= datetime.fromisoformat(cloud.posted["server"]["taken_at"]) <= datetime.now(timezone.utc)


def test_a_list_that_cannot_be_read_is_not_an_empty_one(cloud, caplog):
    cloud.down = {"compute", "network"}
    cloud.lists["volumes?all_tenants=true"] = {"detail": "strange"}
    for _ in range(3):
        done = w.collect_once()
    assert [k for k, ok in done.items() if not ok] == ["server", "volume", "floating_ip"]
    assert not {"server", "volume", "floating_ip"} & set(cloud.posted) and "share" in cloud.posted
    assert caplog.text.count("collecting server") == 1   # said once, not in every round
    cloud.down = set()
    caplog.set_level("INFO")
    assert w.collect_once()["server"] and "collecting server: works again" in caplog.text


def test_what_another_worker_just_collected_is_left_alone(cloud):
    ago = lambda s: (datetime.now(timezone.utc) - timedelta(seconds=s)).isoformat()
    cloud.seen = {"server": ago(10), "volume": ago(w.INTERVAL), "bucket": ago(w.INTERVAL)}
    done = w.collect_once()
    assert "server" not in done and "bucket" not in done and done["volume"] is True


def test_a_refused_collection_and_a_billing_api_that_is_away_are_failures(cloud):
    cloud.refuse = 422
    assert not any(w.collect_once().values())
    cloud.refuse, cloud.down, cloud.asked[:] = None, {"billing"}, []
    assert w.collect_once() == dict.fromkeys(w.KINDS, False) and cloud.asked == []


# ── the loop ─────────────────────────────────────────────────────────────────

class Stop(BaseException):
    pass


@pytest.fixture
def loop(monkeypatch):
    def run(rounds, invoices=lambda n: True, collected=lambda n: {"server": True}):
        log, clock, n = [], [1_800_000_100.0], [0]

        def sleep(s):
            log.append(clock[0] + s); clock[0] += s; n[0] += 1
            if n[0] == rounds:
                raise Stop

        monkeypatch.setattr(w.time, "time", lambda: clock[0])
        monkeypatch.setattr(w.time, "sleep", sleep)
        monkeypatch.setattr(w, "collect_once", lambda: log.append("collect") or collected(n[0]))
        monkeypatch.setattr(w, "_check_budgets", lambda: log.append("budgets") or True)
        monkeypatch.setattr(w, "_make_invoices", lambda: log.append("invoices") or invoices(n[0]))
        monkeypatch.setattr(w, "_cleanup_old_records", lambda: log.append("cleanup") or True)
        with pytest.raises(Stop):
            w.main_loop()
        return log
    return run


def test_rounds_follow_the_clock_and_invoices_each_hour(loop):
    log = loop(26)
    starts = [t for t in log if isinstance(t, float)]
    assert all(1 <= t % w.INTERVAL <= 15 for t in starts) and all(270 < b - a < 330 for a, b in zip(starts, starts[1:]))
    assert log.count("collect") == 26 and log.count("invoices") in (2, 3) and log.count("cleanup") == 1


def test_without_the_invoices_nothing_is_cleaned_up_and_they_are_tried_again_soon(loop):
    log = loop(3, invoices=lambda n: n == 2)
    assert log.count("invoices") == 3 and log.count("cleanup") == 1 and log.index("cleanup") > log.index("invoices") + 2


def test_budgets_are_checked_when_there_is_something_new(loop):
    log = loop(4, collected=lambda n: [{"server": True, "volume": False}, {}, {"server": False}, {"volume": True}][n])
    assert [x for x in log if x in ("collect", "budgets")] == ["collect", "budgets", "collect", "collect", "collect", "budgets"]


@pytest.mark.parametrize("now, day, month", [
    ((2026, 11, 1), 1, (2026, 10)), ((2026, 11, 20), 1, (2026, 10)), ((2027, 1, 3), 1, (2026, 12)),
    ((2026, 11, 4), 5, (2026, 9)), ((2026, 11, 5), 5, (2026, 10)), ((2027, 1, 4), 5, (2026, 11)),
])
def test_the_invoices_are_asked_for_up_to_the_last_month(monkeypatch, now, day, month):
    asked = []
    monkeypatch.setattr(w.time, "time", lambda: datetime(*now, 0, 0, 5, tzinfo=timezone.utc).timestamp())
    monkeypatch.setattr(w, "INVOICE_GENERATION_DAY", day)
    monkeypatch.setattr(w, "_billing_api", lambda: "http://b")
    monkeypatch.setattr(w, "_request", lambda method, url, **kw: asked.append((method, url, kw["params"])) or SimpleNamespace(
        status_code=200, text="", json=lambda: {"created": 1, "updated": 0}))
    assert w._make_invoices() is True
    assert asked == [("POST", "http://b/billing/invoices/run", {"year": month[0], "month": month[1]})]


def test_an_answer_that_is_no_success_is_a_failure(monkeypatch):
    monkeypatch.setattr(w, "_billing_api", lambda: "http://b")
    monkeypatch.setattr(w, "_request", lambda *a, **kw: SimpleNamespace(status_code=405, text="Method Not Allowed"))
    assert w._make_invoices() is False and w._cleanup_old_records() is False and w._check_budgets() is False


def test_the_check_of_the_budgets(monkeypatch, caplog):
    caplog.set_level("INFO")
    asked = []
    monkeypatch.setattr(w, "_billing_api", lambda: "http://b")
    monkeypatch.setattr(w, "_request", lambda method, url, **kw: asked.append((method, url)) or SimpleNamespace(status_code=200, text="", json=lambda: {"warnings": 2}))
    assert w._check_budgets() is True and asked == [("POST", "http://b/billing/budgets/check")] and "2 warnings" in caplog.text


def test_the_services_are_found_in_the_catalog(monkeypatch):
    monkeypatch.setenv("BLOCK_STORE_API_URL", "http://override:1/")
    seen = []
    monkeypatch.setattr(catalog, "_catalog", lambda service: pytest.fail("the override must not consult the catalog"))
    monkeypatch.setattr(w.requests, "request", lambda method, url, **kw: seen.append((url, "X-Internal-Token" in kw["headers"])) or SimpleNamespace(
        raise_for_status=lambda: None, json=lambda: {"items": []}))
    monkeypatch.setenv("INTERNAL_TOKEN", "t")
    assert w._listing(w.KINDS["snapshot"]) == [] and seen == [("http://override:1/internal/snapshots", True)]
