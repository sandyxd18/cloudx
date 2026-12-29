"""Back to a point in time, through the API: the real agent program and the real API, with an engine and an object store that are made up."""
import io
import json
import urllib.error
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from tests.database.test_database_api import AGENT, VM, db, sync, vm_ready  # noqa: F401
from tests.database.test_guest import OTHER, Engine, program

BLOCK = {**VM, "storage": "block", "size_gb": 5}
NEW = {"name": "d2", "network_id": "n1", "image": "ubuntu", "flavor": "small"}


def stamp(t):
    return t.strftime("%Y-%m-%d %H:%M:%S")


class Logs(Engine):
    """An engine that closes one log in every round in which something was written."""

    def __init__(self):
        super().__init__()
        self.log = lambda name: name
        self.on, self.n, self.there, self.written, self.now = False, 0, [], True, datetime.utcnow()

    def logs_are_on(self):
        return self.on

    def logs_on(self):
        if self.fail:
            raise RuntimeError(self.fail)
        self.on = True

    def logs_off(self):
        self.on = False

    def cut(self):
        if self.written:
            self.n += 1
            self.there.append(f"0000000100000000{self.n:08X}")
        return stamp(self.now), list(self.there)

    def closed(self):
        return list(self.there)

    def mark(self, name):
        return "m" + name

    def drop(self, names):
        self.there = [n for n in self.there if n not in names]


@pytest.fixture
def g(db, monkeypatch, tmp_path):  # noqa: F811
    real, db.objects, db.bucket, db.store_down = db.fake.call, {}, {}, None

    def call(svc, method, path, body=None, ok=(200, 201, 202, 204)):
        if svc != "object":
            return real(svc, method, path, body, ok)
        db.fake.calls.append((svc, method, path, body))
        if db.store_down:
            raise db.m.provision.Failure(db.store_down)
        parts = path.strip("/").split("/")
        if (method, path) == ("POST", "/buckets"):
            if body["name"] in db.bucket and 409 in ok:
                return None
            db.bucket[body["name"]] = f"b-{body['name']}"
        if parts[0] == "buckets":
            return {"id": db.bucket[parts[1] if len(parts) > 1 else body["name"]]}
        if parts[-1] == "signed-urls":
            if parts[2] not in db.bucket.values():
                assert 404 in ok
                return None
            return {"urls": {k: f"{body['method']} {k}" for k in body["keys"]}}
        if parts[-1] == "delete-objects":
            for k in body["keys"]:
                db.objects.pop(k, None)
        if method == "DELETE":
            db.bucket = {k: v for k, v in db.bucket.items() if v != parts[2]}
        return {}
    monkeypatch.setattr(db.fake, "call", call)
    r, _ = vm_ready(db, BLOCK)
    db.iid, db.url = r.json()["id"], f"/instances/{r.json()['id']}"
    a = db.agent = program.Agent({"engine": "postgresql", "url": "", "token": AGENT, "data": str(tmp_path)}, db.m.AGENT_VERSION)
    a.db = db.engine = Logs()

    def ask(body, path="/sync"):
        r = db.request("GET" if body is None else "POST", f"/internal/db-agent/{db.iid}{path}", headers={"X-Database-Agent": AGENT}, json=body)
        if r.status_code != 200:
            raise RuntimeError(f"{r.status_code} {r.text}")
        return r.json()
    monkeypatch.setattr(a, "ask", ask)

    def upload(path, url):
        if db.store_down:
            raise RuntimeError(db.store_down)
        db.objects[url.removeprefix("PUT ")] = path
    monkeypatch.setattr(program, "upload", upload)
    a.step()
    return db


def enable(g, days=7):
    r = g.put(f"{g.url}/pitr", json={"keep_days": days})
    assert r.status_code == 200, r.text
    g.agent.step()
    return r.json()


def backup(g, at=None, **values):
    """One that is finished, and was so at `at`."""
    bid = g.post(f"{g.url}/backups", json={}).json()["id"]
    if at or values:
        with g.m.SessionLocal() as s:
            b = s.get(g.m.Backup, bid)
            b.from_at = at or b.from_at
            for k, v in values.items():
                setattr(b, k, v)
            s.commit()
    return bid


