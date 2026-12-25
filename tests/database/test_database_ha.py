"""Several database-api: one that restarts leaves the work of the others alone, and a delete while a build runs leaves nothing."""
import threading
import time
from datetime import datetime, timedelta

import pytest

from tests.database.test_database_api import VM, db, vm_ready  # noqa: F401


def silent(c, model, **ago):
    """Whoever worked on the rows has not been heard for that long."""
    with c.m.SessionLocal() as s:
        for row in s.query(model):
            row.beat_at = datetime.utcnow() - timedelta(**ago) if ago else None
        s.commit()


def status(c, path):
    r = c.get(path)
    return r.json()["status"] if r.status_code == 200 else r.status_code


@pytest.fixture
def threads(db, monkeypatch):  # noqa: F811
    """The work runs beside the requests, as it really does."""
    live = []

    def run(fn, *a):
        live.append(threading.Thread(target=fn, args=a, daemon=True))
        live[-1].start()
    monkeypatch.setattr(db.m, "run_async", run)
    db.m.provision.POLL = 0.01
    db.m.provision.TIMEOUT = {"vm": 5, "container": 5, "step": 5, "backup": 5}
    db.join = lambda: [t.join(10) for t in live]
    return db


def until(fn, secs=5):
    end = time.monotonic() + secs
    while not fn():
        assert time.monotonic() < end, "it did not happen"
        time.sleep(0.01)


def test_a_restart_leaves_the_builds_of_the_others_alone(db, monkeypatch):  # noqa: F811
    monkeypatch.setattr(db.m, "run_async", lambda *a: None)
    iid = db.post("/instances", json=VM).json()["id"]
    db.m.sweep()
    assert status(db, f"/instances/{iid}") == "building"
    silent(db, db.m.Instance, minutes=5)
    db.m.sweep()
    assert status(db, f"/instances/{iid}") == "error" and "interrupted" in db.get(f"/instances/{iid}").json()["error"]


@pytest.mark.parametrize("ago", [{}, {"minutes": 5}])
def test_a_delete_that_nobody_finishes_can_be_asked_again(db, monkeypatch, ago):  # noqa: F811
    r, _ = vm_ready(db, {**VM, "storage": "block", "size_gb": 1})
    url = f"/instances/{r.json()['id']}"
    run = db.m.run_async
    monkeypatch.setattr(db.m, "run_async", lambda *a: None)
    assert db.delete(url).status_code == 202 and db.delete(url).status_code == 409
    silent(db, db.m.Instance, **ago)
    db.m.sweep()
    assert status(db, url) == "error"
    monkeypatch.setattr(db.m, "run_async", run)
    db.delete(url)
    assert status(db, url) == 404 and db.fake.alive == set()


@pytest.mark.parametrize("step", ["/volumes", "/servers"])
def test_a_delete_while_it_is_being_built_leaves_nothing(threads, monkeypatch, step):
    gate, there, call = threading.Event(), threading.Event(), threads.fake.call

    def slow(svc, method, path, body=None, ok=(200, 201, 202, 204)):
        if (method, path) == ("POST", step):
            there.set()
            assert gate.wait(5)
        return call(svc, method, path, body, ok)
    monkeypatch.setattr(threads.fake, "call", slow)
    url = f"/instances/{threads.post('/instances', json={**VM, 'storage': 'block', 'size_gb': 1}).json()['id']}"
    assert there.wait(5)
    assert threads.delete(url).status_code == 202
    time.sleep(0.1)
    assert status(threads, url) == "deleting"
    gate.set()
    threads.join()
    assert status(threads, url) == 404 and threads.fake.alive == set()
    if step == "/volumes":
        assert not [c for c in threads.fake.calls if c[2] == "/servers"]     # it stopped at once


def test_a_delete_while_it_waits_for_the_database(threads):
    url = f"/instances/{threads.post('/instances', json=VM).json()['id']}"
    until(lambda: threads.get(url).json()["host"])
    threads.delete(url)
    threads.join()
    assert status(threads, url) == 404 and threads.fake.alive == set()


def test_a_container_that_is_ready_does_not_come_back_from_a_delete(threads, monkeypatch):
    call, url = threads.fake.call, []

    def late(svc, method, path, body=None, ok=(200, 201, 202, 204)):
        if path.endswith("/logs") and url:
            threads.delete(url[0])
        return call(svc, method, path, body, ok) if url or not path.endswith("/logs") else {"logs": ""}
    monkeypatch.setattr(threads.fake, "call", late)
    r = threads.post("/instances", json={"name": "c", "engine": "postgresql", "backend": "container", "network_id": "n1"})
    url.append(f"/instances/{r.json()['id']}")
    threads.join()
    until(lambda: status(threads, url[0]) == 404)
    assert threads.fake.alive == set()


def test_the_work_is_heard_while_it_runs(threads, monkeypatch):
    monkeypatch.setattr(threads.m.provision, "BEAT", 0.01)
    url = f"/instances/{threads.post('/instances', json=VM).json()['id']}"
    until(lambda: threads.get(url).json()["host"])
    silent(threads, threads.m.Instance, minutes=5)
    time.sleep(0.2)
    threads.m.sweep()
    assert status(threads, url) == "building"
    threads.delete(url)
    threads.join()


def test_another_goes_on_with_a_backup(db, monkeypatch):  # noqa: F811
    r, _ = vm_ready(db, {**VM, "storage": "block", "size_gb": 1})
    run, headers = db.m.run_async, []
    monkeypatch.setattr(db.m, "run_async", lambda *a: None)
    url = f"/backups/{db.post(f'/instances/{r.json()['id']}/backups', json={}).json()['id']}"
    monkeypatch.setattr(db.m, "run_async", run)
    make = db.m.make_api
    monkeypatch.setattr(db.m, "make_api", lambda h: headers.append(h) or make(h))
    db.m.sweep()
    assert status(db, url) == "creating" and headers == []
    silent(db, db.m.Backup, minutes=5)
    db.m.sweep()
    assert status(db, url) == "available" and headers == [db.m.internal_headers()]


def test_a_backup_that_never_began_is_an_error(db):  # noqa: F811
    with db.m.SessionLocal() as s:
        s.add(db.m.Backup(id="b", project_id="p1", name="b", engine="mariadb", size_gb=1))
        s.commit()
    db.m.sweep()
    assert status(db, "/backups/b") == "creating"      # its request may still be on the way
    silent(db, db.m.Backup, minutes=5)
    db.m.sweep()
    assert status(db, "/backups/b") == "error"


def test_a_service_that_is_away(db, monkeypatch):  # noqa: F811
    r, _ = vm_ready(db, {**VM, "storage": "block", "size_gb": 1})
    p = db.m.provision

    def away(*a, **k):
        raise p.requests.ConnectionError("away")
    monkeypatch.setattr(p.requests, "request", away)
    monkeypatch.setattr(p.catalog, "url", lambda *a, **k: "http://x")
    monkeypatch.setattr(db.m, "make_api", p.Api)
    url = f"/instances/{r.json()['id']}"
    assert db.post(f"{url}/backups", json={}).status_code == 502 and db.get("/backups").json()["items"] == []
    assert db.post(f"{url}/stop").status_code == 502 and status(db, url) == "active"
