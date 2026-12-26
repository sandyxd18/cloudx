"""What happens to a lease after it was made: changes, quotas, events, its end, and what it costs."""
import importlib
from datetime import datetime, timedelta

import pytest
import requests

from tests.compute.test_catalog_failures import _server, _status, api  # noqa: F401
from tests.reservation.test_reservation import lease, rv  # noqa: F401

T = "2030-01-01T00:00:00"


def patch(c, ref, **body):
    return c.patch(f"/leases/{ref}", json=body)


def ends(minutes):
    return (datetime.utcnow() + timedelta(minutes=minutes)).isoformat()


def kinds(c):
    return [k for k, _ in c.events]


# ── changes ──────────────────────────────────────────────────────────────────

def test_a_pending_lease_changes(rv):  # noqa: F811
    lease(rv, "a", 1, amount=2)
    r = patch(rv, "a", name="b", amount=3, end_at=ends(240), on_end="delete")
    assert r.status_code == 200, r.text
    assert (r.json()["name"], r.json()["amount"], r.json()["vcpus"], r.json()["ram_mb"], r.json()["on_end"]) == ("b", 3, 6, 6144, "delete")
    assert patch(rv, "b", amount=1).json()["vcpus"] == 2
    assert rv.get("/leases/b").json()["amount"] == 1 and rv.get("/leases/a").status_code == 404


@pytest.mark.parametrize("body", [{}, {"name": None}, {"name": "bad name"}, {"amount": 0}, {"amount": 101}, {"on_end": "stop"}, {"flavor": "big"},
                                  {"start_at": T}, {"end_at": "2020-01-01T00:00:00"}, {"end_at": "2039-01-01T00:00:00"}])
def test_a_change_that_makes_no_sense(rv, body):  # noqa: F811
    lease(rv, "a", 1)
    assert patch(rv, "a", **body).status_code == 422
    assert rv.get("/leases/a").json()["amount"] == 1


def test_a_lease_cannot_end_before_it_starts(rv):  # noqa: F811
    lease(rv, "a", 3)
    assert patch(rv, "a", end_at=ends(60)).status_code == 422


def test_the_name_of_another_lease_is_taken(rv):  # noqa: F811
    lease(rv, "a", 1), lease(rv, "b", 1)
    assert patch(rv, "b", name="a").status_code == 409 and rv.get("/leases/b").status_code == 200


def test_only_the_project_changes_its_lease(rv):  # noqa: F811
    lease_id = lease(rv, "a", 1).json()["id"]
    rv.who["project_id"] = "p2"
    assert patch(rv, lease_id, amount=2).status_code == 404


def test_more_places_need_room_and_the_lease_itself_is_not_in_the_way(rv):  # noqa: F811
    lease(rv, "a", 1, amount=2), lease(rv, "other", 1, amount=1)
    r = patch(rv, "a", amount=4)                                      # 8 vCPU: 4 servers, one is taken
    assert r.status_code == 409 and "3 of 4" in r.json()["detail"]
    assert patch(rv, "a", amount=3).status_code == 200


def test_a_longer_lease_must_not_take_the_place_of_the_next_one(rv):  # noqa: F811
    lease(rv, "a", 1, amount=3), lease(rv, "next", 3, amount=2)
    assert patch(rv, "a", end_at=ends(170)).status_code == 200
    assert patch(rv, "a", end_at=ends(200)).status_code == 409
    assert patch(rv, "a", end_at=ends(200), amount=2).status_code == 200


def test_a_lease_that_runs_grows_and_shrinks_on_the_nodes(rv):  # noqa: F811
    lease_id = lease(rv, "a", 0, amount=2).json()["id"]
    assert rv.claim("s1", lease_id=lease_id, lease_only=True) == 200
    assert patch(rv, "a", amount=4).json()["held"] == 4 and rv.slots() == {lease_id: {"n1": 3}}
    r = patch(rv, "a", amount=1)
    assert (r.status_code, r.json()["held"], r.json()["used"]) == (200, 1, 1) and rv.slots() == {lease_id: {}}
    rv.claim("s2")                                                    # an ordinary server
    r = patch(rv, "a", amount=4)
    assert r.status_code == 409 and "3 of 4" in r.json()["detail"]
    assert patch(rv, "a", end_at=ends(600)).status_code == 200


