"""The logs of a database: sent while it runs, and played back into a copy of its files. Real engines, in containers without python, so what the
agent runs on its server is run with `docker exec` here. Skipped where there is no docker or no image (CI has neither)."""
import importlib.util
import io
import secrets
import shutil
import subprocess
import time
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location("db_agent_logs", Path(__file__).parents[2] / "services/database/app/agent.py")
agent = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agent)

IMAGES = {"postgresql": ["postgres:16"], "mariadb": ["mariadb:10.11", "mariadb:10.11.14"]}   # the second is that of Ubuntu 24.04: mariadb-binlog speaks differently
DATA = {"postgresql": "/srv/dbdata/pgdata", "mariadb": "/srv/dbdata/mysql"}


def docker(*args, data=None):
    p = subprocess.run(["docker", *args], capture_output=True, input=data, timeout=60)
    assert p.returncode == 0, p.stderr.decode()
    return p.stdout


class Box:
    """A server: the engine, its volume, and the archive that stands in for the object store."""

    def __init__(self, engine, image, monkeypatch):
        self.engine, self.name, self.archive = engine, f"cloudx-test-{secrets.token_hex(4)}", {}
        docker("run", "-d", "--rm", "--name", self.name, "-u", "root", "--entrypoint", "sleep", image, "600")
        self.user = "postgres" if engine == "postgresql" else "mysql"
        self.sh(f"mkdir -p {DATA[engine]} /srv/dbdata/cloudx-logs /run/mysqld /arch; chown -R {self.user} /srv/dbdata /run/mysqld /arch; chmod 700 {DATA[engine]}")
        self.as_user("initdb -A trust /srv/dbdata/pgdata" if engine == "postgresql" else "mariadb-install-db --datadir=/srv/dbdata/mysql --auth-root-authentication-method=normal")
        db = self.db = agent.ENGINES[engine]()
        monkeypatch.setitem(agent.CLIENT, engine, ["docker", "exec", "-i", self.name, *{"postgresql": ["psql", "-h", "/tmp", "-U", "postgres", "-XAtq", "-v", "ON_ERROR_STOP=1", "-d"],
                                                                                        "mariadb": ["mariadb", "-uroot", "--batch", "--skip-column-names", "--database"]}[engine]])
        monkeypatch.setattr(agent, "BINLOG", ["docker", "exec", "-e", "TZ=UTC", self.name, "mariadb-binlog"])
        monkeypatch.setattr(agent, "opened", lambda path: io.BytesIO(docker("exec", self.name, "cat", path)))
        db.server = lambda *o: ["docker", "exec", "-u", "postgres", self.name, "postgres", "-D", DATA["postgresql"], "-k", "/tmp", *o]
        monkeypatch.setattr(agent.os, "makedirs", lambda *a, **k: None)
        db.halt = lambda: self.as_user(f"pg_ctl stop -D {DATA['postgresql']} -m fast -w")
        if engine == "postgresql":
            db.closed = lambda: sorted(self.sh("ls /srv/dbdata/cloudx-logs").split())
        db.starting = lambda options: self.start(options)
        db.stopping = self.stop
        db.room_for_logs = lambda: 10 ** 9   # its disk is in the container
        self.on = agent.logs_conf(engine, db.spool())

    def sh(self, text):
        return docker("exec", self.name, "bash", "-c", text).decode()

    def as_user(self, text):
        return docker("exec", "-u", self.user, self.name, "bash", "-c", text).decode()

    def start(self, options=""):
        if self.engine == "postgresql":
            self.as_user(f"pg_ctl start -w -D {DATA[self.engine]} -l /tmp/log -o \"-k /tmp {options}\"")
        else:
            docker("exec", "-d", "-u", "mysql", self.name, "bash", "-c", f"exec mariadbd --datadir={DATA[self.engine]} {options} >>/tmp/log 2>&1")
            self.wait()

    def wait(self):
        for _ in range(150):
            try:
                return self.db.sql("SELECT 1")
            except RuntimeError:
                time.sleep(.2)
        raise AssertionError(self.sh("tail -20 /tmp/log"))

    def stop(self):
        self.as_user(f"pg_ctl stop -D {DATA[self.engine]} -m fast -w" if self.engine == "postgresql" else
                     "mariadb-admin -uroot shutdown; while pgrep mariadbd >/dev/null; do sleep .1; done")

    def start_with_logs(self):
        self.sh(f"cat > /tmp/logs.conf <<'X'\n{self.on}X")
        if self.engine == "postgresql":
            self.sh(f"cat /tmp/logs.conf >> {DATA[self.engine]}/postgresql.conf")
            self.start()
        else:
            self.sh("cp /tmp/logs.conf /etc/mysql/conf.d/97.cnf")
            self.start()

    def ship(self):
        """What the agent does in one round, with a dict as the object store."""
        until, names = self.db.cut()
        for n in names:
            assert n not in self.archive
            self.archive[n] = agent.opened(self.db.log(n)).read()
        self.drop(names)
        return until, names

    def drop(self, names):
        if self.engine == "postgresql":
            self.sh("cd /srv/dbdata/cloudx-logs && rm -f " + " ".join(names))
        elif names:
            self.db.drop(names)

    def add(self, n=1):
        for _ in range(n):
            self.db.sql("INSERT INTO t(pad) SELECT 'x'", self.base)

    def rows(self):
        return int(self.db.sql("SELECT count(*) FROM t", self.base)[0][0])


