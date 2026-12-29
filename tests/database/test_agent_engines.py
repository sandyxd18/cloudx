"""The SQL of the agent against real engines, in containers. Skipped where there is no docker or no image (CI has neither)."""
import importlib.util
import secrets
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from shared.db_cloudinit import verifier

spec = importlib.util.spec_from_file_location("db_agent", Path(__file__).parents[2] / "services/database/app/agent.py")
agent = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agent)

IMAGES = {"postgresql": "postgres:16", "mariadb": "mariadb:11"}
PW, NEW = "Firstpass_-123", "Secondpass_-45"


def docker(*args, **kw):
    return subprocess.run(["docker", *args], capture_output=True, text=True, timeout=60, **kw)


@pytest.fixture(scope="module", params=IMAGES)
def db(request):
    e = request.param
    if not shutil.which("docker") or docker("image", "inspect", IMAGES[e]).returncode:
        pytest.skip(f"no {IMAGES[e]} here")
    box = f"cloudx-test-{secrets.token_hex(4)}"
    env = ["-e", "POSTGRES_PASSWORD=x"] if e == "postgresql" else ["-e", "MARIADB_ALLOW_EMPTY_ROOT_PASSWORD=1", "-e", "MARIADB_ROOT_HOST=%"]
    assert docker("run", "-d", "--rm", "--name", box, *env, IMAGES[e]).returncode == 0
    before, agent.CLIENT = agent.CLIENT, {k: ["docker", "exec", "-i", box, *v] for k, v in agent.CLIENT.items()}
    try:
        it = agent.ENGINES[e]()
        for _ in range(120):
            log = docker("logs", box)
            if any(done in log.stdout + log.stderr for done in ("init process complete", "init process done")):
                try:
                    it.look()
                    break
                except RuntimeError:
                    pass
            time.sleep(.5)
        ip = docker("inspect", "-f", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}", box).stdout.strip()

        def login(user, pw, base, text="SELECT 1"):
            cmd = ["-e", f"PGPASSWORD={pw}", box, "psql", "-XAtq", "-v", "ON_ERROR_STOP=1", "-h", ip, "-U", user, "-d", base, "-c", text] if e == "postgresql" else \
                [box, "mariadb", "--skip-ssl", "-N", "-h", ip, f"-u{user}", f"-p{pw}", base, "-e", text]
            p = docker("exec", *cmd)
            return p.stdout.strip() if p.returncode == 0 else None
        it.login = login
        yield it
    finally:
        agent.CLIENT = before
        docker("rm", "-f", box)


def users(db):
    return {u["name"]: u["databases"] for u in db.look()["users"]}


def test_users_and_databases(db):
    h = lambda pw: verifier(db.engine, pw)   # noqa: E731
    assert db.look()["databases"] == [] and users(db) == {}
    for d in ("toko", "a_b", "axb"):
        db.create_database(d)
        db.create_database(d)   # the answer to CloudX was lost: it is asked again
    for u, bases in (("ana", ["toko"]), ("budi", ["toko"]), ("cici", ["a_b"])):
        db.create_user(u, h(PW), bases)
        db.create_user(u, h(PW), bases)
    assert db.look()["databases"] == ["a_b", "axb", "toko"]
    assert users(db) == {"ana": ["toko"], "budi": ["toko"], "cici": ["a_b"]}

    # each in its own databases only, and an underscore is an underscore
    assert db.login("ana", PW, "toko") == "1" and db.login("ana", "wrong", "toko") is None
    assert db.login("ana", PW, "a_b") is None and db.login("cici", PW, "a_b") == "1" and db.login("cici", PW, "axb") is None

    # what one makes, the other can use and change
    assert db.login("ana", PW, "toko", "CREATE TABLE t (n int)") is not None
    assert db.login("budi", PW, "toko", "INSERT INTO t VALUES (7)") is not None
    assert db.login("budi", PW, "toko", "ALTER TABLE t ADD COLUMN m int") is not None
    assert db.login("ana", PW, "toko", "SELECT n FROM t") == "7"

    db.set_password("ana", h(NEW))
    assert db.login("ana", PW, "toko") is None and db.login("ana", NEW, "toko") == "1"
    db.revoke("budi", "toko")
    db.revoke("budi", "toko")      # the answer to CloudX was lost
    assert db.login("budi", PW, "toko") is None and users(db)["budi"] == []
    db.grant("budi", "toko")
    assert db.login("budi", PW, "toko", "SELECT n FROM t") == "7"

    db.delete_user("ana")
    db.delete_user("ana")
    assert db.login("ana", NEW, "toko") is None and db.login("budi", PW, "toko", "SELECT n FROM t") == "7"   # its table stays

    # a new database with an old name is nobody's
    db.delete_database("a_b")
    db.delete_database("a_b")
    db.create_database("a_b")
    assert users(db)["cici"] == [] and db.login("cici", PW, "a_b") is None
    for d in ("toko", "a_b", "axb"):
        db.delete_database(d)
    assert db.look()["databases"] == []


def test_a_user_reaches_nothing_else(db):
    db.create_database("satu")
    db.create_user("dedi", verifier(db.engine, PW), ["satu"])
    assert db.login("dedi", PW, "satu", "CREATE USER evil") is None and db.login("dedi", PW, "satu", "CREATE DATABASE evil") is None
    assert db.login("dedi", PW, agent.FIRST[db.engine], "CREATE TABLE evil (n int)") is None
    with pytest.raises(Exception):
        db.grant("dedi", agent.FIRST[db.engine])


def test_the_admin(db):
    admin = {"postgresql": "postgres", "mariadb": "root"}[db.engine]
    db.reset_admin(verifier(db.engine, NEW))
    assert db.login(admin, NEW, agent.FIRST[db.engine]) == "1" and db.login(admin, "wrong", agent.FIRST[db.engine]) is None
    assert admin not in users(db) and db.look()["connections"] >= 1      # and the agent itself still gets in
    for work in (lambda: db.create_user(admin, verifier(db.engine, PW)), lambda: db.delete_user(admin)):
        with pytest.raises(ValueError):
            work()
    assert db.login(admin, NEW, agent.FIRST[db.engine]) == "1"


@pytest.mark.parametrize("bad", ["", "A", "1a", "a b", 'a"; DROP', "a'", "a`", "a" * 33, "a\n", None, "a-b"])
def test_no_name_leaves_its_quotes(bad):
    for e in agent.ENGINES.values():
        for work in (lambda: e().create_database(bad), lambda: e().grant("ok", bad), lambda: e().delete_user(bad)):
            with pytest.raises(ValueError):
                work()
        with pytest.raises(ValueError):
            e().set_password("ok", "' OR 1")
