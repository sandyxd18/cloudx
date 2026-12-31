import hashlib
import importlib

import pytest
from fastapi.testclient import TestClient

from shared.auth_middleware import require_auth, require_internal


class Fake:
    """Stands in for the other CloudX APIs; records what exists so cleanup can be asserted."""

    def __init__(self, fail_on=None):
        self.alive: set[str] = set()
        self.calls: list[tuple] = []
        self.fail_on = fail_on
        self.n = 0
        self.server_status = "ACTIVE"
        self.on_server = None  # called when a server is created (the VM "calls back")
        self.backup_status = "available"

    def _new(self, kind):
        self.n += 1
        i = f"{kind}{self.n}"
        self.alive.add(i)
        return i

    def call(self, svc, method, path, body=None, ok=(200, 201, 202, 204)):
        from services.database.app import provision
        self.calls.append((svc, method, path, body))
        key = f"{method} {path.split('?')[0]}"
        if self.fail_on and key.startswith(self.fail_on):
            raise provision.Failure(f"boom {key}")
        parts = path.strip("/").split("/")
        if method == "POST" and path == "/security-groups":
            return {"id": self._new("sg")}
        if method == "GET" and parts[0] == "networks":
            return {"subnets": ["sub1"]}
        if method == "GET" and parts[0] == "subnets":
            return {"cidr": "10.0.0.0/24"}
        if method == "POST" and path == "/volumes":
            return {"id": self._new("vol")}
        if method == "POST" and path == "/share-networks":
            return {"id": self._new("sn")}
        if method == "POST" and path == "/shares":
            return {"id": self._new("sh")}
        if method == "POST" and path == "/containers":
            return {"id": self._new("ct")}
        if method == "POST" and path == "/servers":
            sid = self._new("srv")
            if self.on_server:
                self.on_server(sid)
            return {"id": sid}
        if method == "POST" and path.endswith("/backup"):
            return {"id": self._new("bk"), "status": "creating"}
        if method == "POST" and path.endswith("/restore"):
            return {"id": self._new("vol")}
        if method == "GET" and parts[0] == "backups":
            return {"status": self.backup_status}
        if method == "GET" and parts[0] == "volumes":
            return {"status": "available"}
        if method == "POST" and path.endswith("/access"):
            return {"id": self._new("rule")}
        if method == "GET":
            if parts[0] in ("servers", "containers", "shares", "share-networks") and parts[1] not in self.alive:
                return {"status": "DELETED"} if parts[0] == "servers" else None
            if parts[0] == "servers":
                return {"status": self.server_status, "ip_address": "10.0.0.50"}
            if parts[0] == "containers" and len(parts) == 3:
                return {"logs": "init process complete\nready to accept connections\ninit process done\nready for connections\n"}
            if parts[0] == "containers":
                return {"status": "running", "ip": "10.0.0.60"}
            if parts[0] == "shares":
                return {"status": "available"}
            if parts[0] == "share-networks":
                return {"id": parts[1], "status": "active", "ip": "10.0.0.9"}
        if method == "DELETE":
            self.alive.discard(parts[1] if parts[0] != "shares" or len(parts) == 2 else parts[3])
            return {}
        return {}


@pytest.fixture
def db(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'db.sqlite'}")
    import services.database.app.main as m
    m = importlib.reload(m)
    m.provision.POLL = 0
    m.provision.TIMEOUT = {"vm": 1, "container": 1, "step": 1, "backup": 1}
    m.Base.metadata.create_all(bind=m.engine)
    fake = Fake()
    monkeypatch.setattr(m, "run_async", lambda fn, *a: fn(*a))
    monkeypatch.setattr(m, "make_api", lambda headers: fake)
    who = {"project_id": "p1", "role": "member"}
    m.app.dependency_overrides[require_auth] = lambda: who
    m.app.dependency_overrides[require_internal] = lambda: None
    c = TestClient(m.app, headers={"X-Auth-Token": "t"})
    c.who, c.fake, c.m, c.events = who, fake, m, []
    for module in (m, m.provision):
        monkeypatch.setattr(module, "publish_event", lambda t, p: c.events.append((t, p)))
    fake.on_server = lambda sid: None
    return c


