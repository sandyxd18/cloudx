"""Users and databases through the API: the real agent program talks to the real API, only the engine is made up."""
import importlib.util
import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from tests.database.test_database_api import AGENT, VM, db, sync, vm_ready  # noqa: F401

spec = importlib.util.spec_from_file_location("db_agent_guest", Path(__file__).parents[2] / "services/database/app/agent.py")
program = importlib.util.module_from_spec(spec)
spec.loader.exec_module(program)
OTHER = {"project_id": "p2", "role": "member"}


class Engine:
    def __init__(self):
        self.bases, self.users, self.log, self.down, self.fail, self.saved = set(), {}, [], False, None, {}

    def look(self):
        if self.down:
            raise RuntimeError("connection refused")
        return {"version": "16.4", "connections": 3, "max_connections": 100, "settings": self.saved, "databases": sorted(self.bases),
                "users": [{"name": u, "databases": sorted(d)} for u, d in sorted(self.users.items())]}

    def logs_are_on(self):
        return False

    def role(self):
        return "primary"

    def serve(self, replicas, group):
        return {"ready": [r["name"] for r in replicas], "lost": []}

    def __getattr__(self, kind):
        def work(**args):
            self.log.append((kind, args))
            if self.fail:
                raise RuntimeError(self.fail)
            u, d = args.get("user"), args.get("database")
            {"create_database": lambda: self.bases.add(d), "delete_database": lambda: self.bases.discard(d),
             "create_user": lambda: self.users.update({u: set(args["databases"])}) if u else None, "delete_user": lambda: self.users.pop(u, None),
             "grant": lambda: self.users[u].add(d) if u else None, "revoke": lambda: self.users[u].discard(d) if u else None,
             "set_password": lambda: None, "configure": lambda: setattr(self, "saved", args["settings"]), "restart": lambda: None, "reset_admin": lambda: None}[kind]()
        return work


@pytest.fixture
def g(db, monkeypatch, tmp_path):  # noqa: F811
    r, _ = vm_ready(db, VM)
    db.iid, db.url = r.json()["id"], f"/instances/{r.json()['id']}"
    a = program.Agent({"engine": "postgresql", "url": "", "token": AGENT, "data": str(tmp_path)}, db.m.AGENT_VERSION)
    a.db = Engine()

    def ask(body):
        r = db.post(f"/internal/db-agent/{db.iid}/sync", headers={"X-Database-Agent": AGENT}, json=json.loads(json.dumps(body)))
        assert r.status_code == 200, r.text
        return r.json()
    monkeypatch.setattr(a, "ask", ask)
    db.agent, db.engine = a, a.db
    return db


def items(g, what):
    return {x["name"]: x for x in g.get(f"{g.url}/{what}").json()["items"]}


def run(g):
    while g.agent.step() == 0:
        pass


def test_a_user_and_its_database(g):
    assert g.post(f"{g.url}/databases", json={"name": "toko"}).json()["status"] == "creating"
    r = g.post(f"{g.url}/users", json={"name": "ana", "databases": ["toko"]})     # at once: the agent keeps the order
    assert r.status_code == 202 and len(r.json()["password"]) >= 12 and r.json()["status"] == "creating"
    run(g)
    assert [k for k, _ in g.engine.log] == ["create_database", "create_user"]
    ana = items(g, "users")["ana"]
    assert (ana["status"], ana["databases"]) == ("active", ["toko"]) and "password" not in ana and items(g, "databases")["toko"]["status"] == "active"
    assert g.delete(f"{g.url}/users/ana/databases/toko").json()["status"] == "updating"
    run(g)
    assert items(g, "users")["ana"]["databases"] == []
    g.put(f"{g.url}/users/ana/databases/toko")
    run(g)
    assert items(g, "users")["ana"]["databases"] == ["toko"]
    assert g.delete(f"{g.url}/users/ana").json()["status"] == "deleting" and g.delete(f"{g.url}/databases/toko").status_code == 202
    run(g)
    assert items(g, "users") == {} and items(g, "databases") == {}
    n = len(g.engine.log)
    run(g)
    assert len(g.engine.log) == n


