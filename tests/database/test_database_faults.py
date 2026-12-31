"""Slow servers, what others can read of the password, backups in use, servers that die, and names."""
import re
import time

import pytest
from sqlalchemy.exc import OperationalError

from shared.db_cloudinit import render, verifier
from tests.database.test_database_api import RESTORE, VM, active_block, db, vm_ready  # noqa: F401

CT = {"name": "c", "engine": "postgresql", "backend": "container", "network_id": "n1"}


def slowly(db, monkeypatch, part, before, after, seconds):  # noqa: F811
    """`part` (servers, volumes) answers `before` until so many seconds have gone."""
    real, end = db.fake.call, time.monotonic() + seconds

    def call(svc, method, path, body=None, ok=(200, 201, 202, 204)):
        d = real(svc, method, path, body, ok)
        if method == "GET" and path.startswith(f"/{part}/") and d and d.get("status") == after:
            time.sleep(0.01)
            return {**d, "status": after if time.monotonic() > end else before}
        return d
    monkeypatch.setattr(db.fake, "call", call)


def test_a_server_may_take_as_long_as_the_database(db, monkeypatch):  # noqa: F811
    db.m.provision.TIMEOUT.update(step=0.1, vm=5)
    slowly(db, monkeypatch, "servers", "BUILD", "ACTIVE", 0.5)
    r, _ = vm_ready(db, VM)
    i = db.get(f"/instances/{r.json()['id']}").json()
    assert (i["status"], i["error"]) == ("active", None)


def test_a_large_volume_may_take_as_long_as_its_backup(db, monkeypatch):  # noqa: F811
    bid = db.post(f"/instances/{active_block(db)}/backups", json={}).json()["id"]
    db.m.provision.TIMEOUT.update(step=0.1, vm=0.1, backup=5)
    slowly(db, monkeypatch, "volumes", "creating", "available", 0.5)
    iid = db.post(f"/backups/{bid}/restore", json=RESTORE).json()["id"]
    assert "volume" not in (db.get(f"/instances/{iid}").json()["error"] or "")
    assert any(c[2].endswith("/attach") for c in db.fake.calls[-20:])


@pytest.mark.parametrize("storage", ["new", "restored"])
def test_a_volume_that_failed_is_not_waited_for(db, monkeypatch, storage):  # noqa: F811
    bid = db.post(f"/instances/{active_block(db)}/backups", json={}).json()["id"]
    slowly(db, monkeypatch, "volumes", "error", "available", 60)
    db.m.provision.TIMEOUT.update(step=20, vm=20, backup=20)
    t = time.monotonic()
    r = db.post(f"/backups/{bid}/restore", json=RESTORE) if storage == "restored" else \
        db.post("/instances", json={**VM, "name": "n", "storage": "block", "size_gb": 1})
    i = db.get(f"/instances/{r.json()['id']}").json()
    assert i["status"] == "error" and "volume" in i["error"] and time.monotonic() - t < 5


def test_the_volume_is_there_before_it_is_attached(db, monkeypatch):  # noqa: F811
    slowly(db, monkeypatch, "volumes", "creating", "available", 0.2)
    vm_ready(db, {**VM, "storage": "block", "size_gb": 1})
    paths = [c[2] for c in db.fake.calls]
    assert "/volumes/vol2" in paths[:paths.index("/volumes/vol2/attach")]


# ── the password: whoever may read a server or a container of the project sees what is given to it ──

@pytest.mark.parametrize("body", [VM, {**VM, "engine": "mariadb"}, {**VM, "engine": "mariadb", "storage": "block", "size_gb": 1},
                                  CT, {**CT, "engine": "mariadb"}])
def test_nobody_else_is_given_the_password(db, body):  # noqa: F811
    r, _ = vm_ready(db, body)
    pw = r.json()["password"]
    sent = [c for c in db.fake.calls if c[1] == "POST" and c[2] in ("/servers", "/containers")]
    assert pw and sent and pw not in repr(sent)


def test_nor_after_a_restore(db):  # noqa: F811
    bid = db.post(f"/instances/{active_block(db)}/backups", json={}).json()["id"]
    pw = db.post(f"/backups/{bid}/restore", json=RESTORE).json()["password"]
    assert pw not in repr(db.fake.calls)