VM = {"name": "d1", "engine": "postgresql", "backend": "vm", "network_id": "n1", "image": "ubuntu", "flavor": "small"}


AGENT = "a" * 64      # the token that the server makes
SEEN = {"seen": {"version": "16.4", "connections": 1, "max_connections": 100, "databases": [], "users": []}, "disk": {"size": 100, "used": 7}}


def sync(c, iid, token=AGENT, **more):
    return c.post(f"/internal/db-agent/{iid}/sync", headers={"X-Database-Agent": token}, json={**SEEN, **more})


def ready_cb(c, iid, token, agent=AGENT):
    """The server joins, and its agent sees the database."""
    r = c.post(f"/internal/db-agent/{iid}/join", headers={"X-Ready-Token": token}, json={"hash": hashlib.sha256(agent.encode()).hexdigest()})
    return sync(c, iid, agent) if r.status_code == 200 else r


def vm_ready(c, body):
    """Create a VM instance; the 'VM' calls back as soon as the server exists. Returns (id, response)."""
    seen = {}

    def cb(_sid):
        import re
        ud = [x[3]["user_data"] for x in c.fake.calls if x[2] == "/servers"][-1]
        tok = re.search(r"X-Ready-Token: (\S+)'", ud).group(1)
        iid = re.search(r"db-agent/([^/']+)/join'", ud).group(1)
        seen["r"] = ready_cb(c, iid, tok)
    c.fake.on_server = cb
    r = c.post("/instances", json=body)
    return r, seen.get("r")


def test_vm_local(db):
    r, cb = vm_ready(db, VM)
    assert r.status_code == 201 and r.json()["password"] and cb.status_code == 200
    i = db.get(f"/instances/{r.json()['id']}").json()
    assert i["status"] == "active" and i["host"] == "10.0.0.50" and i["port"] == 5432 and "password" not in i
    sg_rule = next(x for x in db.fake.calls if x[2].endswith("/rules"))
    assert sg_rule[3]["port_min"] == 5432 and sg_rule[3]["remote_ip_prefix"] == "10.0.0.0/24"
    assert not any(x[0] == "block" or x[0] == "file" for x in db.fake.calls)


def test_vm_block_and_file(db):
    r, _ = vm_ready(db, {**VM, "name": "b", "engine": "mariadb", "storage": "block", "size_gb": 5})
    assert db.get(f"/instances/{r.json()['id']}").json()["status"] == "active"
    assert ("block", "POST", "/volumes/vol2/attach", {"server": "srv3"}) in db.fake.calls
    r, _ = vm_ready(db, {**VM, "name": "f", "engine": "mariadb", "storage": "file", "size_gb": 5})
    assert db.get(f"/instances/{r.json()['id']}").json()["status"] == "active"
    acc = next(x for x in db.fake.calls if x[2].endswith("/access"))
    assert acc[3] == {"to": "10.0.0.50", "level": "rw"}
    ud = [x[3]["user_data"] for x in db.fake.calls if x[2] == "/servers"][-1]
    assert "10.0.0.9:/sh" in ud


def test_container(db):
    r = db.post("/instances", json={"name": "c", "engine": "postgresql", "backend": "container", "network_id": "n1"})
    assert r.status_code == 201
    i = db.get(f"/instances/{r.json()['id']}").json()
    assert i["status"] == "active" and i["host"] == "10.0.0.60"
    c = next(x[3] for x in db.fake.calls if x[2] == "/containers")
    assert c["data_path"] == "/var/lib/postgresql/data" and c["image"] == "postgres:16"


@pytest.mark.parametrize("extra", [
    {"backend": "container", "storage": "block", "size_gb": 5}, {"backend": "container", "storage": "file", "size_gb": 5},
    {"storage": "block"}, {"storage": "file", "size_gb": 5}, {"engine": "mysql"}, {"password": "short"}, {"allowed_cidr": "0.0.0.0/0"},
    {"image": None}, {"storage": "nope"},
])
def test_rejected(db, extra):
    assert db.post("/instances", json={**VM, **extra}).status_code == 422