def test_places_with_servers_cannot_go(rv):  # noqa: F811
    lease_id = lease(rv, "a", 0, amount=3).json()["id"]
    for s in ("s1", "s2"):
        rv.claim(s, lease_id=lease_id, lease_only=True)
    r = patch(rv, "a", amount=1)
    assert r.status_code == 409 and "2 servers" in r.json()["detail"] and rv.get("/leases/a").json()["amount"] == 3


def test_a_lease_that_ended_does_not_change(rv):  # noqa: F811
    lease(rv, "a", 0)
    rv.at(hours=2)
    assert patch(rv, "a", end_at=ends(600)).status_code == 409


def test_a_change_while_placement_is_away(rv):  # noqa: F811
    lease(rv, "a", 0, amount=1)
    rv.down.add("placement")
    assert patch(rv, "a", amount=2).status_code == 503
    assert patch(rv, "a", name="b", on_end="delete").status_code == 200   # these need nobody


def test_a_lease_without_a_start_starts_now(rv):  # noqa: F811
    r = rv.post("/leases", json={"name": "a", "flavor": "small", "end_at": ends(60)})
    assert r.status_code == 201 and r.json()["status"] == "active" and r.json()["on_end"] == "keep"


# ── quotas and policy ────────────────────────────────────────────────────────

@pytest.fixture
def quota(rv, monkeypatch):  # noqa: F811
    limits = {"max_leases": 2, "max_lease_instances": 4}

    def get(url, **kw):
        assert url.endswith("/internal/projects/p1/quota")
        r = requests.Response()
        r.status_code, r.json = 200, lambda: limits
        return r
    monkeypatch.setattr(rv.m.requests, "get", get)
    return limits


def test_a_project_has_so_many_leases(rv, quota):  # noqa: F811
    assert lease(rv, "a", 1).status_code == lease(rv, "b", 5).status_code == 201
    r = lease(rv, "c", 9)
    assert r.status_code == 413 and "max_leases" in r.json()["detail"]
    rv.delete("/leases/a")
    assert lease(rv, "c", 9).status_code == 201


def test_a_project_has_so_many_servers_in_leases(rv, quota):  # noqa: F811
    lease(rv, "a", 1, amount=2)
    r = lease(rv, "b", 5, amount=3)
    assert r.status_code == 413 and "max_lease_instances" in r.json()["detail"]
    assert patch(rv, "a", amount=4).status_code == 200
    quota["max_lease_instances"] = 3
    assert patch(rv, "a", amount=3).status_code == 200                # less is always fine
    assert patch(rv, "a", amount=4).status_code == 413


def test_a_lease_that_ended_does_not_count(rv, quota):  # noqa: F811
    quota["max_leases"] = 1
    lease(rv, "a", 0)
    rv.at(hours=2)
    r = rv.post("/leases", json={"name": "b", "flavor": "small", "end_at": ends(240)})
    assert r.status_code == 201, r.text


def test_the_domain_has_its_own_limit(rv, quota):  # noqa: F811
    quota["domain"] = {"domain_id": "d", "project_ids": ["p1", "p2"], "caps": {"max_lease_instances": 2}}
    lease(rv, "a", 1, amount=2)
    r = lease(rv, "b", 5)
    assert r.status_code == 413 and "Domain quota" in r.json()["detail"]


def test_every_route_has_a_policy_action(rv):  # noqa: F811
    from shared import policy
    from tests.gates import route_actions
    actions = set(route_actions(rv.m.app).values())
    assert actions == {f"reservation:lease:{a}" for a in ("create", "list", "show", "update", "delete")} | {"reservation:capacity:show"}
    assert all(policy.DEFAULT_RULES[a] == "@" for a in actions)


# ── events ───────────────────────────────────────────────────────────────────

def test_the_events_of_a_life(rv):  # noqa: F811
    rv.who["sub"] = "alice"
    lease_id = lease(rv, "a", 0, hours=3).json()["id"]
    assert kinds(rv) == ["lease.create", "lease.start"]
    payload = rv.events[0][1]
    assert (payload["lease_id"], payload["name"], payload["flavor"], payload["amount"], payload["project_id"], payload["user_id"]) == (
        lease_id, "a", "small", 1, "p1", "alice")
    assert rv.events[1][1]["held"] == 1 and "user_id" not in rv.events[1][1]
    patch(rv, "a", amount=2)
    assert rv.events[2][0] == "lease.update" and rv.events[2][1]["change"] == ["amount"]
    rv.at(minutes=119)
    rv.keep(), rv.keep()
    assert len(rv.events) == 3
    rv.at(minutes=121)
    rv.keep(), rv.keep()
    assert kinds(rv)[3:] == ["lease.before_end"] and rv.events[3][1]["on_end"] == "keep"
    rv.at(minutes=181)
    rv.keep(), rv.keep()
    assert kinds(rv)[4:] == ["lease.end"]
    rv.delete("/leases/a")
    assert kinds(rv)[5:] == ["lease.delete"]