def test_no_password_is_kept_or_sent(g):
    g.post(f"{g.url}/users", json={"name": "ana"})
    run(g)
    given = [g.post(f"{g.url}/users/ana/password", json={"password": "Chosenpass_-1"}).json()["password"], g.post(f"{g.url}/reset-password", json={}).json()["password"]]
    assert given[0] == "Chosenpass_-1" and given[1] != given[0]
    with g.m.SessionLocal() as s:
        kept = repr([t.args for t in s.query(g.m.Task)])
    run(g)
    assert "SCRAM-SHA-256" in kept and not any(p in kept + repr(g.engine.log) for p in given)
    assert [k for k, _ in g.engine.log][-2:] == ["set_password", "reset_admin"]


def test_what_went_wrong_is_shown_and_can_be_tried_again(g):
    g.engine.fail = "disk full"
    g.post(f"{g.url}/databases", json={"name": "toko"})
    run(g)
    assert (items(g, "databases")["toko"]["status"], items(g, "databases")["toko"]["error"]) == ("error", "disk full")
    n = len(g.engine.log)
    run(g)
    assert len(g.engine.log) == n      # not again by itself
    g.engine.fail = None
    assert g.post(f"{g.url}/databases", json={"name": "toko"}).status_code == 202
    run(g)
    assert items(g, "databases")["toko"]["status"] == "active"


def test_an_answer_that_was_lost(g, monkeypatch):
    g.post(f"{g.url}/databases", json={"name": "toko"})
    assert g.agent.step() == 0
    real = g.agent.ask
    monkeypatch.setattr(g.agent, "ask", lambda body: (_ for _ in ()).throw(OSError("away")))
    with pytest.raises(OSError):
        g.agent.step()
    assert items(g, "databases")["toko"]["status"] == "creating"
    monkeypatch.setattr(g.agent, "ask", real)
    run(g)
    assert items(g, "databases")["toko"]["status"] == "active" and len(g.engine.log) == 1


def test_how_the_database_is(g):
    run(g)
    i = g.get(g.url).json()
    assert (i["health"], i["version"], i["connections"], i["agent"]) == ("up", "16.4", 3, True) and i["disk"]["size"] > 0
    g.engine.down = True
    g.agent.step()
    i = g.get(g.url).json()
    assert (i["status"], i["health"], i["health_error"]) == ("active", "down", "connection refused") and i["version"] == "16.4"
    assert g.post(f"{g.url}/databases", json={"name": "x"}).status_code == 409
    g.engine.down = False
    run(g)
    with g.m.SessionLocal() as s:
        s.get(g.m.Instance, g.iid).agent_seen_at = datetime.utcnow() - timedelta(minutes=2)
        s.commit()
    assert g.get(g.url).json()["health"] == "unknown" and g.post(f"{g.url}/users", json={"name": "x"}).status_code == 409
    assert g.get(f"{g.url}/users").status_code == 200


def test_the_agent_takes_a_new_version(g):
    assert g.agent.step() == program.EVERY
    g.agent.version = "old"
    assert g.agent.step() is False
    p = g.get(f"/internal/db-agent/{g.iid}/agent", headers={"X-Database-Agent": AGENT})
    assert p.content == Path(program.__file__).read_bytes()


