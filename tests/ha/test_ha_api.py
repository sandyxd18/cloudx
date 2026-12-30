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
        self.unfenced = []  # addresses unfenced at the NFS server
        self.unfence_error = None

    def unfence(self, address):
        if self.unfence_error:
            raise RuntimeError(self.unfence_error)
        self.unfenced.append(address)
        return "ok"

    up_error = None

    reserved, reserve_error = (), None

    def reserve(self, host):
        if self.reserve_error:
            raise RuntimeError(self.reserve_error)
        self.reserved += (host,)

    def open(self, host):
        self.reserved = tuple(h for h in self.reserved if h != host)

    def force_up(self, host):
        if self.up_error:
            raise RuntimeError(self.up_error)
        self.up = host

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
    ha.who["role"] = "admin"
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
    ha.who["role"] = "admin"
    items = {h["host"]: h for h in ha.get("/hosts").json()["items"]}
    assert items["h1"]["address"] == "172.20.0.178" and items["h2"]["address"] is None


def test_heartbeat_does_not_unfence(ha):
    ha.post("/internal/heartbeat/h1", json={}, headers=HB)
    with ha.m.SessionLocal() as db:
        db.get(ha.m.Host, "h1").state = "fenced"
        db.commit()
    ha.post("/internal/heartbeat/h1", json={}, headers=HB)
    ha.who["role"] = "admin"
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


def fenced_host(ha, address=None):
    body = {"address": address} if address else {}
    ha.post("/internal/heartbeat/h1", json=body, headers=HB)
    with ha.m.SessionLocal() as db:
        h = db.get(ha.m.Host, "h1")
        h.state, h.fails = "fenced", 3
        db.commit()
    ha.who["role"] = "admin"


def test_reset_unfences_the_address(ha):
    fenced_host(ha, "172.20.0.178")

    r = ha.post("/hosts/h1/reset")

    assert r.status_code == 200 and r.json()["state"] == "up"
    assert ha.fake.unfenced == ["172.20.0.178"]


def test_reset_without_an_address_skips_the_unfence(ha):
    fenced_host(ha)

    assert ha.post("/hosts/h1/reset").json()["state"] == "up"
    assert ha.fake.unfenced == []


def test_reset_whose_unfence_fails_is_502_and_the_host_stays_fenced_until_a_retry_works(ha):
    fenced_host(ha, "172.20.0.178")
    ha.fake.unfence_error = "worker timed out"

    r = ha.post("/hosts/h1/reset")

    assert r.status_code == 502 and "worker timed out" in r.text
    with ha.m.SessionLocal() as db:
        h = db.get(ha.m.Host, "h1")
        assert (h.state, h.fails) == ("fenced", 3)

    ha.fake.unfence_error = None
    assert ha.post("/hosts/h1/reset").json()["state"] == "up"
    assert ha.fake.unfenced == ["172.20.0.178"]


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

def test_which_hosts_are_silent(ha):
    """A host is there as long as its compute-worker or its watchdog is heard."""
    long_ago = datetime.utcnow() - timedelta(minutes=5)
    with ha.m.SessionLocal() as db:
        db.add_all([ha.m.Host(host="gone", last_seen=long_ago, state="up", fails=0),
                    ha.m.Host(host="stopped", last_seen=long_ago, watchdog_at=datetime.utcnow(), state="up", fails=0),
                    ha.m.Host(host="works", last_seen=datetime.utcnow(), state="up", fails=0)])
        db.commit()
    assert ha.get("/internal/hosts", headers=HB).json() == {"hosts": [{"host": "gone", "silent": True}, {"host": "stopped", "silent": False}, {"host": "works", "silent": False}]}


def test_watchdog_endpoints(ha):
    for u in ("/internal/protected-domains/h1", "/internal/hosts/h1", "/internal/hosts"):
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


def test_reset_forgets_that_the_host_was_blocked_at_the_nfs_server(ha):
    fenced_host(ha, "172.20.0.178")
    with ha.m.SessionLocal() as db:
        db.get(ha.m.Host, "h1").nfs_blocked = True
        db.commit()

    assert ha.post("/hosts/h1/reset").json()["state"] == "up"

    with ha.m.SessionLocal() as db:
        assert db.get(ha.m.Host, "h1").nfs_blocked is False


def test_reset_whose_unfence_fails_keeps_the_host_marked_as_blocked(ha):
    fenced_host(ha, "172.20.0.178")
    with ha.m.SessionLocal() as db:
        db.get(ha.m.Host, "h1").nfs_blocked = True
        db.commit()
    ha.fake.unfence_error = "worker timed out"

    assert ha.post("/hosts/h1/reset").status_code == 502

    with ha.m.SessionLocal() as db:
        assert db.get(ha.m.Host, "h1").nfs_blocked is True


def test_reset_makes_the_host_take_servers_again(ha):
    fenced_host(ha, "172.20.0.178")
    ha.fake.up_error = "compute-api is away"
    assert ha.post("/hosts/h1/reset").status_code == 502 and ha.get("/hosts").json()["items"][0]["state"] == "fenced"
    ha.fake.up_error = None
    assert ha.post("/hosts/h1/reset").status_code == 200 and ha.fake.up == "h1"