def test_a_longer_lease_warns_again(rv):  # noqa: F811
    lease(rv, "a", 0)
    rv.keep()
    assert kinds(rv).count("lease.before_end") == 1
    patch(rv, "a", end_at=ends(300))
    rv.keep()
    assert kinds(rv).count("lease.before_end") == 1
    rv.at(minutes=250)
    rv.keep()
    assert kinds(rv).count("lease.before_end") == 2


def test_missing_room_is_told_once_until_there_was_room(rv):  # noqa: F811
    lease(rv, "a", 1, hours=9, amount=4)
    assert rv.claim("s1") == 200
    rv.at(hours=1, minutes=1)
    rv.keep(), rv.keep()
    assert kinds(rv) == ["lease.create", "lease.start", "lease.error"]
    assert "3 of 4" in rv.events[2][1]["reason"]
    rv.placement.delete("/internal/allocations/s1")
    rv.keep()
    assert rv.get("/leases/a").json()["status"] == "active"
    rv.hosts["exclude_hosts"] = ["n1"]
    rv.keep(), rv.keep()
    assert kinds(rv)[3:] == ["lease.error"]


def test_the_events_are_known():
    from shared.events import TYPES
    mine = {k: v for k, v in TYPES.items() if k.startswith("lease.")}
    assert set(mine) == {f"lease.{k}" for k in ("create", "update", "start", "before_end", "end", "error", "delete")}
    assert all(v.id_key == "lease_id" and v.resource_type == "lease" for v in mine.values())
    assert {k for k, v in mine.items() if v.ends_resource} == {"lease.end", "lease.delete"}


# ── the end ──────────────────────────────────────────────────────────────────

def with_servers(c, on_end, *servers):
    r = c.post("/leases", json={"name": "a", "flavor": "small", "amount": len(servers) + 1, "end_at": ends(60), "on_end": on_end})
    for s in servers:
        assert c.claim(s, lease_id=r.json()["id"], lease_only=True) == 200
    return r.json()["id"]


def test_servers_stay_unless_the_lease_says_otherwise(rv):  # noqa: F811
    with_servers(rv, "keep", "s1", "s2")
    rv.at(minutes=61)
    rv.keep()
    assert rv.deleted == [] and rv.events[-1][0] == "lease.end" and rv.events[-1][1]["servers"] == ["s1", "s2"]


def test_servers_go_with_the_lease_when_it_says_so(rv):  # noqa: F811
    with_servers(rv, "delete", "s1", "s2")
    rv.claim("mine")                                                  # not of the lease
    rv.keep()
    assert rv.deleted == []
    rv.at(minutes=61)
    rv.keep(), rv.keep()
    assert sorted(rv.deleted) == ["/servers/s1", "/servers/s2"] and rv.slots() == {}
    assert rv.events[-1][0] == "lease.end" and rv.events[-1][1]["servers"] == []


def test_a_server_that_cannot_go_now_is_tried_again_and_then_stays(rv):  # noqa: F811
    lease_id = with_servers(rv, "delete", "s1", "locked")
    rv.refuses["locked"] = 409
    rv.at(minutes=61)
    rv.keep(), rv.keep()
    assert rv.deleted.count("/servers/s1") == 1 and rv.deleted.count("/servers/locked") == 2
    assert rv.slots() == {lease_id: {}} and "lease.end" not in kinds(rv)   # its free places went
    rv.at(minutes=71)
    rv.keep(), rv.keep()
    assert rv.events[-1][0] == "lease.end" and rv.events[-1][1]["servers"] == ["locked"] and kinds(rv).count("lease.end") == 1


@pytest.mark.parametrize("project, state, goes, status", [
    ("p1", {}, True, "DELETING"), ("p1", {"locked": True}, False, "ACTIVE"), ("p1", {"status": "MIGRATING"}, False, "MIGRATING"), ("p2", {}, True, "ACTIVE")])