def rounds(g, *times):
    for t in times:
        g.engine.now = t
        g.agent.ship()


def pitr(g):
    return g.get(g.url).json()["pitr"]


def restore(g, t, **more):
    return g.post(f"{g.url}/restore-to-time", json={**NEW, "time": t if isinstance(t, str) else stamp(t), **more})


def plan(g, iid):
    with g.m.SessionLocal() as s:
        i = s.get(g.m.Instance, iid)
        i.agent_hash, i.status = g.m.provision.token_hash("c" * 64), "building"
        s.commit()
    return g.get(f"/internal/db-agent/{iid}/recover", headers={"X-Database-Agent": "c" * 64})


NOW = datetime.utcnow().replace(microsecond=0)
AGO = lambda **k: NOW - timedelta(**k)   # noqa: E731


def test_it_is_off_until_it_is_asked_for(g):
    assert pitr(g) is None and not g.engine.on
    out = enable(g)
    assert g.engine.on and out["pitr"]["keep_days"] == 7 and out["pitr"]["from"] is None
    assert (out["backup_every_hours"], out["backup_keep"]) == (24, 7) and list(g.bucket) == [f"cloudx-db-{g.iid}"]
    assert ("database.update", "pitr") in [(t, p.get("change")) for t, p in g.events]
    assert g.put(f"{g.url}/backup-schedule", json={"every_hours": None, "keep": None}).status_code == 409   # there would be no backup to begin from
    assert g.put(f"{g.url}/backup-schedule", json={"every_hours": 12, "keep": 3}).status_code == 200


def test_a_schedule_that_is_there_is_kept(g):
    g.put(f"{g.url}/backup-schedule", json={"every_hours": 6, "keep": 4})
    assert enable(g)["backup_every_hours"] == 6


def test_what_cannot_have_it(g, db):  # noqa: F811
    r, _ = vm_ready(db, {**VM, "name": "local"})
    assert db.put(f"/instances/{r.json()['id']}/pitr", json={"keep_days": 7}).status_code in (409, 422)
    for days in (0, 36, None):
        assert g.put(f"{g.url}/pitr", json={"keep_days": days}).status_code == 422
    g.store_down = "boom"
    assert g.put(f"{g.url}/pitr", json={"keep_days": 7}).status_code == 502 and pitr(g) is None


def test_the_range(g):
    enable(g)
    rounds(g, AGO(hours=5))
    assert g.get("/internal/backup-due").json()["items"] == [{"id": g.iid, "kind": "database"}]
    backup(g, AGO(hours=4))
    assert pitr(g)["from"] is None                       # nothing came after it yet
    rounds(g, AGO(hours=3), AGO(hours=2))
    p = pitr(g)
    assert (p["from"], p["until"]) == (AGO(hours=4).isoformat() + "Z", AGO(hours=2).isoformat() + "Z") and p["error"] is None
    assert g.get(f"{g.url}/restorable").json()["ranges"] == [{"from": p["from"], "until": p["until"]}]
    g.engine.written = False
    rounds(g, AGO(hours=1))
    assert pitr(g)["until"] == AGO(hours=1).isoformat() + "Z" and len(g.objects) == 3


def test_the_clock_of_the_server_counts(g, monkeypatch):
    enable(g)
    ask = g.agent.ask
    monkeypatch.setattr(g.agent, "ask", lambda body, *path: ask({**body, "now": body["now"] + 3600}, *path))
    g.agent.step()
    bid = backup(g)
    with g.m.SessionLocal() as s:
        at = s.get(g.m.Backup, bid).from_at
    assert timedelta(minutes=59) < at - datetime.utcnow() < timedelta(minutes=61) and at.microsecond == 0   # what is shown can be asked for