def test_a_host_cannot_be_reset_in_the_middle_of_its_recovery(ha):
    fenced_host(ha, "172.20.0.178")
    with ha.m.SessionLocal() as db:
        db.get(ha.m.Host, "h1").state = "recovering"
        db.commit()
    assert ha.post("/hosts/h1/reset").status_code == 409


def test_a_new_leader_does_not_take_a_dead_host_for_one_that_was_heard(ha):
    old = datetime.utcnow() - timedelta(hours=1)
    with ha.m.SessionLocal() as db:
        for state in ("up", "suspect", "recovering", "down", "fenced"):
            db.add(ha.m.Host(host=state, last_seen=old, state=state, fails=0))
        db.commit()
        ha.m.fresh_start(db)
        assert {h.host for h in db.query(ha.m.Host) if h.last_seen > old} == {"up", "suspect"}


def test_an_admin_reports_a_host(ha, monkeypatch):
    told = []
    monkeypatch.setattr(ha.m.recovery, "publish_event", lambda kind, payload: told.append(kind))
    ha.post("/internal/heartbeat/h1", json={}, headers=HB)
    body = {"host": "h1", "source": "pacemaker", "payload": "node h1 is offline"}
    assert ha.post("/notifications", json=body).status_code == 403 and ha.get("/notifications").status_code == 403
    ha.who["role"] = "admin"
    assert ha.post("/notifications", json={"host": "nobody"}).status_code == 404
    n = ha.post("/notifications", json=body)
    assert n.status_code == 202 and (n.json()["status"], n.json()["source"]) == ("running", "pacemaker") and told == ["host.down"]
    assert ha.post("/notifications", json=body).json()["status"] == "ignored"
    assert [(x["status"], x["payload"]) for x in ha.get("/notifications").json()["items"]] == [("ignored", body["payload"]), ("running", body["payload"])]
    assert ha.get("/hosts").json()["items"][0]["state"] == "recovering"


def test_only_a_failed_recovery_of_a_host_that_is_down_is_tried_again(ha):
    fenced_host(ha, "172.20.0.178")
    ha.who["role"] = "admin"
    m, now = ha.m, datetime.utcnow()
    with m.SessionLocal() as db:
        db.add(m.Notification(id="n", host="h1", source="monitor", status="failed", created_at=now, finished_at=now))
        db.add(m.Recovery(id="old", host="h1", server_id="s1", project_id="p1", status="failed", started_at=now))
        db.add(m.Recovery(id="r", notification_id="n", host="h1", server_id="s1", project_id="p1", status="failed", attempts=9, started_at=now + timedelta(seconds=1)))
        db.add(m.Recovery(id="ok", notification_id="n", host="h1", server_id="s2", project_id="p1", status="done", started_at=now))
        db.commit()
    assert [ha.post(f"/recoveries/{r}/retry").status_code for r in ("none", "old", "ok")] == [404, 409, 409]
    r = ha.post("/recoveries/r/retry")
    assert r.status_code == 202 and (r.json()["status"], r.json()["attempts"]) == ("pending", 0)
    assert ha.get("/hosts").json()["items"][0]["state"] == "recovering"
    with m.SessionLocal() as db:
        db.get(m.Recovery, "r").status, db.get(m.Host, "h1").state = "failed", "up"
        db.commit()
    assert ha.post("/recoveries/r/retry").status_code == 409


def admin(ha, *hosts):
    ha.who["role"] = "admin"
    for h in hosts:
        ha.post(f"/internal/heartbeat/{h}", json={}, headers=HB)
    return ha


def test_a_segment_is_made_changed_and_deleted(ha):
    assert ha.post("/segments", json={"name": "rack"}).status_code == 403 and ha.get("/segments").status_code == 403
    admin(ha, "h1", "h8")
    s = ha.post("/segments", json={"name": "rack", "recovery_method": "rh_priority"})
    assert s.status_code == 201 and (s.json()["recovery_method"], s.json()["max_down_percent"], s.json()["protect_all"]) == ("rh_priority", 50, False)
    assert ha.post("/segments", json={"name": "rack"}).status_code == 409
    assert ha.post("/segments", json={"name": "x", "recovery_method": "hope"}).status_code == 422
    assert ha.post("/segments", json={"name": "x", "max_down_percent": 0}).status_code == 422
    assert ha.patch("/segments/rack", json={"name": "row", "protect_all": True}).json()["protect_all"]
    assert ha.patch("/hosts/h1", json={"segment": "row"}).json()["segment"] == "row"
    assert ha.get("/segments/row").json()["hosts"] == ["h1"]
    assert ha.delete("/segments/row").status_code == 409   # it has a host
    assert ha.patch("/hosts/h1", json={"segment": None}).json()["segment"] is None
    assert ha.delete("/segments/row").status_code == 204 and ha.get("/segments").json()["items"] == []
    assert ha.patch("/hosts/h1", json={"segment": "row"}).status_code == 404