def test_what_the_engine_is_given():
    assert verifier("mariadb", "Abcdefghijk1_-x") == "*5ADCEEC53FC8679F784592F2532599269E779A32"   # as a MariaDB 11 took it
    pg = verifier("postgresql", "Abcdefghijk1_-x")
    assert re.fullmatch(r"SCRAM-SHA-256\$4096:[A-Za-z0-9+/]{22}==\$[A-Za-z0-9+/]{43}=:[A-Za-z0-9+/]{43}=", pg)
    assert pg != verifier("postgresql", "Abcdefghijk1_-x")   # another salt each time


def test_the_shell_leaves_the_dollars_of_the_hash_alone():
    ud = render("postgresql", "local", "Abcdefghijk1_-x", "http://1.2.3.4:8019/internal/db-agent/x", "t", cidr="10.0.0.0/24")
    line = next(ln for ln in ud.splitlines() if "ALTER USER postgres" in ln)
    assert line.count(r"\$") == line.count("$") == 2


# ── a backup that is being restored ──

def test_a_backup_stays_while_it_is_restored(db, monkeypatch):  # noqa: F811
    bid = db.post(f"/instances/{active_block(db)}/backups", json={}).json()["id"]
    jobs = []
    monkeypatch.setattr(db.m, "run_async", lambda fn, *a: jobs.append((fn, a)))
    db.post(f"/backups/{bid}/restore", json=RESTORE)
    assert db.delete(f"/backups/{bid}").status_code == 409      # before its thread began
    real, seen = db.fake.call, []

    def call(svc, method, path, *a, **k):
        if method == "POST" and path == "/servers":
            seen.append(db.delete(f"/backups/{bid}").status_code)      # nothing of it is in the memory of this process
        return real(svc, method, path, *a, **k)
    monkeypatch.setattr(db.fake, "call", call)
    fn, a = jobs.pop()
    fn(*a)
    assert seen == [409]
    assert db.delete(f"/backups/{bid}").status_code == 202


def test_a_restore_that_was_lost_does_not_keep_the_backup(db, monkeypatch):  # noqa: F811
    from datetime import datetime, timedelta
    bid = db.post(f"/instances/{active_block(db)}/backups", json={}).json()["id"]
    monkeypatch.setattr(db.m, "run_async", lambda *a: None)
    iid = db.post(f"/backups/{bid}/restore", json=RESTORE).json()["id"]
    with db.m.SessionLocal() as s:
        s.get(db.m.Instance, iid).beat_at = datetime.utcnow() - timedelta(minutes=5)
        s.commit()
    assert db.delete(f"/backups/{bid}").status_code == 202


# ── what became of the server ──

def seen(db, monkeypatch, servers=None, containers=None):  # noqa: F811
    def call(svc, method, path, *a, **k):
        d = {"compute": servers, "container": containers}[svc]
        if d is None:
            raise db.m.provision.Failure("no answer")
        return {{"compute": "servers", "container": "items"}[svc]: [{"id": i, "status": s} for i, s in d.items()]}
    monkeypatch.setattr(db.fake, "call", call)
    db.m.watch()


def state(db, r):  # noqa: F811
    i = db.get(f"/instances/{r.json()['id']}").json()
    return i["status"], i["error"]


def test_the_state_of_the_server_is_followed(db, monkeypatch):  # noqa: F811
    r, _ = vm_ready(db, VM)
    with db.m.SessionLocal() as s:
        srv = s.get(db.m.Instance, r.json()["id"]).server_id
    for status, want in (("SHUTOFF", ("stopped", None)), ("STARTING", ("stopped", None)), ("ACTIVE", ("active", None)),
                         ("REBOOT", ("active", None)), ("ERROR", ("error", "its server is in ERROR")), ("ACTIVE", ("active", None))):
        seen(db, monkeypatch, {srv: status})
        assert state(db, r) == want, status
    seen(db, monkeypatch, None)
    assert state(db, r) == ("active", None)      # compute does not answer: nobody knows
    seen(db, monkeypatch, {"another": "ACTIVE"})
    assert state(db, r) == ("error", "its server was deleted")
    assert db.get("/internal/stale-errors?hours=0", headers={"X-Internal-Token": "x"}).json()["items"] == []   # never swept away


