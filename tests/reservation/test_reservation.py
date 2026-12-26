import importlib
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
import requests
from fastapi.testclient import TestClient

from shared.auth_middleware import require_auth

H = timedelta(hours=1)
T0 = datetime(2030, 1, 1)

def test_peak_counts_only_overlap_at_one_moment():
    from services.reservation.app.main import peak
    ls = [(T0, T0 + 2 * H, 4, 40), (T0 + H, T0 + 3 * H, 2, 20), (T0 + 3 * H, T0 + 4 * H, 8, 80)]
    assert peak(ls, T0, T0 + 4 * H) == (8, 80)                    # the 8 vCPU one runs alone
    assert peak(ls, T0 + H, T0 + 2 * H) == (6, 60)                # first two overlap
    assert peak(ls, T0 + 2 * H, T0 + 3 * H) == (2, 20)
    assert peak(ls, T0 + 4 * H, T0 + 5 * H) == (0, 0)             # end is exclusive
    assert peak([], T0, T0 + H) == (0, 0)

@pytest.fixture
def rv(monkeypatch, tmp_path):
    """reservation-api with a real placement behind it: one node with 8 vCPU and 8 GB. compute is only asked for the nodes."""
    from shared.auth_middleware import require_internal
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'pl.sqlite'}")
    import services.placement.app.main as pl
    pl = importlib.reload(pl)
    pl.Base.metadata.create_all(bind=pl.engine)
    pl.app.dependency_overrides[require_internal] = lambda: None
    placement = TestClient(pl.app)

    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'rv.sqlite'}")
    import services.reservation.app.main as m
    m = importlib.reload(m)
    m.Base.metadata.create_all(bind=m.engine)
    who = {"project_id": "p1", "role": "member"}
    m.app.dependency_overrides[require_auth] = lambda: who
    c = TestClient(m.app)
    c.m, c.who, c.placement, c.down, c.hosts = m, who, placement, set(), {"exclude_hosts": [], "only_hosts": None}
    c.deleted, c.refuses, c.events = [], {}, []
    m.publish_event = lambda kind, payload: c.events.append((kind, payload))
    c.sizes = {"small": (2, 2048), "big": (4, 8192)}

    def call(request, service, path):
        name = path.rsplit("/", 1)[1]
        return {"name": name, "vcpus": c.sizes[name][0], "ram_mb": c.sizes[name][1]}

    def ask(method, service, path, **kw):
        if service in c.down:
            raise requests.ConnectionError(f"{service} is down")
        if service == "compute" and method == "DELETE":
            assert kw == {"project": "p1"}
            c.deleted.append(path)
            if (code := c.refuses.get(path.rsplit("/", 1)[1])):
                raise requests.HTTPError(str(code), response=SimpleNamespace(status_code=code))
            placement.delete(f"/internal/allocations/{path.rsplit('/', 1)[1]}")
            return {"status": "deleting"}
        if service == "compute":
            return dict(c.hosts)
        r = placement.request(method, path, **kw)
        assert r.status_code < 400, r.text
        return r.json() if r.content else None
    m._call, m._ask = call, ask

    def node(name, vcpus=8, ram=8192):
        placement.post("/internal/resource_providers", json={"name": name})
        placement.put(f"/internal/resource_providers/{name}/inventories", json={"inventories": {
            "VCPU": {"total": vcpus, "max_unit": vcpus, "allocation_ratio": 1.0},
            "MEMORY_MB": {"total": ram, "max_unit": ram, "allocation_ratio": 1.0}}})

    def claim(cid, flavor="small", **kw):
        v, r = c.sizes[flavor]
        return placement.post("/internal/claim", json={"consumer_uuid": cid, "project_id": "p1", "resources": {"VCPU": v, "MEMORY_MB": r}, **kw}).status_code

    def keep(full=True):
        with m.SessionLocal() as db:
            m.keep(db, full)

    def at(**ago):
        t = datetime.utcnow() + timedelta(**ago)
        monkeypatch.setattr(m, "now", lambda: t)
        monkeypatch.setattr(pl, "utcnow", lambda: t)
    c.node, c.claim, c.keep, c.at = node, claim, keep, at
    c.slots = lambda: {k: v["slots"] for k, v in placement.get("/internal/leases").json()["leases"].items()}
    node("n1")
    return c

def lease(c, name, start, hours=1, amount=1, flavor="small"):
    s = datetime.utcnow() + timedelta(hours=start)
    return c.post("/leases", json={"name": name, "flavor": flavor, "amount": amount, "start_at": s.isoformat(), "end_at": (s + hours * H).isoformat()})