def test_restore(g):
    enable(g)
    rounds(g, AGO(hours=9))
    backup(g, AGO(hours=8))
    rounds(g, AGO(hours=7), AGO(hours=6))
    second = backup(g, AGO(hours=5))
    rounds(g, AGO(hours=4), AGO(hours=3), AGO(hours=2))
    for t in (AGO(hours=8, seconds=1), AGO(hours=1), "2020-01-01"):
        r = restore(g, t)
        assert r.status_code == 409 and "can be restored" in r.json()["detail"], t
    assert restore(g, "yesterday").status_code == 422

    r = restore(g, AGO(hours=3, minutes=30))
    assert r.status_code == 201 and r.json()["password"]
    asked = next(b for s, m, p, b in g.fake.calls if p.endswith("/restore"))
    with g.m.SessionLocal() as s:
        vb = s.get(g.m.Backup, second).volume_backup_id
    assert asked and [p for _, _, p, _ in g.fake.calls if p.endswith("/restore")] == [f"/backups/{vb}/restore"]
    p = plan(g, r.json()["id"]).json()
    assert p["time"] == stamp(AGO(hours=3, minutes=30)) and [n[-1] for n in p["logs"]] == ["4", "5"]   # up to the first log that ends after it
    assert all(u.startswith("GET ") for u in p["logs"].values())
    data = [b["user_data"] for _, _, p, b in g.fake.calls if p == "/servers"]
    assert "cloudx-db-agent.py recover" in data[-1] and "cloudx-db-agent.py recover" not in data[0]


def test_a_busy_database_closes_many_logs_in_one_round(g, monkeypatch):
    """They all have the time of the round: only the last of them says that every change before it is there."""
    monkeypatch.setattr(program, "BATCH", 2)
    enable(g)
    rounds(g, AGO(hours=9))
    backup(g, AGO(hours=8))
    cut = g.engine.cut
    g.engine.cut = lambda: [cut() for _ in range(5)][-1]
    rounds(g, AGO(hours=6), AGO(hours=5))
    r = restore(g, AGO(hours=7))
    assert [int(n[-1], 16) for n in plan(g, r.json()["id"]).json()["logs"]] == [2, 3, 4, 5, 6]


def test_a_time_with_its_zone(g):
    enable(g)
    rounds(g, AGO(hours=9))
    backup(g, AGO(hours=8))
    rounds(g, AGO(hours=2))
    r = restore(g, (AGO(hours=4) + timedelta(hours=7)).isoformat() + "+07:00")
    assert r.status_code == 201 and plan(g, r.json()["id"]).json()["time"] == stamp(AGO(hours=4))


def test_after_the_instance_is_gone(g):
    enable(g)
    rounds(g, AGO(hours=9))
    bid = backup(g, AGO(hours=8))
    rounds(g, AGO(hours=7))
    g.delete(g.url)
    assert g.get(g.url).status_code == 404
    g.m.clean_logs()
    assert len(g.get(f"{g.url}/restorable").json()["ranges"]) == 1
    g.who.update(OTHER)
    assert g.get(f"{g.url}/restorable").status_code == 404 and restore(g, AGO(hours=7, minutes=30)).status_code == 404
    g.who.update(project_id="p1")
    assert restore(g, AGO(hours=7, minutes=30)).status_code == 201

    g.delete(f"/backups/{bid}")
    g.m.clean_logs()
    assert g.objects == {} and g.bucket == {} and g.get(f"{g.url}/restorable").status_code == 404


def test_logs_that_do_not_follow_begin_a_new_range(g):
    enable(g)
    rounds(g, AGO(hours=9))
    backup(g, AGO(hours=8))
    rounds(g, AGO(hours=7))
    g.engine.n += 1                                       # one is lost
    rounds(g, AGO(hours=6), AGO(hours=5))
    assert g.get("/internal/backup-due").json()["items"], "the new range has no backup"
    assert pitr(g)["from"] is None
    assert [r["until"] for r in g.get(f"{g.url}/restorable").json()["ranges"]] == [AGO(hours=7).isoformat() + "Z"]
    backup(g, AGO(hours=5))
    rounds(g, AGO(hours=4))
    assert len(g.get(f"{g.url}/restorable").json()["ranges"]) == 2
    assert restore(g, AGO(hours=6)).status_code == 409 and restore(g, AGO(hours=4, minutes=30)).status_code == 201