@pytest.fixture(params=[(e, i) for e, images in IMAGES.items() for i in images], ids=lambda p: p[1])
def box(request, monkeypatch):
    engine, image = request.param
    if not shutil.which("docker") or subprocess.run(["docker", "image", "inspect", image], capture_output=True).returncode:
        pytest.skip(f"no {image} here")
    b = Box(engine, image, monkeypatch)
    try:
        b.start_with_logs()
        b.base = "postgres" if b.engine == "postgresql" else "mysql"
        b.db.sql("CREATE TABLE t(id serial primary key, pad text)" if b.engine == "postgresql" else "CREATE TABLE t(id int auto_increment primary key, pad text)", b.base)
        yield b
    finally:
        subprocess.run(["docker", "rm", "-f", b.name], capture_output=True)


def copy(b):
    """The files of the running engine as of one moment, and the engine is not told."""
    b.sh(f"pkill -STOP -x '{'postgres' if b.engine == 'postgresql' else 'mariadbd'}'; rm -rf /copy; cp -a {DATA[b.engine]} /copy; pkill -CONT -x '{'postgres' if b.engine == 'postgresql' else 'mariadbd'}'")


def recover(b, monkeypatch, until, names=None):
    """On a new server: the copy, and the logs that came after it."""
    b.stop()
    b.sh(f"rm -rf {DATA[b.engine]}; cp -a /copy {DATA[b.engine]}; rm -f {DATA[b.engine]}/postmaster.pid /etc/mysql/conf.d/97.cnf; rm -rf /arch/* /tmp/log")
    if b.engine == "postgresql":
        b.sh(f"sed -i /^archive_/d {DATA[b.engine]}/postgresql.conf")
    names = list(b.archive) if names is None else names
    for n in names:
        docker("exec", "-i", b.name, "bash", "-c", f"cat > /arch/{n}; chmod 644 /arch/{n}", data=b.archive[n])
    monkeypatch.setattr(agent, "FETCH", "cp /arch/%f %p && echo %f >> /tmp/fetched")
    b.as_user("rm -f /tmp/fetched; touch /tmp/fetched")
    b.db.prepare = lambda logs: b.as_user(f"touch {DATA['postgresql']}/recovery.signal")
    b.db.fetched = lambda n: n in b.sh("cat /tmp/fetched").split()
    monkeypatch.setattr(agent, "download", lambda url, path: b.as_user(f"cp {url} {path}"))
    monkeypatch.setattr(agent, "remove", lambda path: b.as_user(f"rm {path}"))
    b.db.recover({n: f"/arch/{n}" for n in names}, until)
    b.start()


def moment(b):
    """Between two seconds, as MariaDB knows no less."""
    time.sleep(1.1)
    t = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
    time.sleep(1.1)
    return t


def test_back_to_one_moment(box, monkeypatch):
    box.add(3)
    box.ship()
    box.add(2)
    copy(box)
    box.add(2)
    box.ship()
    box.add(1)
    wanted = moment(box)
    box.add(4)
    until, names = box.ship()
    assert names and until >= wanted
    box.add(5)   # never sent
    recover(box, monkeypatch, wanted)
    assert box.rows() == 8
    box.add(1)   # it is a database of its own now
    assert box.rows() == 9


def test_a_moment_after_the_last_change(box, monkeypatch):
    box.add(2)
    copy(box)
    box.add(2)
    box.ship()
    wanted = moment(box)
    recover(box, monkeypatch, wanted)
    assert box.rows() == 4


def test_nothing_was_written_after_the_copy(box, monkeypatch):
    box.add(2)
    box.ship()
    copy(box)
    recover(box, monkeypatch, moment(box), [])
    assert box.rows() == 2


def test_a_quiet_database_makes_no_logs_and_its_time_goes_on(box):
    box.add(1)
    first, names = box.ship()
    assert len(names) >= 1
    time.sleep(1.2)
    for _ in range(3):   # the engine may write something of its own once
        later, names = box.ship()
    assert names == [] and later > first


def test_a_log_that_is_missing_is_not_passed_over(box, monkeypatch):
    copy(box)
    for _ in range(3):
        box.add(2)
        box.ship()
    wanted = moment(box)
    box.add(1)
    box.ship()
    names = list(box.archive)
    with pytest.raises(RuntimeError):
        recover(box, monkeypatch, wanted, names[:-3] + names[-2:])


def test_the_first_log_after_the_copy_is_missing(box, monkeypatch):
    box.add(1)
    box.ship()
    before = list(box.archive)
    copy(box)
    for _ in range(2):
        box.add(2)
        box.ship()
    wanted = moment(box)
    box.add(1)
    box.ship()
    if box.engine == "postgresql":   # it has that log in the copy, but only the beginning of it
        box.add(1)
    with pytest.raises(RuntimeError):
        recover(box, monkeypatch, wanted, [n for n in box.archive if n not in before][1:])


def test_a_change_that_took_long_is_not_in_a_moment_before_its_end(box, monkeypatch):
    """MariaDB writes the time at which it began."""
    copy(box)
    box.add(1)
    slow = ["INSERT INTO t(pad) SELECT pg_sleep(4)", "INSERT INTO t(pad) SELECT SLEEP(4)"][box.engine == "mariadb"]
    p = subprocess.Popen([*agent.CLIENT[box.engine], box.base], stdin=subprocess.PIPE)
    p.stdin.write(slow.encode())
    p.stdin.close()
    wanted = moment(box)
    box.add(3)
    box.ship()
    assert p.wait(20) == 0
    time.sleep(1.1)
    box.ship()
    recover(box, monkeypatch, wanted)
    assert box.rows() == 1
