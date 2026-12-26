"""The slots of a lease: allocations that keep room on the nodes until a server of the lease takes them."""
import importlib
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

UNIT = {"VCPU": 2, "MEMORY_MB": 1024}


@pytest.fixture
def pl(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'pl.sqlite'}")
    import services.placement.app.main as m
    m = importlib.reload(m)
    m.Base.metadata.create_all(bind=m.engine)
    from shared.auth_middleware import require_internal
    m.app.dependency_overrides[require_internal] = lambda: None
    c = TestClient(m.app)
    for name in ("n1", "n2"):
        c.post("/internal/resource_providers", json={"name": name})
        c.put(f"/internal/resource_providers/{name}/inventories", json={"inventories": {
            "VCPU": {"total": 8, "max_unit": 8, "allocation_ratio": 1.0},
            "MEMORY_MB": {"total": 2048, "max_unit": 2048, "allocation_ratio": 1.0}}})

    def claim(cid, project="p", **kw):
        return c.post("/internal/claim", json={"consumer_uuid": cid, "project_id": project, "resources": UNIT, **kw})

    def hold(lease="L", amount=2, hours=1, **kw):
        until = (datetime.utcnow() + timedelta(hours=hours)).isoformat()
        r = c.put(f"/internal/leases/{lease}", json={"project_id": "p", "resources": UNIT, "amount": amount, "until": until, **kw})
        assert r.status_code == 200, r.text
        return r.json()

    def free(cid):
        return c.delete(f"/internal/allocations/{cid}").status_code

    def seen(lease="L"):
        return c.get("/internal/leases").json()["leases"].get(lease)
    c.m, c.claim, c.hold, c.free, c.seen = m, claim, hold, free, seen
    return c


def test_a_lease_keeps_room_that_only_its_own_servers_get(pl):
    assert pl.hold(amount=3) == {"held": 3, "servers": {}, "slots": {"n1": 2, "n2": 1}}
    assert pl.claim("other").status_code == 200                          # one place was left
    assert pl.claim("late").status_code == 409                           # memory is full of slots
    for cid in ("a", "b", "c"):
        assert pl.claim(cid, lease_id="L", lease_only=True).status_code == 200
    r = pl.claim("d", lease_id="L", lease_only=True)
    assert r.status_code == 409 and "lease" in r.json()["detail"]
    assert pl.seen()["slots"] == {} and set(pl.seen()["servers"]) == {"a", "b", "c"}


def test_asking_again_changes_nothing_and_fills_what_did_not_fit(pl):
    pl.claim("x"), pl.claim("y")
    assert pl.hold(amount=3)["held"] == 2                                # 4 places, 2 are used
    assert pl.hold(amount=3)["held"] == 2
    pl.free("x")
    assert pl.hold(amount=3)["held"] == 3
    assert pl.claim("z").status_code == 409


def test_a_server_that_goes_gives_its_place_back_to_the_lease(pl):
    pl.hold(amount=1)
    host = pl.claim("a", lease_id="L", lease_only=True).json()["host"]
    assert pl.free("a") == 204
    assert pl.seen() == {"held": 1, "servers": {}, "slots": {host: 1}}
    assert pl.free("a") == 204                                            # and not once more
    assert pl.seen()["held"] == 1
    assert pl.claim("b", lease_id="L", lease_only=True).json()["host"] == host


def test_the_end_of_a_lease_frees_the_slots_and_leaves_the_servers(pl):
    pl.hold(amount=3)
    pl.claim("a", lease_id="L", lease_only=True)
    assert pl.delete("/internal/leases/L").status_code == 204
    assert pl.seen() is None
    assert [pl.claim(c).status_code for c in ("1", "2", "3", "4")] == [200, 200, 200, 409]   # "a" has the fourth
    pl.free("a")                                                          # an ordinary server by now
    assert pl.seen() is None and pl.claim("4").status_code == 200
    assert pl.delete("/internal/leases/L").status_code == 204


