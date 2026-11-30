import importlib
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from shared.auth_middleware import require_auth
from shared.ha_logic import SHARED_CEPH, SHARED_NFS


class FakeApi:
    def __init__(self):
        self.host = "h1"
        self.vols = ["h2"]
        self.project = "p1"

    names = {"web": "s9"}  # compute-api resolves a server name as well as an id

    def server(self, sid):
        return {"id": self.names.get(sid, sid), "host": self.host, "project_id": self.project, "status": "ACTIVE"}

    def server_volume_hosts(self, sid):
        # block-store records the server id in attached_to_server_id: a name matches no volume
        return [] if sid in self.names else self.vols

    def servers(self):
        return [{"id": "s1", "host": "h1", "libvirt_domain_name": "dom-s1", "status": "ACTIVE"},
                {"id": "s2", "host": "h1", "libvirt_domain_name": "dom-s2", "status": "ACTIVE"},
                {"id": "s3", "host": "h2", "libvirt_domain_name": "dom-s3", "status": "ACTIVE"}]


@pytest.fixture
def ha(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'ha.sqlite'}")
    monkeypatch.setenv("INTERNAL_TOKEN", "tok")
    import services.ha.app.main as m
    m = importlib.reload(m)
    m.Base.metadata.create_all(bind=m.engine)
    fake = FakeApi()
    monkeypatch.setattr(m, "make_api", lambda: fake)
    monkeypatch.setattr(m, "start_monitor", lambda: None)
    who = {"project_id": "p1", "role": "member"}
    m.app.dependency_overrides[require_auth] = lambda: who
    c = TestClient(m.app)
    c.who, c.fake, c.m = who, fake, m
    return c


HB = {"X-Internal-Token": "tok"}


def test_heartbeat_upserts_and_requires_token(ha):
    assert ha.post("/internal/heartbeat/h1", json={"initiator_iqn": "iqn.a"}).status_code in (401, 403)
    assert ha.post("/internal/heartbeat/h1", json={"initiator_iqn": "iqn.a"}, headers=HB).status_code == 200
    ha.post("/internal/heartbeat/h1", json={}, headers=HB)
    h = ha.get("/hosts").json()["items"][0]
    assert h["host"] == "h1" and h["state"] == "up" and h["has_iqn"]


def test_heartbeat_stores_the_address_and_keeps_it_when_a_later_beat_has_none(ha):
    ha.post("/internal/heartbeat/h1", json={"address": "172.20.0.178"}, headers=HB)
    ha.post("/internal/heartbeat/h1", json={"initiator_iqn": "iqn.a"}, headers=HB)
    with ha.m.SessionLocal() as db:
        assert db.get(ha.m.Host, "h1").address == "172.20.0.178"


def test_hosts_listing_shows_the_address(ha):
    ha.post("/internal/heartbeat/h1", json={"address": "172.20.0.178"}, headers=HB)
    ha.post("/internal/heartbeat/h2", json={}, headers=HB)
    items = {h["host"]: h for h in ha.get("/hosts").json()["items"]}
    assert items["h1"]["address"] == "172.20.0.178" and items["h2"]["address"] is None


def test_heartbeat_does_not_unfence(ha):
    ha.post("/internal/heartbeat/h1", json={}, headers=HB)
    with ha.m.SessionLocal() as db:
        db.get(ha.m.Host, "h1").state = "fenced"
        db.commit()
    ha.post("/internal/heartbeat/h1", json={}, headers=HB)
    assert ha.get("/hosts").json()["items"][0]["state"] == "fenced"


def test_protect_rejects_volume_on_own_host(ha):
    ha.fake.vols = ["h2", "h1"]
    assert ha.put("/protected/s1").status_code == 422
    ha.fake.vols = []
    assert ha.put("/protected/s1").status_code == 422
    ha.fake.vols = [None]
    assert ha.put("/protected/s1").status_code == 422


def test_protect_accepts_a_server_whose_volumes_are_on_ceph(ha):
    ha.fake.vols = [SHARED_CEPH]
    assert ha.put("/protected/s1").status_code == 200
    ha.fake.vols = [SHARED_CEPH, "h2"]  # Ceph and an LVM volume on another node
    assert ha.put("/protected/s1").status_code == 200


def test_protect_still_refuses_an_lvm_volume_on_the_servers_node_next_to_ceph(ha):
    ha.fake.vols = [SHARED_CEPH, "h1"]
    assert ha.put("/protected/s1").status_code == 422
    ha.fake.vols = [SHARED_CEPH, None]  # a volume of unknown host next to a Ceph one
    assert ha.put("/protected/s1").status_code == 422