def test_a_log_that_is_sent_twice_is_one(g, monkeypatch):
    enable(g)
    drop = g.engine.drop
    monkeypatch.setattr(g.engine, "drop", lambda names: None)      # the server failed before it deleted them
    rounds(g, AGO(hours=9))
    monkeypatch.setattr(g.engine, "drop", drop)
    rounds(g, AGO(hours=8))
    with g.m.SessionLocal() as s:
        assert s.query(g.m.Log).count() == 2 and s.query(g.m.LogSeries).count() == 1
    monkeypatch.setattr(g.engine, "mark", lambda n: "another")      # RESET MASTER: another log of the same name
    g.engine.there, g.engine.written = ["000000010000000000000001"], False
    rounds(g, AGO(hours=7))
    with g.m.SessionLocal() as s:
        assert s.query(g.m.LogSeries).count() == 2
    assert len(g.objects) == 3


@pytest.mark.parametrize("where", ["at the signature", "at the upload"])
def test_an_object_store_that_is_away(g, monkeypatch, where):
    enable(g)
    rounds(g, AGO(hours=1))
    said = "does not answer"
    if where == "at the upload":
        said, sign = "could not be reached", g.m._sign
        monkeypatch.setattr(g.m, "_sign", lambda bucket, method, keys, seconds: {n: f"{method} {k}" for n, k in keys.items()} if g.store_down else sign(bucket, method, keys, seconds))
    g.store_down = "the object store could not be reached"
    rounds(g, AGO(minutes=30))
    assert said in pitr(g)["error"] and len(g.engine.there) == 1
    g.events.clear()
    g.m.late_logs()
    assert g.events == []                                 # it may be back in a moment
    with g.m.SessionLocal() as s:
        s.query(g.m.LogSeries).update({"late_at": datetime.utcnow() - timedelta(minutes=6)})
        s.commit()
    g.m.late_logs()
    g.m.late_logs()
    (kind, p), = g.events
    assert kind == "database.pitr.error" and said in p["reason"] and p["database_id"] == g.iid
    g.store_down = None
    rounds(g, datetime.utcnow())
    g.m.late_logs()
    assert pitr(g)["error"] is None and g.engine.there == [] and len(g.events) == 1


def test_the_owner_reads_what_is_wrong_and_not_how_cloudx_is_made(g, monkeypatch):
    """Through the real `ask`: the answer of the API, and not only its number."""
    enable(g)

    def urlopen(req, timeout):
        r = g.post(f"/internal/db-agent/{g.iid}{req.full_url}", headers={"X-Database-Agent": AGENT}, json=json.loads(req.data))
        if r.status_code != 200:
            raise urllib.error.HTTPError(req.full_url, r.status_code, "Bad Gateway", {}, io.BytesIO(r.content))
        return io.BytesIO(r.content)
    monkeypatch.setattr(g.agent, "ask", type(g.agent).ask.__get__(g.agent))
    monkeypatch.setattr(program.urllib.request, "Request", lambda url, data, headers: SimpleNamespace(full_url=url, data=data))
    monkeypatch.setattr(program.urllib.request, "urlopen", urlopen)
    g.store_down = "POST object/internal/buckets/b1/signed-urls -> 502 <html>"
    rounds(g, AGO(minutes=2))
    assert pitr(g)["error"] == "the object store does not answer: the logs wait on the server of the database"
    g.store_down, g.bucket = None, {}
    rounds(g, AGO(minutes=1))
    assert pitr(g)["error"] == "the bucket of the logs is gone"


def test_a_disk_that_is_full_loses_the_logs_and_not_the_database(g, monkeypatch):
    enable(g)
    rounds(g, AGO(hours=2))
    g.store_down = "no route"
    monkeypatch.setattr(g.agent, "disk", lambda: {"size": 100, "used": 91})
    rounds(g, AGO(hours=1))
    assert g.engine.there == [] and "deleted" in pitr(g)["error"]