def test_admission_and_status(rv):
    r = lease(rv, "a", 1, amount=3)
    assert r.status_code == 201, r.text
    assert r.json()["vcpus"] == 6 and r.json()["status"] == "pending"
    assert lease(rv, "a", 5).status_code == 409                   # name taken
    assert lease(rv, "b", 1, amount=2).status_code == 409         # 6 + 4 > 8 vCPU in the same hour
    assert lease(rv, "c", 3, amount=4).status_code == 201         # a different hour is free
    rv.who["project_id"] = "p2"                                   # capacity is cluster wide
    assert lease(rv, "d", 1, amount=2).status_code == 409
    assert rv.get("/leases").json()["items"] == []                # but p2 cannot see p1's leases
    rv.who["project_id"] = "p1"
    free = rv.get("/capacity", params={"start": (datetime.utcnow() + 1.2 * H).isoformat(), "end": (datetime.utcnow() + 1.5 * H).isoformat()}).json()["free"]
    assert free == {"vcpus": 2, "ram_mb": 8192 - 6144}
    assert rv.delete("/leases/a").status_code == 204
    assert lease(rv, "b", 1, amount=2).status_code == 201

def test_validation(rv):
    assert lease(rv, "x", -5).status_code == 422                  # past
    assert lease(rv, "x", 1, hours=24 * 31).status_code == 422
    assert lease(rv, "x", 1, hours=0).status_code == 422
    assert lease(rv, "x", 1, amount=0).status_code == 422
    assert lease(rv, "bad name", 1).status_code == 422
    assert rv.get("/leases/nope").status_code == 404


def test_what_concerns_the_whole_cloud_is_asked_as_a_service(monkeypatch, tmp_path):
    """Placement answers its internal routes to services only; a member still makes a lease."""
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'cap.sqlite'}")
    monkeypatch.setenv("INTERNAL_TOKEN", "service-token")
    import services.reservation.app.main as m
    m = importlib.reload(m)
    sent = []

    def request(method, url, headers=None, **kw):
        sent.append((method, url, dict(headers or {}), kw))
        r = requests.Response()
        r.status_code, r._content = 200, b'{"nodes": [], "leases": {}}'
        return r
    monkeypatch.setattr(m.catalog, "url", lambda service: f"http://{service}.test/")
    monkeypatch.setattr(m.requests, "request", request)
    with pytest.raises(m.HTTPException) as e:
        m._state()
    assert e.value.status_code == 503                               # no node has said what it has
    m._hosts("m1.small")
    assert [(x[0], x[1]) for x in sent] == [("GET", "http://placement.test/internal/leases"),
                                            ("GET", "http://compute.test/internal/schedulable-hosts")]
    assert all(x[2] == {"X-Internal-Token": "service-token"} for x in sent)


def test_room_is_counted_node_by_node(rv):
    rv.node("n2")
    rv.sizes["odd"] = (1, 5000)
    r = lease(rv, "a", 48, amount=3, flavor="odd")                  # 16 GB in all, but one of 5 GB on each
    assert r.status_code == 409 and "room for 2 of 3 servers of odd" in r.json()["detail"]
    assert lease(rv, "a", 48, amount=2, flavor="odd").status_code == 201


def test_servers_that_run_count_for_a_lease_that_starts_within_a_day(rv):
    assert rv.claim("vm1") == rv.claim("vm2") == 200
    assert lease(rv, "soon", 1, amount=3).status_code == 409
    assert lease(rv, "soon", 1, amount=2).status_code == 201
    assert lease(rv, "later", 30, amount=4).status_code == 201
    s = datetime.utcnow()
    free = rv.get("/capacity", params={"start": s.isoformat(), "end": (s + H / 2).isoformat()}).json()
    assert free["used"] == {"vcpus": 4, "ram_mb": 4096} and free["free"] == {"vcpus": 4, "ram_mb": 4096}


def test_nodes_that_take_no_servers_have_no_room(rv):
    rv.hosts = {"exclude_hosts": ["n1"], "only_hosts": None}
    assert lease(rv, "a", 48).status_code == 409
    rv.hosts = {"exclude_hosts": [], "only_hosts": []}
    assert lease(rv, "a", 48).status_code == 409


def test_a_lease_starts_keeps_its_room_and_ends(rv):
    x = lease(rv, "a", 1, amount=3).json()
    rv.keep()
    assert rv.slots() == {} and rv.get("/leases/a").json()["status"] == "pending"
    rv.at(hours=1.1)
    assert rv.get("/leases/a").json()["status"] == "starting"
    rv.keep(full=False)
    out = rv.get("/leases/a").json()
    assert (out["status"], out["held"], out["used"], out["servers"]) == ("active", 3, 0, [])
    assert rv.slots() == {x["id"]: {"n1": 3}}
    assert rv.claim("vm") == 200 and rv.claim("vm2") == 409          # one place was left for others
    assert rv.claim("mine", lease_id=x["id"], lease_only=True) == 200
    out = rv.get("/leases/a").json()
    assert (out["held"], out["used"], out["servers"]) == (3, 1, ["mine"])
    assert rv.get("/leases").json()["items"][0]["used"] == 1         # at once, not after the next round
    rv.keep()
    rv.down.add("placement")
    assert rv.get("/leases").json()["items"][0]["used"] == 1
    rv.down.clear()
    rv.at(hours=2.1)
    rv.keep(full=False)
    out = rv.get("/leases/a").json()
    assert (out["status"], out["held"], out["used"]) == ("expired", 0, 0) and rv.slots() == {}
    assert rv.claim("vm2") == 200