def test_protect_accepts_a_server_whose_volumes_are_on_nfs(ha):
    ha.fake.vols = [SHARED_NFS]
    assert ha.put("/protected/s1").status_code == 200
    ha.fake.vols = [SHARED_NFS, SHARED_CEPH, "h2"]  # NFS, Ceph and an LVM volume on another node
    assert ha.put("/protected/s1").status_code == 200


def test_protect_still_refuses_an_lvm_volume_on_the_servers_node_next_to_nfs(ha):
    ha.fake.vols = [SHARED_NFS, "h1"]
    assert ha.put("/protected/s1").status_code == 422
    ha.fake.vols = [SHARED_NFS, None]  # a volume of unknown host next to an NFS one
    assert ha.put("/protected/s1").status_code == 422


def test_protect_ok_and_tenant_isolation(ha):
    assert ha.put("/protected/s1").status_code == 200
    assert ha.put("/protected/s1").status_code == 200  # idempotent
    assert len(ha.get("/protected").json()["items"]) == 1
    ha.fake.project = "p2"
    assert ha.put("/protected/s2").status_code == 404
    ha.who["project_id"] = "p3"
    assert ha.get("/protected").json()["items"] == []
    assert ha.delete("/protected/s1").status_code == 404
    ha.who["project_id"] = "p1"
    assert ha.delete("/protected/s1").status_code == 204


def test_reset_admin_only(ha):
    ha.post("/internal/heartbeat/h1", json={}, headers=HB)
    with ha.m.SessionLocal() as db:
        h = db.get(ha.m.Host, "h1")
        h.state, h.fails = "fenced", 3
        db.commit()
    assert ha.post("/hosts/h1/reset").status_code == 403
    ha.who["role"] = "admin"
    assert ha.post("/hosts/h1/reset").json()["state"] == "up"
    assert ha.post("/hosts/nope/reset").status_code == 404


def test_taking_the_leader_lock_refreshes_last_seen_and_a_follower_does_not(ha):
    old = datetime.utcnow() - timedelta(hours=1)
    with ha.m.SessionLocal() as db:
        db.add(ha.m.Host(host="h9", last_seen=old, state="up", fails=0))
        db.commit()

    class Conn:
        def __init__(self, got): self.got, self.closed, self.dead = got, False, False
        def execute(self, q, p=None):
            if self.dead: raise RuntimeError("gone")
            class R:
                def scalar(s, got=self.got): return got
            return R()
        def close(self): self.closed = True

    m = ha.m
    m.engine = type("E", (), {"dialect": type("D", (), {"name": "postgresql"})(), "connect": lambda s: nxt[0]})()
    m._lock_conn = None
    nxt = [Conn(False)]
    assert m.is_leader() is False and nxt[0].closed
    with m.SessionLocal() as db:                      # follower: last_seen untouched
        assert db.get(m.Host, "h9").last_seen == old
    nxt[0] = held = Conn(True)
    assert m.is_leader() is True
    with m.SessionLocal() as db:
        assert db.get(m.Host, "h9").last_seen > old + timedelta(minutes=59)
    assert m.is_leader() is True                      # keeps it without retaking
    held.dead = True
    nxt[0] = Conn(False)
    assert m.is_leader() is False and held.closed     # lock connection died, another instance holds the lock
    m._lock_conn = None

def test_watchdog_endpoints(ha):
    for u in ("/internal/protected-domains/h1", "/internal/hosts/h1"):
        assert ha.get(u).status_code in (401, 403)
    assert ha.post("/internal/watchdog/h1").status_code in (401, 403)
    ha.put("/protected/s1")
    ha.fake.vols = ["h2"]
    assert ha.get("/internal/protected-domains/h1", headers=HB).json() == {"domains": ["dom-s1"]}
    assert ha.get("/internal/hosts/h1", headers=HB).status_code == 404
    ha.post("/internal/heartbeat/h1", json={}, headers=HB)
    assert ha.get("/internal/hosts/h1", headers=HB).json() == {"state": "up"}
    assert ha.post("/internal/watchdog/h1", headers=HB).status_code == 200
    with ha.m.SessionLocal() as db:
        assert db.get(ha.m.Host, "h1").watchdog_at is not None


def test_protect_and_unprotect_accept_a_server_name(ha):
    # `cloudx ha protect web` sends the name; the volumes are attached to the id, and the row is keyed by the id
    assert ha.put("/protected/web").status_code == 200
    items = ha.get("/protected").json()["items"]
    assert [i["server_id"] for i in items] == ["s9"]
    assert ha.put("/protected/s9").status_code == 200  # the same server by id: still one row
    assert len(ha.get("/protected").json()["items"]) == 1
    assert ha.delete("/protected/web").status_code == 204
    assert ha.get("/protected").json()["items"] == []
    assert ha.delete("/protected/web").status_code == 404