def test_duplicate_and_isolation(db):
    vm_ready(db, VM)
    assert db.post("/instances", json=VM).status_code == 409
    iid = db.get("/instances").json()["items"][0]["id"]
    db.who.update(project_id="p2")
    assert db.get(f"/instances/{iid}").status_code == 404
    assert db.get("/instances").json()["items"] == []


def test_callback_single_use_and_wrong_token(db):
    seen = {}

    def cb(_sid):
        import re
        ud = [x[3]["user_data"] for x in db.fake.calls if x[2] == "/servers"][-1]
        seen["tok"] = re.search(r"X-Ready-Token: (\S+)'", ud).group(1)
        seen["id"] = re.search(r"db-agent/([^/']+)/join'", ud).group(1)
        seen["bad"] = ready_cb(db, seen["id"], "wrong").status_code
        seen["ok"] = ready_cb(db, seen["id"], seen["tok"]).status_code
        seen["again"] = ready_cb(db, seen["id"], seen["tok"]).status_code      # it did not hear the answer
        seen["other"] = ready_cb(db, seen["id"], seen["tok"], agent="b" * 64).status_code
    db.fake.on_server = cb
    db.post("/instances", json=VM)
    assert (seen["bad"], seen["ok"], seen["again"], seen["other"]) == (403, 200, 200, 403)
    assert ready_cb(db, "nope", "").status_code == 403


STEPS = ["POST /security-groups", "POST /volumes", "POST /servers", "POST /volumes/vol2/attach"]


@pytest.mark.parametrize("step", STEPS)
def test_failure_keeps_record_and_delete_cleans(db, step):
    db.fake.fail_on = step
    r = db.post("/instances", json={**VM, "storage": "block", "size_gb": 3})
    iid = r.json()["id"]
    i = db.get(f"/instances/{iid}").json()
    assert i["status"] == "error" and "boom" in i["error"]
    db.fake.fail_on = None
    assert db.delete(f"/instances/{iid}").status_code == 202
    assert db.get(f"/instances/{iid}").status_code == 404
    assert db.fake.alive == set()


def test_failure_on_file_chain_cleans(db):
    db.fake.fail_on = "POST /shares/sh"  # the access rule
    r = db.post("/instances", json={**VM, "engine": "mariadb", "storage": "file", "size_gb": 3})
    iid = r.json()["id"]
    assert db.get(f"/instances/{iid}").json()["status"] == "error"
    db.fake.fail_on = None
    db.delete(f"/instances/{iid}")
    assert db.get(f"/instances/{iid}").status_code == 404 and db.fake.alive == set()


def test_delete_container_and_power(db):
    r = db.post("/instances", json={"name": "c", "engine": "mariadb", "backend": "container", "network_id": "n1"})
    iid = r.json()["id"]
    assert db.post(f"/instances/{iid}/start").status_code == 409
    assert db.post(f"/instances/{iid}/stop").json()["status"] == "stopped"
    assert ("container", "POST", "/containers/ct2/stop", None) in db.fake.calls
    assert db.post(f"/instances/{iid}/start").json()["status"] == "active"
    db.delete(f"/instances/{iid}")
    assert db.get("/instances").json()["items"] == [] and db.fake.alive == set()


def test_restart_marks_stale_rows(db, monkeypatch):
    m = db.m
    with m.SessionLocal() as s:
        s.add(m.Instance(id="x", name="x", project_id="p1", engine="postgresql", backend="vm", storage="local",
                         network_id="n", status="building", beat_at=m.datetime.utcnow() - m.timedelta(minutes=5)))
        s.commit()
    with m.engine.begin() as cx:
        cx.exec_driver_sql("create table alembic_version_database (version_num varchar)")
    monkeypatch.setattr(m, "_sweeps", lambda: None)   # its thread would go on, and work in the tests after this one
    with TestClient(m.app):
        pass
    assert db.get("/instances/x").json()["status"] == "error"


# ── backup / restore ──────────────────────────────────────────────────────────