def test_compute_judges_the_end_as_a_member_of_the_project(api, monkeypatch, tmp_path, project, state, goes, status):  # noqa: F811
    """The real compute-api: a service would get past the lock, and could delete a server of any project."""
    import services.reservation.app.main as m
    from shared.auth_middleware import require_auth
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'rv.sqlite'}")
    m = importlib.reload(m)                                           # with its own _ask
    svc, client, casts, _ = api
    svc.app.dependency_overrides.pop(require_auth, None)
    monkeypatch.setenv("INTERNAL_TOKEN", "s3cret")
    for name in ("COMPUTE", "BLOCK_STORE", "NETWORKING"):
        monkeypatch.setenv(f"{name}_API_URL", "http://testserver")
    _server(svc, state.pop("status", "ACTIVE"), **state)              # srv1 of p1

    def request(method, url, headers, timeout, **kw):
        r = client.request(method, url, headers=headers)
        out = requests.Response()
        out.status_code, out._content = r.status_code, r.content
        return out
    monkeypatch.setattr(m.requests, "request", request)
    assert m._delete_server("srv1", project) is goes and _status(svc) == status
    assert casts == (["delete_instance"] if status == "DELETING" else [])


def test_a_server_that_is_gone_already_is_no_trouble(rv):  # noqa: F811
    with_servers(rv, "delete", "s1")
    rv.refuses["s1"] = 404
    rv.at(minutes=61)
    rv.keep()
    assert rv.events[-1][0] == "lease.end" and rv.events[-1][1]["servers"] == []


@pytest.mark.parametrize("away", ["compute", 500])
def test_the_end_waits_for_compute(rv, away):  # noqa: F811
    with_servers(rv, "delete", "s1")
    rv.down.add(away) if away == "compute" else rv.refuses.update(s1=away)
    rv.at(minutes=90)
    rv.keep()
    assert "lease.end" not in kinds(rv)
    rv.down.clear(), rv.refuses.clear()
    rv.keep()
    assert rv.deleted[-1] == "/servers/s1" and kinds(rv)[-1] == "lease.end"


def test_a_lease_that_was_extended_meanwhile_keeps_its_servers(rv, monkeypatch):  # noqa: F811
    """The keeper has its list; before it comes to this lease, the user gives it another day."""
    with_servers(rv, "delete", "s1")
    rv.at(minutes=61)
    real = rv.m._step

    def slow(db, lease_id, full):
        with rv.m.SessionLocal() as other:
            other.get(rv.m.Lease, lease_id).end_at += timedelta(days=1)
            other.commit()
        real(db, lease_id, full)
    monkeypatch.setattr(rv.m, "_step", slow)
    rv.keep()
    assert rv.deleted == [] and "lease.end" not in kinds(rv)


def test_deleting_a_lease_keeps_its_servers(rv):  # noqa: F811
    with_servers(rv, "delete", "s1")
    assert rv.delete("/leases/a").status_code == 204
    rv.keep()
    assert rv.deleted == []


# ── what it costs ────────────────────────────────────────────────────────────

def test_billing_sees_the_places_without_a_server(rv, monkeypatch):  # noqa: F811
    from services.billing_worker.app import main as w
    from shared.auth_middleware import require_internal
    monkeypatch.setenv("INTERNAL_TOKEN", "s3cret")
    assert rv.get("/internal/leases").status_code in (401, 403)
    rv.m.app.dependency_overrides[require_internal] = lambda: None
    lease_id = lease(rv, "a", 0, amount=3).json()["id"]
    lease(rv, "later", 5)

    def seen():
        k = w.KINDS["lease"]
        assert k.path == "/internal/leases" and k.service == "reservation"
        return [w._resource(x, k.usage) for x in rv.get(k.path).json()["items"]]
    [x] = seen()
    assert (x["id"], x["project_id"], x["name"], x["usage"]) == (lease_id, "p1", "a", {"vcpu": 6, "ram": 6.0}) and x["created_at"]
    for s in ("s1", "s2"):
        rv.claim(s, lease_id=lease_id, lease_only=True)
    assert seen()[0]["usage"] == {"vcpu": 2, "ram": 2.0}
    rv.claim("s3", lease_id=lease_id, lease_only=True)
    assert seen()[0]["usage"] == {"vcpu": 0, "ram": 0.0}
    rv.down.add("placement")
    assert rv.get("/internal/leases").status_code == 503             # billing leaves it as it was
    rv.down.clear()
    rv.at(hours=2)
    assert seen() == []