def test_only_the_agent_of_the_instance(g):
    other = vm_ready(g, {**VM, "name": "d2"})[0].json()["id"]
    g.post(f"{g.url}/databases", json={"name": "toko"})
    with g.m.SessionLocal() as s:
        s.get(g.m.Instance, other).agent_hash = g.m.provision.token_hash("b" * 64)
        s.commit()
        tid = s.query(g.m.Task).one().id
    for token in ("", "wrong", "b" * 64, "é"):
        h = {"X-Database-Agent": token.encode()}
        assert g.get(f"/internal/db-agent/{g.iid}/agent", headers=h).status_code == 401
        assert g.post(f"/internal/db-agent/{g.iid}/sync", headers=h, json={}).status_code == 401
    assert sync(g, other, "b" * 64, done={str(tid): None}).json()["tasks"] == []
    assert items(g, "databases")["toko"]["status"] == "creating"       # not taken as done
    ct = g.post("/instances", json={"name": "c", "engine": "postgresql", "backend": "container", "network_id": "n1"}).json()["id"]
    assert sync(g, ct, "").status_code == 401 and g.get(f"/instances/{ct}/users").status_code == 409


def test_other_projects(g):
    g.post(f"{g.url}/databases", json={"name": "toko"})
    g.who.update(OTHER)
    for m, path in (("get", "/users"), ("get", "/databases"), ("delete", "/databases/toko")):
        assert getattr(g, m)(g.url + path).status_code == 404
    for path, body in (("/users", {"name": "x"}), ("/databases", {"name": "x"}), ("/reset-password", {})):
        assert g.post(g.url + path, json=body).status_code == 404


@pytest.mark.parametrize("name", ["", "A", "a b", "a'", "postgres", "root", "pg_x", "cloudx_db_a", "a" * 33, "mysql", "a\n"])
def test_names_that_are_refused(g, name):
    assert g.post(f"{g.url}/users", json={"name": name}).status_code == 422
    assert g.post(f"{g.url}/databases", json={"name": name}).status_code == 422


def test_what_is_there_already_or_not_at_all(g):
    g.post(f"{g.url}/databases", json={"name": "toko"})
    g.post(f"{g.url}/users", json={"name": "ana"})
    assert g.post(f"{g.url}/databases", json={"name": "toko"}).status_code == 409 and g.post(f"{g.url}/users", json={"name": "ana"}).status_code == 409
    assert g.post(f"{g.url}/users", json={"name": "budi", "databases": ["nope"]}).status_code == 404
    assert g.put(f"{g.url}/users/ana/databases/nope").status_code == 404 and g.delete(f"{g.url}/users/nope").status_code == 404
    g.engine.bases.add("Dari SQL")     # made by the admin in the database itself
    run(g)
    assert "Dari SQL" in items(g, "databases") and g.delete(f"{g.url}/databases/Dari SQL").status_code == 422


def test_the_tasks_go_with_the_instance(g):
    g.post(f"{g.url}/databases", json={"name": "toko"})
    g.delete(g.url)
    with g.m.SessionLocal() as s:
        assert s.query(g.m.Task).count() == 0


def test_a_disk_that_came_after_the_boot(tmp_path, monkeypatch):
    ran, there = [], []
    a = program.Agent({"engine": "postgresql", "url": "", "token": "", "data": str(tmp_path)}, "v")
    a.db = Engine()
    monkeypatch.setattr(a, "ask", lambda body: {"version": "v", "tasks": []})
    monkeypatch.setattr(program.os.path, "ismount", lambda p: bool(there))
    grown = []
    monkeypatch.setattr(a, "grow", lambda: grown.append(bool(there)))
    monkeypatch.setattr(program.subprocess, "run", lambda cmd, **k: ran.append(cmd[0]) or there.append(cmd[0] == "mount") or program.subprocess.CompletedProcess(cmd, 0, "/dev/vdb", ""))
    a.step()
    assert ran == []          # it works: nothing is touched
    a.db.down = True
    a.db.restart, a.db.failed = lambda: ran.append("restart"), lambda: False
    a.step()
    assert ran == ["mount", "restart"] and grown == [False, True]
    a.step()
    assert len(ran) == 2      # mounted: a database that is down for another reason is not restarted