BLOCK = {**VM, "storage": "block", "size_gb": 5}

def active_block(c, name="d1", engine="postgresql"):
    r, _ = vm_ready(c, {**BLOCK, "name": name, "engine": engine})
    return r.json()["id"]

def test_backup_rejects_what_it_cannot_cover(db):
    for body in ({**VM, "name": "loc"}, {**VM, "name": "ct", "backend": "container"}):
        r, _ = vm_ready(db, body)
        iid = r.json()["id"]
        if body["backend"] == "container":
            db.m.SessionLocal().execute(db.m.Instance.__table__.update().values(status="active"))
        assert db.post(f"/instances/{iid}/backups", json={}).status_code == 422

def test_backup_needs_an_active_instance(db):
    iid = active_block(db)
    with db.m.SessionLocal() as s:
        s.get(db.m.Instance, iid).status = "stopped"
        s.commit()
    assert db.post(f"/instances/{iid}/backups", json={}).status_code == 409

def test_backup_calls_block_store_and_completes(db):
    iid = active_block(db)
    vol = db.get(f"/instances/{iid}").json()
    r = db.post(f"/instances/{iid}/backups", json={"name": "b1"})
    assert r.status_code == 202
    call = next(x for x in db.fake.calls if x[2].endswith("/backup"))
    assert call[2].startswith("/volumes/vol")
    b = db.get(f"/backups/{r.json()['id']}").json()
    assert b["status"] == "available" and b["engine"] == "postgresql" and b["size_gb"] == 5 and vol["storage"] == "block"

def test_backup_error_is_recorded(db):
    iid = active_block(db)
    db.fake.backup_status = "error"
    bid = db.post(f"/instances/{iid}/backups", json={}).json()["id"]
    assert db.get(f"/backups/{bid}").json()["status"] == "error"

def test_backup_survives_instance_delete_and_is_tenant_scoped(db):
    iid = active_block(db)
    bid = db.post(f"/instances/{iid}/backups", json={}).json()["id"]
    db.delete(f"/instances/{iid}")
    assert db.get(f"/backups/{bid}").status_code == 200
    db.who["project_id"] = "p2"
    assert db.get(f"/backups/{bid}").status_code == 404
    assert db.get("/backups").json()["items"] == []
    assert db.delete(f"/backups/{bid}").status_code == 404
    db.who["project_id"] = "p1"
    assert db.delete(f"/backups/{bid}").status_code == 202
    assert db.get(f"/backups/{bid}").status_code == 404
    assert any(x[1] == "DELETE" and x[2].startswith("/backups/bk") for x in db.fake.calls)

RESTORE = {"name": "r1", "network_id": "n1", "image": "ubuntu", "flavor": "small"}

def test_restore_builds_from_the_backup_volume(db):
    iid = active_block(db)
    bid = db.post(f"/instances/{iid}/backups", json={}).json()["id"]
    n = len(db.fake.calls)
    seen = {}

    def cb(_sid):
        import re
        ud = [x[3]["user_data"] for x in db.fake.calls if x[2] == "/servers"][-1]
        seen["ud"] = ud
        seen["r"] = ready_cb(db, re.search(r"db-agent/([^/']+)/join'", ud).group(1), re.search(r"X-Ready-Token: (\S+)'", ud).group(1))
    db.fake.on_server = cb
    r = db.post(f"/backups/{bid}/restore", json=RESTORE)
    assert r.status_code == 201 and r.json()["password"] and r.json()["engine"] == "postgresql"
    new = db.fake.calls[n:]
    assert not any(x[2] == "/volumes" for x in new)                     # not an empty volume
    assert any(x[2].startswith("/backups/bk") and x[2].endswith("/restore") for x in new)
    assert "mkfs" not in seen["ud"].split("DEV=")[0] and "pg_createcluster" not in seen["ud"]
    assert db.get(f"/instances/{r.json()['id']}").json()["status"] == "active"