def test_a_database_that_does_not_start_with_it(g):
    g.engine.fail = "it does not start"
    enable(g)
    tried = []
    g.engine.logs_on = lambda: tried.append(1)
    g.agent.step()                                        # not again and again: each time stops the database
    g.agent.ship()
    assert tried == [] and "does not start" in pitr(g)["error"]
    g.delete(f"{g.url}/pitr")
    g.agent.step()
    g.engine.fail = None
    enable(g)
    assert tried == [1]


def test_off_and_on_again(g):
    enable(g)
    rounds(g, AGO(hours=9))
    backup(g, AGO(hours=8))
    rounds(g, AGO(hours=7))
    r = g.delete(f"{g.url}/pitr")
    assert r.status_code == 200 and r.json()["pitr"] is None and r.json()["backup_every_hours"] == 24
    g.agent.step()
    assert not g.engine.on
    assert restore(g, AGO(hours=7, minutes=30)).status_code == 201   # what was kept is still good for it
    enable(g)
    rounds(g, AGO(hours=2))
    assert pitr(g)["from"] is None


def test_what_no_backup_needs_is_deleted(g):
    enable(g)
    rounds(g, AGO(hours=9), AGO(hours=8))
    g.m.clean_logs()
    assert g.objects == {}                                # there is no backup yet
    first = backup(g, AGO(hours=7))
    rounds(g, AGO(hours=6), AGO(hours=5))
    backup(g, AGO(hours=4))
    rounds(g, AGO(hours=3))
    g.m.clean_logs()
    assert len(g.objects) == 3
    g.delete(f"/backups/{first}")
    g.m.clean_logs()
    assert len(g.objects) == 1 and pitr(g)["from"] == AGO(hours=4).isoformat() + "Z"


def test_backups_stay_for_as_long_as_the_days_need_them(g):
    g.put(f"{g.url}/backup-schedule", json={"every_hours": 24, "keep": 1})
    enable(g, days=2)
    rounds(g, AGO(days=9))
    kept = {d: backup(g, AGO(days=d), scheduled=True, created_at=AGO(days=d)) for d in (5, 3, 1)}
    assert [x["id"] for x in g.get("/internal/backup-expired").json()["items"]] == [kept[5]]   # that of 3 days is where 2 days ago begins
    g.delete(f"{g.url}/pitr")
    assert {x["id"] for x in g.get("/internal/backup-expired").json()["items"]} == {kept[5], kept[3]}


def test_a_failed_first_backup_is_made_again_after_an_hour(g):
    enable(g)
    rounds(g, AGO(minutes=1))
    backup(g, status="error", scheduled=True)
    assert g.get("/internal/backup-due").json()["items"] == []
    with g.m.SessionLocal() as s:
        s.query(g.m.Backup).update({"created_at": datetime.utcnow() - timedelta(hours=2)})
        s.commit()
    assert g.get("/internal/backup-due").json()["items"]


def test_what_the_agent_may_say(g):
    enable(g)
    tell = lambda body, token=AGENT: g.post(f"/internal/db-agent/{g.iid}/logs", headers={"X-Database-Agent": token}, json=body).status_code   # noqa: E731
    assert tell({"offer": [["../../other", "m"]]}) == 422 and tell({"offer": [["0" * 24, "m"]] * 101}) == 422
    assert tell({"until": "2026-01-01 00:00:00"}, "b" * 64) == 401
    g.delete(f"{g.url}/pitr")
    assert tell({"until": "2026-01-01 00:00:00"}) == 409


def test_a_restore_that_fails_on_its_server_says_so(g):
    enable(g)
    rounds(g, AGO(hours=9))
    backup(g, AGO(hours=8))
    rounds(g, AGO(hours=7))
    iid = restore(g, AGO(hours=7, minutes=30)).json()["id"]
    plan(g, iid)
    r = g.post(f"/internal/db-agent/{iid}/failed", headers={"X-Database-Agent": "c" * 64}, json={"error": "a log is damaged"})
    out = g.get(f"/instances/{iid}").json()
    assert r.status_code == 200 and out["status"] == "error" and out["error"] == "a log is damaged"
    assert g.events[-1][0] == "database.error"
    assert g.post(f"/internal/db-agent/{g.iid}/failed", headers={"X-Database-Agent": AGENT}, json={"error": "x"}).status_code == 409