def test_the_state_of_the_container_is_followed(db, monkeypatch):  # noqa: F811
    r = db.post("/instances", json=CT)
    with db.m.SessionLocal() as s:
        ct = s.get(db.m.Instance, r.json()["id"]).container_id
    for status, want in (("stopped", ("stopped", None)), ("creating", ("stopped", None)), ("running", ("active", None)),
                         ("error", ("error", "its container is in error"))):
        seen(db, monkeypatch, None, {ct: status})
        assert state(db, r) == want, status


def test_other_errors_and_work_are_left_alone(db, monkeypatch):  # noqa: F811
    r, _ = vm_ready(db, VM)
    for status, error in (("error", "DELETE compute/servers/x -> 500"), ("deleting", None), ("building", None)):
        with db.m.SessionLocal() as s:
            i = s.get(db.m.Instance, r.json()["id"])
            i.status, i.error, srv = status, error, i.server_id
            s.commit()
        seen(db, monkeypatch, {srv: "ACTIVE"})
        assert state(db, r) == (status, error)


# ── names ──

@pytest.mark.parametrize("name", ["", " ", " a", "a ", "a\nb", "a\x1bb", "x" * 129])
def test_a_name_can_be_read(db, name):  # noqa: F811
    bid = db.post(f"/instances/{active_block(db)}/backups", json={}).json()["id"]
    assert db.post("/instances", json={**VM, "name": name}).status_code == 422
    assert db.post(f"/backups/{bid}/restore", json={**RESTORE, "name": name}).status_code == 422
    if name:
        assert db.post(f"/instances/{active_block(db, name='other')}/backups", json={"name": name}).status_code == 422


@pytest.mark.parametrize("name", ["a", "Data toko (2026)", "pelanggan-é", "x" * 128])
def test_names_that_are_fine(db, name):  # noqa: F811
    assert db.post("/instances", json={**VM, "name": name}).status_code == 201


@pytest.mark.parametrize("restore", [False, True])
def test_mariadb_does_not_look_up_the_names_of_its_clients(restore):
    """A private address has no name: without an answer from the DNS the first login of every client waited 10 seconds."""
    ud = render("mariadb", "block", "Abcdefghijk1_-x", "http://1.2.3.4:8019/internal/db-agent/x", "t", cidr="10.0.0.0/24", restore=restore)
    conf = ud[ud.index("99-cloudx.cnf"):ud.index("\n      CNF")]
    assert "[mysqld]" in conf and "skip-name-resolve" in conf


def away_for(db, monkeypatch, error, times):  # noqa: F811
    """What a build asks while it waits for its server fails so many times."""
    real, left = db.fake.call, [times]

    def call(svc, method, path, body=None, ok=(200, 201, 202, 204)):
        if method == "GET" and path.startswith("/servers/") and left[0]:
            left[0] -= 1
            raise error(db.m.provision)
        return real(svc, method, path, body, ok)
    monkeypatch.setattr(db.fake, "call", call)
    return left


AWAY = {"service": lambda p: p.Away("GET compute/servers/s1 -> 503"),
        "database": lambda p: OperationalError("select 1", {}, Exception("the database system is shutting down"))}


@pytest.mark.parametrize("error", AWAY)
def test_a_build_outlives_a_failover_of_the_controller(db, monkeypatch, error):  # noqa: F811
    left = away_for(db, monkeypatch, AWAY[error], 5)
    r, _ = vm_ready(db, VM)
    i = db.get(f"/instances/{r.json()['id']}").json()
    assert (i["status"], i["error"], left) == ("active", None, [0])


def test_a_build_does_not_wait_for_ever_for_a_service(db, monkeypatch):  # noqa: F811
    monkeypatch.setattr(db.m.provision, "AWAY", 0.05)
    away_for(db, monkeypatch, AWAY["service"], 10 ** 6)
    i = db.get(f"/instances/{db.post('/instances', json=VM).json()['id']}").json()
    assert i["status"] == "error" and "503" in i["error"]


@pytest.mark.parametrize("status,kind", [(502, "Away"), (500, "Away"), (404, "Failure"), (409, "Failure")])
def test_which_answers_mean_that_a_service_is_away(db, monkeypatch, status, kind):  # noqa: F811
    p = db.m.provision
    monkeypatch.setattr(p.catalog, "url", lambda name: "http://x")
    monkeypatch.setattr(p.requests, "request", lambda *a, **k: type("R", (), {"status_code": status, "text": "t", "content": b""})())
    with pytest.raises(p.Failure) as e:
        p.Api({}).call("compute", "GET", "/servers/x")
    assert type(e.value).__name__ == kind
