"""What the other services see of a database: the quota, the rules of who may do what, and the events."""
import pytest

from tests.database.test_database_api import VM, db, sync, vm_ready  # noqa: F401

BLOCK = {**VM, "storage": "block", "size_gb": 5}
CT = {"engine": "postgresql", "backend": "container", "network_id": "n1"}


def limits(monkeypatch, m, given):
    class R:
        raise_for_status = staticmethod(lambda: None)
        json = staticmethod(lambda: given)
    monkeypatch.setattr(m.requests, "get", lambda url, **k: R)


def test_the_quota_of_the_project(db, monkeypatch):  # noqa: F811
    limits(monkeypatch, db.m, {"max_databases": 1})
    assert db.post("/instances", json={**CT, "name": "a"}).status_code == 201
    r = db.post("/instances", json={**CT, "name": "b"})
    assert r.status_code == 413 and "max_databases is 1" in r.json()["detail"] and len(db.get("/instances").json()["items"]) == 1


def test_the_quota_of_the_domain_and_a_restore(db, monkeypatch):  # noqa: F811
    r, _ = vm_ready(db, BLOCK)
    b = db.post(f"/instances/{r.json()['id']}/backups", json={}).json()
    limits(monkeypatch, db.m, {"max_databases": 9, "domain": {"domain_id": "d", "project_ids": ["p1", "p9"], "caps": {"max_databases": 1}}})
    r = db.post(f"/backups/{b['id']}/restore", json={"name": "r", "network_id": "n1", "image": "ubuntu", "flavor": "small"})
    assert r.status_code == 413 and "max_databases" in r.json()["detail"]


def test_a_rule_closes_an_action(db, monkeypatch, tmp_path):  # noqa: F811
    r, _ = vm_ready(db, VM)
    url = f"/instances/{r.json()['id']}"
    (tmp_path / "policy.yaml").write_text('"database:instance:reset_password": "role:admin"\n')
    monkeypatch.setenv("CLOUDX_POLICY_FILE", str(tmp_path / "policy.yaml"))
    assert db.post(f"{url}/reset-password", json={}).status_code == 403 and db.get(url).status_code == 200


def test_events_of_a_life(db):  # noqa: F811
    r, _ = vm_ready(db, BLOCK)
    iid = r.json()["id"]
    url = f"/instances/{iid}"
    db.post(f"{url}/users", json={"name": "ana", "databases": []})
    db.post(f"{url}/restart")
    b = db.post(f"{url}/backups", json={}).json()["id"]
    db.delete(f"/backups/{b}")
    db.post(f"{url}/stop")
    db.delete(url)
    assert [(t, p.get("change")) for t, p in db.events] == [
        ("database.create", None), ("database.update", "active"), ("database.update", "create_user"), ("database.update", "restart"),
        ("database.backup.create", None), ("database.backup.delete", None), ("database.update", "stop"), ("database.delete", None)]
    assert all(p["database_id"] == iid and p["project_id"] == "p1" for _, p in db.events)
    assert db.events[2][1]["target"] == "ana" and db.events[4][1]["backup_id"] == b
    assert "password" not in str(db.events) and "SCRAM" not in str(db.events)


def test_events_of_what_fails(db):  # noqa: F811
    db.fake.fail_on = "POST /servers"
    db.post("/instances", json=VM)
    assert [(t, p.get("reason")) for t, p in db.events][1:] == [("database.error", "boom POST /servers")]


@pytest.mark.parametrize("state,events", [("ERROR", ["database.error"]), ("SHUTOFF", [])])
def test_a_server_that_is_lost(db, monkeypatch, state, events):  # noqa: F811
    r, _ = vm_ready(db, VM)
    iid = r.json()["id"]
    with db.m.SessionLocal() as s:
        srv = s.get(db.m.Instance, iid).server_id
    db.events.clear()
    monkeypatch.setattr(db.fake, "call", lambda *a, **k: {"servers": [{"id": srv, "status": state}]})
    db.m.watch()
    db.m.watch()
    assert [t for t, _ in db.events] == events


def test_after_a_start_the_agent_has_to_speak_first(db):  # noqa: F811
    r, _ = vm_ready(db, VM)
    url = f"/instances/{r.json()['id']}"
    assert db.get(url).json()["health"] == "up"
    db.post(f"{url}/stop")
    assert db.post(f"{url}/start").json()["health"] == "unknown"
    sync(db, r.json()["id"])
    assert db.get(url).json()["health"] == "up"


def test_samples_for_telemetry(db, monkeypatch):  # noqa: F811
    sent = []
    monkeypatch.setattr(db.m.samples, "add", lambda *a: sent.append(a))
    r, _ = vm_ready(db, VM)
    iid = r.json()["id"]
    assert sent == [("database", iid, "p1", {"db_up": 1, "db_disk_percent": 7.0, "db_connections": 1, "db_connections_percent": 1.0})]
    sync(db, iid)                 # ten seconds later: not yet, unless the half minute is over just now
    assert len(sent) <= 2
    with db.m.SessionLocal() as s:
        s.get(db.m.Instance, iid).agent_seen_at = db.m.datetime.utcnow() - db.m.timedelta(seconds=45)
        s.commit()
    sync(db, iid, seen=None, error="down")
    assert sent[-1][3] == {"db_up": 0, "db_disk_percent": 7.0}