def test_restore_refuses_unfinished_backup_and_duplicate_name(db):
    iid = active_block(db)
    db.fake.backup_status = "creating"
    db.m.provision.TIMEOUT["backup"] = 0
    bid = db.post(f"/instances/{iid}/backups", json={}).json()["id"]
    assert db.post(f"/backups/{bid}/restore", json=RESTORE).status_code == 409
    db.fake.backup_status = "available"
    with db.m.SessionLocal() as s:
        s.get(db.m.Backup, bid).status = "available"
        s.commit()
    assert db.post(f"/backups/{bid}/restore", json={**RESTORE, "name": "d1"}).status_code == 409

def test_a_restart_goes_on_with_a_backup_that_is_creating(db, monkeypatch):
    iid = active_block(db)
    bid = db.post(f"/instances/{iid}/backups", json={}).json()["id"]
    with db.m.SessionLocal() as s:
        b = s.get(db.m.Backup, bid)
        b.status, b.beat_at = "creating", None
        s.commit()
    db.m.require_schema = lambda *a: None  # sqlite test db has no alembic version table
    monkeypatch.setattr(db.m, "_sweeps", lambda: None)   # its thread would go on, and work in the tests after this one
    db.m.startup()
    assert db.get(f"/backups/{bid}").json()["status"] == "available"


# ── reaper support: ready_at + stale-errors ───────────────────────────────────

def test_ready_at_and_stale_errors(db):
    from datetime import datetime, timedelta
    ok, _ = vm_ready(db, {**VM, "name": "good"})
    bad = db.post("/instances", json={**VM, "name": "bad", "image": "ubuntu"}).json()["id"]
    old = datetime.utcnow() - timedelta(hours=30)
    with db.m.SessionLocal() as s:
        assert s.get(db.m.Instance, ok.json()["id"]).ready_at is not None
        b = s.get(db.m.Instance, bad)
        b.status, b.ready_at, b.created_at = "error", None, old
        g = s.get(db.m.Instance, ok.json()["id"])
        g.status, g.created_at = "error", old   # was ready once: not reaped
        s.commit()
    assert db.get("/internal/stale-errors?hours=24").json()["items"] == [{"id": bad, "kind": "database"}]
    assert db.get("/internal/stale-errors?hours=48").json()["items"] == []


# ── backup schedule ───────────────────────────────────────────────────────────

def test_schedule_validation_and_due_and_retention(db):
    from datetime import datetime, timedelta
    iid = active_block(db)
    put = lambda b: db.put(f"/instances/{iid}/backup-schedule", json=b)
    assert put({"every_hours": 0, "keep": 1}).status_code == 422
    assert put({"every_hours": 6}).status_code == 422          # keep missing
    assert put({"every_hours": 6, "keep": 2}).json()["backup_keep"] == 2
    due = lambda: [x["id"] for x in db.get("/internal/backup-due").json()["items"]]
    assert due() == [iid]                                        # never backed up
    manual = db.post(f"/instances/{iid}/backups", json={}).json()["id"]
    assert due() == [iid]                                        # a manual backup does not satisfy the schedule
    ids = [db.post(f"/instances/{iid}/backups?scheduled=1", json={}).json()["id"] for _ in range(3)]
    assert due() == []
    with db.m.SessionLocal() as s:
        for n, b in enumerate(ids):                              # oldest first
            s.get(db.m.Backup, b).created_at = datetime.utcnow() - timedelta(hours=30 - n)
        s.get(db.m.Backup, manual).created_at = datetime.utcnow() - timedelta(hours=99)
        s.commit()
    assert due() == [iid]                                        # newest scheduled is 28 h old, > 6 h
    assert [x["id"] for x in db.get("/internal/backup-expired").json()["items"]] == [ids[0]]   # keep 2 newest; manual untouched
    assert put({"every_hours": None, "keep": None}).json()["backup_every_hours"] is None
    assert due() == [] and db.get("/internal/backup-expired").json()["items"] == []

def test_schedule_rejects_local_storage(db):
    r, _ = vm_ready(db, {**VM, "name": "loc"})
    assert db.put(f"/instances/{r.json()['id']}/backup-schedule", json={"every_hours": 1, "keep": 1}).status_code == 422