def test_a_lease_that_starts_now_has_its_room_at_once(rv):
    s = datetime.utcnow()
    r = rv.post("/leases", json={"name": "n", "flavor": "small", "amount": 2, "start_at": s.isoformat(), "end_at": (s + H).isoformat()})
    assert r.json()["status"] == "active" and list(rv.slots().values()) == [{"n1": 2}]


def test_a_full_cloud_gives_a_partial_lease_that_fills_up_later(rv):
    lease(rv, "a", 30, amount=3)                                     # admitted when nobody knew what would run
    for vm in ("1", "2", "3"):
        rv.claim(vm)
    rv.at(hours=30.1)
    rv.keep()
    out = rv.get("/leases/a").json()
    assert (out["status"], out["held"]) == ("partial", 1) and "room for 1 of 3" in out["reason"]
    assert lease(rv, "b", 30.5, amount=1).status_code == 409         # its missing places are not given to a new lease
    rv.placement.delete("/internal/allocations/1")
    rv.placement.delete("/internal/allocations/2")
    rv.keep(full=False)
    assert rv.get("/leases").json()["items"][0]["status"] == "partial"
    rv.keep()
    out = rv.get("/leases/a").json()
    assert (out["status"], out["held"], out["reason"]) == ("active", 3, None)


def test_a_deleted_lease_gives_the_room_back_even_when_placement_was_away(rv):
    lease(rv, "a", 0, amount=2), lease(rv, "b", 0, amount=2)
    rv.keep()
    assert len(rv.slots()) == 2
    assert rv.delete("/leases/a").status_code == 204 and len(rv.slots()) == 1
    rv.down.add("placement")
    assert rv.delete("/leases/b").status_code == 204
    rv.down.clear()
    assert len(rv.slots()) == 1
    rv.keep()
    assert rv.slots() == {}


@pytest.mark.parametrize("away", ["placement", "compute"])
def test_a_service_that_does_not_answer(rv, away):
    lease(rv, "a", 1, amount=2)
    rv.down.add(away)
    assert lease(rv, "b", 1).status_code == 503
    rv.at(hours=1.1)
    rv.keep(full=False)
    assert rv.get("/leases/a").json()["status"] == "starting"
    rv.down.clear()
    rv.keep(full=False)
    assert rv.get("/leases/a").json()["status"] == "active"
    rv.down.add("placement")
    assert rv.get("/leases/a").json()["held"] == 2                   # what was seen last
    rv.at(hours=2.1)
    rv.keep(full=False)
    rv.down.clear()
    assert rv.slots() != {}
    rv.keep(full=False)
    assert rv.slots() == {}


def test_leases_that_ended_before_the_upgrade_are_done(tmp_path):
    from sqlalchemy import create_engine, text
    from pathlib import Path
    from shared.migrate import upgrade
    root = Path(__file__).resolve().parents[2] / "services"
    url = f"sqlite:///{tmp_path / 'old.sqlite'}"
    upgrade("reservation", url, root, "reservation_0001")
    with create_engine(url).begin() as c:
        for id, end in (("old", "2020-01-01 00:00:00"), ("runs", "2090-01-01 00:00:00")):
            c.execute(text("INSERT INTO rsv_leases VALUES (:i, 'p', :i, '2019-01-01 00:00:00', :e, 'small', 1, 1, 512, '2019-01-01 00:00:00')"),
                      {"i": id, "e": end})
    upgrade("reservation", url, root)
    with create_engine(url).connect() as c:
        assert dict(c.execute(text("SELECT id, closed FROM rsv_leases")).all()) == {"old": 1, "runs": 0}
        assert set(c.execute(text("SELECT held, used FROM rsv_leases")).all()) == {(None, 0)}


def test_compute_reads_a_lease_as_the_user_who_makes_the_server(rv, monkeypatch):
    from shared.internal import on_behalf_headers
    monkeypatch.setenv("INTERNAL_TOKEN", "s3cret")
    x = lease(rv, "a", 1).json()
    rv.m.app.dependency_overrides.clear()                            # the real authentication
    user = {"sub": "u", "project_id": "p1", "role": "member", "roles": ["member"], "scope_type": "project"}
    r = rv.get("/leases/a", headers=on_behalf_headers(user))
    assert r.status_code == 200 and r.json()["id"] == x["id"], r.text
    assert rv.get(f"/leases/{x['id']}", headers=on_behalf_headers({**user, "project_id": "p2"})).status_code == 404
    assert rv.get("/leases/a", headers={"X-Internal-Token": "wrong"}).status_code == 401