def test_a_place_is_not_kept_after_the_end_of_the_lease_when_nobody_said_that_it_ended(pl):
    pl.hold(amount=1, hours=1)
    pl.claim("a", lease_id="L", lease_only=True)
    pl.hold(amount=1, hours=-1)
    pl.free("a")
    assert pl.seen() is None
    pl.hold(amount=1, hours=-1)
    assert pl.claim("b", lease_id="L", lease_only=True).status_code == 409


def test_a_slot_is_for_the_project_the_size_and_the_nodes_it_was_made_for(pl):
    pl.hold(amount=1, only_hosts=["n1"])
    assert pl.claim("a", project="q", lease_id="L", lease_only=True).status_code == 409
    assert pl.claim("a", lease_id="L", lease_only=True, exclude_hosts=["n1"]).status_code == 409
    assert pl.claim("a", lease_id="L", lease_only=True, only_hosts=["n2"]).status_code == 409
    assert pl.claim("a", lease_id="L", lease_only=True, resources={"VCPU": 1, "MEMORY_MB": 512}).status_code == 409
    assert pl.claim("a", lease_id="L", lease_only=True).json()["host"] == "n1"


def test_slots_leave_a_node_that_takes_no_servers(pl):
    pl.hold(amount=2)
    assert pl.hold(amount=2, exclude_hosts=["n1"]) == {"held": 2, "servers": {}, "slots": {"n2": 2}}
    assert pl.hold(amount=2, only_hosts=[])["held"] == 0


def test_a_server_that_moves_stays_in_the_lease(pl):
    pl.hold(amount=1)
    old = pl.claim("a", lease_id="L", lease_only=True).json()["host"]
    new = pl.claim("a", exclude_hosts=[old]).json()["host"]
    assert new != old and pl.seen() == {"held": 1, "servers": {"a": new}, "slots": {}}
    assert pl.claim("b", only_hosts=[old]).status_code == 200             # nothing stayed behind
    assert pl.claim("c", only_hosts=[old]).status_code == 200


def test_a_move_changes_places_with_a_slot_when_the_other_node_is_full(pl):
    pl.hold(amount=4)                                                     # all there is
    old = pl.claim("a", lease_id="L", lease_only=True).json()["host"]
    new = pl.claim("a", exclude_hosts=[old]).json()["host"]
    assert new != old
    assert pl.seen() == {"held": 4, "servers": {"a": new}, "slots": {old: 2, new: 1}}


def test_a_server_that_comes_back_takes_a_slot_or_an_ordinary_place(pl):
    pl.hold(amount=1)
    assert pl.claim("a", lease_id="L").status_code == 200                 # as unshelve does
    assert set(pl.seen()["servers"]) == {"a"}
    assert pl.claim("b", lease_id="L").status_code == 200
    assert set(pl.seen()["servers"]) == {"a"} and pl.seen()["held"] == 1


def test_a_server_of_another_size_leaves_the_lease_and_its_slot_stays(pl):
    pl.hold(amount=1)
    pl.claim("a", lease_id="L", lease_only=True)
    assert pl.claim("a", resources={"VCPU": 1, "MEMORY_MB": 512}).status_code == 200
    assert pl.seen()["servers"] == {} and pl.seen()["held"] == 1


def test_what_the_nodes_have_and_what_servers_use_without_the_slots(pl):
    pl.hold(amount=2)
    pl.claim("a", lease_id="L", lease_only=True), pl.claim("x")
    nodes = {n["name"]: n for n in pl.get("/internal/leases").json()["nodes"]}
    assert {n["vcpus"] for n in nodes.values()} == {8} and {n["ram_mb"] for n in nodes.values()} == {2048}
    assert sum(n["used_ram_mb"] for n in nodes.values()) == 2048 and sum(n["used_vcpus"] for n in nodes.values()) == 4