def test_the_file_system_follows_the_disk_once_for_every_size(tmp_path, monkeypatch):
    ran, size = [], {"now": "100"}
    a = program.Agent({"engine": "postgresql", "url": "", "token": "", "data": str(tmp_path)}, "v")
    real = open
    monkeypatch.setattr(program, "open", lambda p, *k: real(p, *k) if not str(p).startswith("/sys") else __import__("io").StringIO(size["now"] + "\n"), raising=False)
    monkeypatch.setattr(program.subprocess, "run", lambda cmd, **k: ran.append(cmd) or program.subprocess.CompletedProcess(cmd, 0, "ok", ""))
    a.grow()
    assert ran == []              # not mounted: this would be the disk of the system
    monkeypatch.setattr(program.os.path, "ismount", lambda p: True)
    a.grow()
    a.grow()
    assert len(ran) == 1 and ran[0][0] == "resize2fs" and ran[0][1].startswith("/dev/")
    size["now"] = "200"
    a.grow()
    assert len(ran) == 2


def test_settings(g):
    s = g.get(f"{g.url}/settings").json()
    assert s["settings"] == {} and {"max_connections", "shared_buffers"} <= {a["name"] for a in s["available"]}
    assert g.patch(f"{g.url}/settings", json={"settings": {"shared_buffers": 256, "statement_timeout": 5000}}).json()["status"] == "updating"
    g.patch(f"{g.url}/settings", json={"settings": {"statement_timeout": None, "work_mem": 8}})
    run(g)
    assert g.engine.log[-1] == ("configure", {"settings": {"shared_buffers": "256MB", "work_mem": "8MB"}})
    s = g.get(f"{g.url}/settings").json()
    assert (s["status"], s["settings"]) == ("active", {"shared_buffers": 256, "work_mem": 8})


@pytest.mark.parametrize("bad", [{"fsync": 0}, {"fsync": None}, {"max_connections": 1}, {"work_mem": "8MB'"}, {"max_connections": 99999}, {"innodb_buffer_pool_size": 64}])
def test_settings_that_are_refused(g, bad):
    assert g.patch(f"{g.url}/settings", json={"settings": bad}).status_code == 422 and g.get(f"{g.url}/settings").json()["settings"] == {}


def test_a_restart(g):
    assert g.post(f"{g.url}/restart").status_code == 202
    g.engine.fail = "it does not start with the new settings, so those of before are back"
    run(g)
    assert g.engine.log[-1] == ("restart", {})


def test_the_settings_shown_are_those_of_the_engine(g):
    g.patch(f"{g.url}/settings", json={"settings": {"shared_buffers": 1048576}})
    g.engine.saved = {"work_mem": "4MB"}
    assert g.get(f"{g.url}/settings").json()["settings"] == {"shared_buffers": 1048576}     # asked for, not done yet
    g.engine.fail = "it does not start with the new settings, so those of before are back"
    run(g)
    s = g.get(f"{g.url}/settings").json()
    assert s["settings"] == {"work_mem": 4} and s["status"] == "error" and "are back" in s["error"]


def test_other_settings_end_the_message_of_a_failed_restart(g):
    g.post(f"{g.url}/restart")
    g.engine.fail = "it does not start: see its log"
    run(g)
    assert g.get(g.url).json()["restart_error"]
    g.patch(f"{g.url}/settings", json={"settings": {"work_mem": 8}})
    assert g.get(g.url).json()["restart_error"] is None


def test_a_restart_is_seen(g):
    assert g.post(f"{g.url}/restart").json()["health"] == "restarting"
    assert [i["health"] for i in g.get("/instances").json()["items"]] == ["restarting"]
    assert g.post(f"{g.url}/restart").status_code == 409
    g.engine.fail = "it does not start: see its log"
    run(g)
    i = g.get(g.url).json()
    assert (i["health"], i["restart_error"]) == ("up", "it does not start: see its log")
    g.engine.fail = None
    g.post(f"{g.url}/restart")
    run(g)
    i = g.get(g.url).json()
    assert (i["health"], i["restart_error"]) == ("up", None)