def test_a_reserved_host_is_empty_and_in_a_segment(ha):
    admin(ha, "h1", "h8")
    ha.post("/segments", json={"name": "rack"})
    assert ha.patch("/hosts/h8", json={"reserved": True}).status_code == 409   # no segment
    assert ha.patch("/hosts/h1", json={"segment": "rack", "reserved": True}).status_code == 409   # it has servers
    assert ha.get("/hosts").json()["items"][0]["segment"] is None   # nothing of it was done
    ha.fake.reserve_error = "compute-api is away"
    assert ha.patch("/hosts/h8", json={"segment": "rack", "reserved": True}).status_code == 502
    ha.fake.reserve_error = None
    assert ha.patch("/hosts/h8", json={"segment": "rack", "reserved": True}).json()["reserved"] and ha.fake.reserved == ("h8",)
    assert ha.patch("/hosts/h8", json={"segment": None}).status_code == 409
    assert ha.patch("/hosts/h8", json={"segment": None, "reserved": False}).status_code == 200 and ha.fake.reserved == ()


def test_maintenance(ha):
    admin(ha, "h1")
    assert ha.patch("/hosts/nobody", json={"maintenance": True}).status_code == 404
    assert ha.patch("/hosts/h1", json={"maintenance": True}).json()["maintenance"]
    assert ha.post("/notifications", json={"host": "h1"}).json()["status"] == "ignored"
    with ha.m.SessionLocal() as db:
        db.get(ha.m.Host, "h1").state = "recovering"
        db.commit()
    assert ha.patch("/hosts/h1", json={"maintenance": False}).status_code == 409


def test_the_watchdog_guards_every_server_of_a_segment_that_protects_all(ha):
    admin(ha, "h1")
    ha.post("/segments", json={"name": "rack", "protect_all": True})
    assert ha.get("/internal/protected-domains/h1", headers=HB).json() == {"domains": []}
    ha.patch("/hosts/h1", json={"segment": "rack"})
    assert ha.get("/internal/protected-domains/h1", headers=HB).json() == {"domains": ["dom-s1", "dom-s2"]}


def test_the_watchdog_says_what_does_not_work_and_hears_who_its_peers_are(ha):
    for h, address in (("h1", "10.0.0.1"), ("h2", "10.0.0.2"), ("h3", None), ("h4", "10.0.0.4"), ("h5", "fd00::5")):
        ha.post(f"/internal/heartbeat/{h}", json={"address": address}, headers=HB)
    assert ha.post("/internal/watchdog/h2", json={"port": 8021}, headers=HB).json()["peers"] == []
    ha.post("/internal/watchdog/h3", json={"port": 8021}, headers=HB)
    ha.post("/internal/watchdog/h5", json={"port": 9021}, headers=HB)
    r = ha.post("/internal/watchdog/h1", json={"port": 8021, "down": ["libvirtd does not run", "ovn-controller does not run"]}, headers=HB)
    assert r.json() == {"ok": True, "peers": ["http://10.0.0.2:8021", "http://[fd00::5]:9021"]}   # h4 has no watchdog, h3 no address
    with ha.m.SessionLocal() as db:
        assert db.get(ha.m.Host, "h1").reported == "libvirtd does not run; ovn-controller does not run"
    assert ha.post("/internal/watchdog/h1", headers=HB).status_code == 200   # a watchdog of before
    with ha.m.SessionLocal() as db:
        assert db.get(ha.m.Host, "h1").reported is None
        db.get(ha.m.Host, "h2").watchdog_at = datetime.utcnow() - timedelta(minutes=5)
        db.commit()
    assert ha.post("/internal/watchdog/h1", json={"port": 8021}, headers=HB).json()["peers"] == ["http://[fd00::5]:9021"]


def test_a_new_leader_does_not_take_a_silent_worker_for_one_that_was_heard(ha):
    old = datetime.utcnow() - timedelta(hours=1)
    with ha.m.SessionLocal() as db:
        db.add(ha.m.Host(host="h1", last_seen=old, state="up", fails=0, faults="cloudx-compute-worker is silent"))
        db.commit()
        ha.m.fresh_start(db)
        assert db.get(ha.m.Host, "h1").last_seen == old


def test_an_admin_sees_what_does_not_work_on_a_host(ha):
    ha.post("/internal/heartbeat/h1", json={}, headers=HB)
    ha.post("/internal/watchdog/h1", json={"port": 8021}, headers=HB)
    ha.post("/internal/heartbeat/h2", json={}, headers=HB)
    with ha.m.SessionLocal() as db:
        db.get(ha.m.Host, "h1").faults = "libvirtd does not run"
        db.commit()
    ha.who["role"] = "admin"
    seen = {h["host"]: (h["faults"], h["watchdog"]) for h in ha.get("/hosts").json()["items"]}
    assert seen == {"h1": ("libvirtd does not run", True), "h2": (None, False)}