def test_a_slot_is_no_instance_in_the_usage_of_the_project(pl):
    from shared.auth_middleware import require_auth
    pl.m.app.dependency_overrides[require_auth] = lambda: {"project_id": "p", "role": "admin", "user_id": "u"}
    pl.hold(amount=2)
    pl.claim("a", lease_id="L", lease_only=True)
    r = pl.get("/usages", headers={"OpenStack-API-Version": "placement 1.9"})
    assert r.status_code == 200, r.text
    assert r.json()["usages"] == {"VCPU": 4, "MEMORY_MB": 2048, "instances": 1}


def test_each_change_of_a_lease_waits_for_the_one_before(pl):
    from sqlalchemy import event
    asked = []
    event.listen(pl.m.engine, "before_cursor_execute", lambda conn, cur, sql, *a: asked.append(sql))
    monkey = pl.m._lock
    calls = []
    pl.m._lock = lambda db, *w: (calls.append(1), monkey(db, *w))
    try:
        pl.hold(), pl.claim("a", lease_id="L"), pl.free("a"), pl.delete("/internal/leases/L")
    finally:
        pl.m._lock = monkey
    assert len(calls) == 4


def test_a_server_that_grows_where_it_is_needs_room_for_the_difference_only(pl):
    """n1 has 2048 MB and 8 vCPU."""
    def size(cid, vcpu, ram):
        return pl.claim(cid, only_hosts=["n1"], resources={"VCPU": vcpu, "MEMORY_MB": ram}).status_code
    assert size("a", 2, 1024) == size("b", 1, 512) == 200
    assert size("a", 2, 1536) == 200                                      # 512 were free
    assert size("a", 2, 1600) == 409
    used = {n["name"]: (n["used_vcpus"], n["used_ram_mb"]) for n in pl.get("/internal/leases").json()["nodes"]}
    assert used["n1"] == (3, 2048)


def test_a_server_can_always_shrink_even_on_a_node_with_too_much_on_it(pl):
    for cid in ("a", "b"):
        assert pl.claim(cid, only_hosts=["n1"]).status_code == 200
    pl.put("/internal/resource_providers/n1/inventories", json={"inventories": {
        "VCPU": {"total": 2, "max_unit": 2, "allocation_ratio": 1.0}, "MEMORY_MB": {"total": 1024, "max_unit": 1024, "allocation_ratio": 1.0}}})
    assert pl.claim("a", only_hosts=["n1"], resources={"VCPU": 1, "MEMORY_MB": 512}).status_code == 200
    assert pl.claim("a", only_hosts=["n1"], resources={"VCPU": 1, "MEMORY_MB": 513}).status_code == 409


def test_a_server_that_goes_back_to_its_size_goes_back_to_its_lease(pl):
    pl.hold(amount=1, only_hosts=["n1"])
    pl.claim("a", lease_id="L", lease_only=True)
    big = {"VCPU": 3, "MEMORY_MB": 1024}
    assert pl.claim("a", lease_id="L", only_hosts=["n1"], resources=big).status_code == 200
    assert pl.seen() == {"held": 1, "servers": {}, "slots": {"n1": 1}}     # the lease keeps its place, the server has another
    assert pl.claim("a", lease_id="L", only_hosts=["n1"], resources={"VCPU": 3, "MEMORY_MB": 1025}).status_code == 409
    assert pl.claim("a", lease_id="L", only_hosts=["n1"]).status_code == 200
    assert pl.seen() == {"held": 1, "servers": {"a": "n1"}, "slots": {}}


def test_a_smaller_lease_drops_free_slots_only(pl):
    pl.hold(amount=4)
    pl.claim("a", lease_id="L", lease_only=True)
    assert pl.hold(amount=2)["held"] == 2 and set(pl.seen()["servers"]) == {"a"} and sum(pl.seen()["slots"].values()) == 1
    pl.claim("b", lease_id="L", lease_only=True)
    assert pl.hold(amount=1) == {"held": 2, "servers": pl.seen()["servers"], "slots": {}}      # servers keep theirs
    assert pl.claim("x").status_code == pl.claim("y").status_code == 200
