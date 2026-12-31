"""A node whose worker stopped reporting gets no new servers and is shown as down. Until 2.0 no worker reported here at all, and
reading the list of nodes made every one of them look alive."""
import importlib
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from shared.auth_middleware import require_auth, require_internal

INV = {"VCPU": {"total": 8, "max_unit": 8, "allocation_ratio": 1.0}, "MEMORY_MB": {"total": 8192, "max_unit": 8192, "allocation_ratio": 1.0}}


@pytest.fixture
def m(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'silent.sqlite'}")
    import services.placement.app.main as main

    main = importlib.reload(main)
    main.Base.metadata.create_all(bind=main.engine)
    main.app.dependency_overrides[require_internal] = lambda: None
    main.app.dependency_overrides[require_auth] = lambda: {"sub": "u", "role": "admin", "project_id": "p"}
    main.c = TestClient(main.app)
    for name, ram in (("big", 8192), ("small", 4096)):
        main.c.post("/internal/resource_providers", json={"name": name})
        main.c.put(f"/internal/resource_providers/{name}/inventories",
                   json={"inventories": {**INV, "MEMORY_MB": {**INV["MEMORY_MB"], "total": ram, "max_unit": ram}}})
    return main


def report(m, name, ago=0):
    r = m.c.post(f"/internal/resource_providers/{name}/heartbeat",
                 json={"host": name, "memory_mb_total": 8000, "memory_mb_used": 1000, "cpu_percent_used": 12.5, "running_vms": 3})
    assert r.status_code == 200, r.text
    if ago:
        with m.SessionLocal() as db:
            hb = db.query(m.ComputeNodeHeartbeat).filter_by(host=name).one()
            hb.last_seen = m.utcnow() - timedelta(seconds=ago)
            db.commit()


def claim(m, who="vm", **kw):
    return m.c.post("/internal/claim", json={"consumer_uuid": who, "project_id": "p", "resources": {"VCPU": 1, "MEMORY_MB": 512}, **kw})


def nodes(m):
    return {n["name"]: n for n in m.c.get("/compute_nodes").json()["compute_nodes"]}


def test_a_node_that_went_silent_gets_no_new_server(m):
    report(m, "big"), report(m, "small")
    assert claim(m, "a").json()["host"] == "big"
    report(m, "big", ago=61)
    assert claim(m, "b").json()["host"] == "small"
    r = claim(m, "c", only_hosts=["big"])
    assert r.status_code == 409 and "1 node does not answer" in r.json()["detail"], r.text
    assert "big" not in r.json()["detail"]   # a member reads this
    report(m, "big")
    assert claim(m, "c").json()["host"] == "big"


def test_no_node_that_answers_is_a_409_and_not_a_reason_to_choose_blindly(m):
    report(m, "big", ago=61), report(m, "small", ago=61)
    r = claim(m)
    assert r.status_code == 409 and "2 nodes do not answer" in r.json()["detail"]


def test_a_worker_from_before_that_never_reported_is_still_used(m):
    report(m, "small", ago=61)
    assert claim(m).json()["host"] == "big"
    assert nodes(m)["big"]["status"] == "unknown" and nodes(m)["big"]["last_seen"] is None


def test_a_row_that_an_older_placement_made_up_is_no_report(m):
    with m.SessionLocal() as db:
        big = db.query(m.ResourceProvider).filter_by(name="big").one()
        db.add(m.ComputeNodeHeartbeat(resource_provider_id=big.uuid, host="big", last_seen=m.utcnow() - timedelta(days=3)))
        db.commit()
    assert claim(m).json()["host"] == "big"
    assert nodes(m)["big"]["status"] == "unknown"


def test_a_server_that_stays_where_it_is_does_not_need_an_answer(m):
    report(m, "big"), report(m, "small")
    claim(m)
    report(m, "big", ago=61)
    assert claim(m, only_hosts=["big"], resources={"VCPU": 2, "MEMORY_MB": 1024}).status_code == 409
    r = claim(m, only_hosts=["big"], resources={"VCPU": 2, "MEMORY_MB": 1024}, at_home=True)
    assert r.status_code == 200 and r.json()["host"] == "big"


def test_the_list_says_who_is_down_and_reading_it_changes_nothing(m):
    report(m, "big", ago=61), report(m, "small")
    for _ in range(2):
        got = nodes(m)
        assert {n: x["status"] for n, x in got.items()} == {"big": "down", "small": "active"}
    assert got["big"]["memory_mb_total"] == 8000 and got["small"]["running_vms"] == 3 and got["small"]["cpu_percent_used"] == 12.5
    assert m.c.post("/scheduler/select_destination", json={"resources": {"VCPU": 1}}).json()["selected_host"] == "small"
    rp = got["big"]["resource_provider_uuid"]
    assert m.c.get(f"/resource_providers/{rp}/heartbeat").json()["status"] == "down"


def test_a_lease_gets_no_new_place_on_a_silent_node_and_no_server_starts_there(m):
    until = (m.utcnow() + timedelta(hours=1)).isoformat()
    hold = lambda n: m.c.put("/internal/leases/L", json={"project_id": "p", "resources": {"VCPU": 1, "MEMORY_MB": 512}, "amount": n, "until": until}).json()   # noqa: E731
    report(m, "big"), report(m, "small")
    assert hold(1)["slots"] == {"big": 1}
    report(m, "big", ago=61)
    assert hold(2)["slots"] == {"big": 1, "small": 1}   # what it had stays: a worker that restarts is no reason to move it
    assert claim(m, "a", lease_id="L", lease_only=True).json()["host"] == "small"
    assert claim(m, "b", lease_id="L", lease_only=True).status_code == 409


def test_a_node_that_is_not_registered_is_told_so(m):
    assert m.c.post("/internal/resource_providers/nobody/heartbeat", json={"host": "nobody", "memory_mb_total": 1}).status_code == 404
