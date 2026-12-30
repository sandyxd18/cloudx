"""A primary and its replicas, and the change of their roles, with the real engines and the files as they are on a server. Needs docker and the
image of tests/database/server (`docker build -t cloudx-test-db tests/database/server`); skipped where there is none, as in CI."""
import json
import secrets
import shutil
import subprocess
import threading
import time
from pathlib import Path

import pytest

AGENT = Path(__file__).parents[2] / "services/database/app/agent.py"
_text = (AGENT.parent / "replicas.py").read_text()   # only the one function: the module needs the whole service
exec(_text[_text.index("def _place"):_text.index("def answers")], _own := {})
place = _own["_place"]
IMAGE = "cloudx-test-db"
PORT = {"postgresql": 5432, "mariadb": 3306}
CLIENT = {"postgresql": "runuser -u postgres -- psql -XAtq -v ON_ERROR_STOP=1", "mariadb": "mariadb -N"}
# The agent, but for one call instead of the loop: what it would be told is the argument.
ONE = """
import importlib.util, json, sys
spec = importlib.util.spec_from_file_location("agent", "/agent.py"); a = importlib.util.module_from_spec(spec); spec.loader.exec_module(a)
g = a.Agent({"engine": sys.argv[1], "data": "/srv/dbdata", "url": "", "token": ""}, "v")
for told in json.loads(sys.argv[2]):
    if told == "join":
        g.db.begin(json.loads(sys.argv[3]))
    elif told == "logs":
        g.turn(True)
    elif told == "ship":
        until, names = g.db.cut(); g.db.drop(names) if names else None
    else:
        g.member(told, True)
try:
    seen = g.db.look()
except Exception:
    seen = None
print("\\n" + json.dumps({**(g.standing(seen) or {}), "users": [u["name"] for u in (seen or {}).get("users", [])]}))
"""


def docker(*args, data=None, check=True, timeout=45):
    p = subprocess.run(["docker", *args], capture_output=True, text=True, input=data, timeout=timeout)
    assert not check or p.returncode == 0, p.stdout[-1500:] + p.stderr[-1500:]
    return p.stdout.strip()


pytestmark = pytest.mark.skipif(not shutil.which("docker") or subprocess.run(["docker", "image", "inspect", IMAGE], capture_output=True).returncode != 0, reason=f"no image {IMAGE} here")


class Server:
    def __init__(self, engine, net, n):
        self.engine, self.box, self.name = engine, f"{net}-{n}", f"cloudx_replica_{n:08x}"
        docker("run", "-d", "--rm", "--init", "--name", self.box, "--network", net, "--tmpfs", "/srv/dbdata:size=600m", IMAGE)
        docker("cp", "-q", str(AGENT), f"{self.box}:/agent.py")
        docker("exec", "-i", self.box, "tee", "/one.py", data=ONE)
        self.ip = docker("inspect", "-f", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}", self.box)
        self.sh({"postgresql": "echo \"listen_addresses = '*'\" > /etc/postgresql/16/main/conf.d/10.conf; sed -i \"s|^data_directory.*|data_directory = '/srv/dbdata/pgdata'|\" /etc/postgresql/16/main/postgresql.conf",
                 "mariadb": "printf '[mysqld]\\nbind-address = 0.0.0.0\\nskip-name-resolve\\ndatadir = /srv/dbdata/mysql\\n' > /etc/mysql/mariadb.conf.d/99-cloudx.cnf"}[engine])

    def sh(self, text, **kw):
        return docker("exec", self.box, "bash", "-c", text, **kw)

    def sql(self, text, check=True):
        return docker("exec", "-i", self.box, *CLIENT[self.engine].split(), data=text, check=check)

    def tell(self, *told, group=None):
        out = docker("exec", self.box, "python3", "-I", "/one.py", self.engine, json.dumps(told), *([json.dumps(group)] if group else []))
        self.said = out
        return json.loads(out.splitlines()[-1])

    def first(self):
        """The database of a new instance."""
        self.sh("cp -a /var/lib/postgresql/16/main /srv/dbdata/pgdata" if self.engine == "postgresql" else "cp -a /var/lib/mysql /srv/dbdata/mysql")
        self.sh("systemctl start " + self.engine)
        self.sql("CREATE TABLE t (n int primary key)" if self.engine == "postgresql" else "CREATE DATABASE shop; CREATE TABLE shop.t (n int primary key); ALTER USER root@localhost IDENTIFIED VIA unix_socket")

    def copy_of(self, other):
        """What a volume made from a backup has: the files of one moment, of a database that runs."""
        who = "postgres" if self.engine == "postgresql" else "mariadbd"
        other.sh(f"sync; pkill -STOP {who}; tar c -C /srv/dbdata . > /tmp/copy.tar; pkill -CONT {who}")
        subprocess.run(f"docker exec {other.box} cat /tmp/copy.tar | docker exec -i {self.box} tar x -C /srv/dbdata", shell=True, check=True, timeout=60)
        self.sh("rm -f /srv/dbdata/pgdata/postmaster.pid")

    @property
    def table(self):
        return "t" if self.engine == "postgresql" else "shop.t"

    def rows(self):
        return self.sql(f"SELECT count(*) FROM {self.table}")

    def add(self, a, z):
        self.sql(f"INSERT INTO {self.table} " + (f"SELECT generate_series({a}, {z})" if self.engine == "postgresql" else f"SELECT seq FROM (SELECT seq FROM shop.seq_{a}_to_{z}) s"))


class Group:
    def __init__(self, engine):
        self.engine, self.net = engine, f"cloudx-test-{secrets.token_hex(4)}"
        docker("network", "create", self.net)
        self.all, self.hashes = [], {}

    def server(self):
        self.all.append(Server(self.engine, self.net, len(self.all) + 1))
        return self.all[-1]

    def primary(self, s, others, keep=(), **kw):
        return {"role": "primary", "name": s.name, "port": PORT[self.engine], "keep": list(keep), "replicas": [{"name": o.name, "hash": self.hashes.get(o.name)} for o in others], **kw}

    def replica(self, s, of, keep=()):
        return {"role": "replica", "name": s.name, "host": of.ip, "port": PORT[self.engine], "keep": list(keep)}

    def frozen(self, s, turn="t1"):
        return {"role": "frozen", "name": s.name, "port": PORT[self.engine], "turn": turn}

    def replicate(self, a, b, others=()):
        a.tell(self.primary(a, [*others, b]))          # the logs that the copy will need are kept from here on
        b.copy_of(a)
        self.hashes[b.name] = b.tell("join", group=self.replica(b, a))["hash"]
        b.sh("systemctl start " + self.engine)
        said = a.tell(self.primary(a, [*others, b]))
        assert b.name in said["ready"] and not said.get("error"), a.said
        self.until(lambda: b.tell(self.replica(b, a))["connected"], b)

    def until(self, fn, *show):
        for _ in range(40):
            if fn():
                return
            time.sleep(.3)
        raise AssertionError("\n".join(getattr(s, "said", "") for s in show))

    def end(self):
        docker("rm", "-f", *(s.box for s in self.all), check=False)
        docker("network", "rm", self.net, check=False)


@pytest.fixture(params=["postgresql", "mariadb"])
def g(request):
    it = Group(request.param)
    try:
        yield it
    finally:
        it.end()


def same(g, *servers):
    g.until(lambda: len({s.rows() for s in servers}) == 1, *servers)
    return servers[0].rows()


def test_a_change_of_roles_loses_nothing(g):
    a, b = g.server(), g.server()
    a.first()
    a.add(1, 1000)
    g.replicate(a, b)
    a.add(1001, 2000)
    assert same(g, b, a) == "2000"
    said = b.tell(g.replica(b, a))
    assert said["role"] == "replica" and said["lag"] == 0 and said["position"] and not said["error"], said
    assert a.tell(g.primary(a, [b]))["users"] == []                              # the user of the replica is none of the project
    # the positions of both can be compared: so it is known up to when a replica has everything
    first = place(a.tell(g.primary(a, [b]))["position"])
    g.until(lambda: place(b.tell(g.replica(b, a))["position"]) >= first > 0, a, b)
    a.sql(f"INSERT INTO {a.table} VALUES (0)")
    assert place(a.tell(g.primary(a, [b]))["position"]) > first
    a.sql(f"DELETE FROM {a.table} WHERE n = 0")
    same(g, b, a)
    before = b.rows()
    b.sql(f"INSERT INTO {b.table} VALUES (-1)", check=False)                     # as the admin, whom read_only would not stop
    b.sql("CREATE DATABASE wrong", check=False)
    assert b.rows() == before and b.tell(g.replica(b, a))["connected"]

    written, stop = [], threading.Event()

    def write():
        n = 10000
        while not stop.is_set():
            p = subprocess.run(["docker", "exec", "-i", a.box, *CLIENT[g.engine].split()], input=f"INSERT INTO {a.table} VALUES ({n})", text=True, capture_output=True)
            if p.returncode:
                return
            written.append(n)
            n += 1
    w = threading.Thread(target=write)
    w.start()
    time.sleep(1.5)
    frozen = a.tell(g.frozen(a))
    stop.set()
    w.join()
    assert frozen["role"] == "frozen" and frozen["position"] and frozen["turn"] == "t1", a.said
    assert a.tell(g.frozen(a))["position"] == frozen["position"]                 # asked again
    g.hashes[a.name] = frozen["hash"]
    lead = g.primary(b, [a], turn="t1", after=frozen["position"])
    assert b.tell(lead)["role"] == "primary" and "refused" not in b.said, b.said
    assert int(b.rows()) == 2000 + len(written) and written
    b.add(3001, 3100)
    g.until(lambda: a.tell(g.replica(a, b)).get("connected"), a)
    assert same(g, a, b) == str(2100 + len(written))
    assert b.tell(lead)["users"] == []
    # and back
    g.hashes[b.name] = b.tell(g.frozen(b, "t2"))["hash"]
    at = b.tell(g.frozen(b, "t2"))["position"]
    assert a.tell(g.primary(a, [b], turn="t2", after=at))["role"] == "primary", a.said
    a.add(4001, 4010)
    g.until(lambda: b.tell(g.replica(b, a)).get("connected"), b)
    assert same(g, a, b) == str(2110 + len(written))


def test_a_primary_that_is_gone(g):
    """Three: the first goes away, the second takes over, and the third follows it."""
    a, b, c = g.server(), g.server(), g.server()
    a.first()
    g.replicate(a, b)
    g.replicate(a, c, [b])
    a.add(1, 500)
    assert same(g, a, b, c) == "500"
    docker("kill", a.box)
    said = b.tell(g.primary(b, [c], turn="t1"))
    assert said["role"] == "primary" and "refused" not in said, b.said
    b.add(501, 600)
    g.until(lambda: c.tell(g.replica(c, b)).get("connected"), c)
    assert same(g, b, c) == "600"


def test_a_replica_that_lacks_changes_does_not_take_over(g):
    a, b = g.server(), g.server()
    a.first()
    g.replicate(a, b)
    docker("network", "disconnect", "-f", g.net, b.box)
    a.add(1, 100)
    at = a.tell(g.frozen(a))["position"]
    b.sh("sed -i 's/^CATCH_UP = .*/CATCH_UP = 2/' /agent.py")
    said = b.tell(g.primary(b, [a], turn="t1", after=at))
    assert said["role"] == "replica" and "did not get the last changes" in said["refused"] and said["turn"] == "t1", b.said
    assert a.tell(g.primary(a, [b]))["role"] == "primary", a.said                # so the first goes on
    a.add(101, 110)
    assert a.rows() == "110"
    docker("network", "connect", "--ip", b.ip, g.net, b.box, check=False)


def test_without_a_group_nothing_is_kept_for_its_replicas(g):
    a, b, c = g.server(), g.server(), g.server()
    a.first()
    g.replicate(a, b)
    c.copy_of(a)                                                                  # a restored backup
    c.sh("systemctl start " + g.engine)
    c.tell(None)
    assert c.sql("SELECT count(*) FROM pg_replication_slots" if g.engine == "postgresql" else "SELECT count(*) FROM mysql.user WHERE User LIKE 'cloudx%'") == "0"
    a.tell(g.primary(a, []))                                                      # the last replica was deleted
    assert a.sql("SELECT count(*) FROM pg_replication_slots" if g.engine == "postgresql" else "SELECT count(*) FROM mysql.user WHERE User LIKE 'cloudx%'") == "0"


def test_a_replica_takes_no_change_while_it_starts(g):
    """Not from the admin either, who can connect at any moment. One change of its own, and it can never follow again."""
    a, b = g.server(), g.server()
    a.first()
    a.add(1, 10)
    g.replicate(a, b)
    docker("exec", "-d", b.box, "bash", "-c", f"for w in 1 2 3 4; do (while [ ! -e /stop ]; do echo 'INSERT INTO {b.table} SELECT 1 + max(n) FROM {b.table}' | {CLIENT[g.engine]} >/dev/null 2>&1 && echo taken >> /taken; done) & done; wait")
    for _ in range(6):
        b.sh(f"systemctl restart {g.engine}")
        g.until(lambda: b.tell(g.replica(b, a)).get("connected"), b)
    b.sh("touch /stop")
    assert b.sh("cat /taken 2>/dev/null | wc -l") == "0"
    a.add(11, 20)
    assert same(g, a, b) == "20"


def test_what_was_answered_while_the_primary_stopped_is_there(g):
    """Many write until the last moment. What they were told is stored has to be on the new primary."""
    a, b = g.server(), g.server()
    a.first()
    g.replicate(a, b)
    here, other = a, b
    for turn in ("t1", "t2", "t3"):
        first = 1000000 * int(turn[1])
        # each number is said after its INSERT was answered
        say = r"\\echo &" if g.engine == "postgresql" else "SELECT &;"
        client = CLIENT[g.engine].replace("mariadb -N", "mariadb -N -n")
        one = rf"seq $(({first} + w * 100000)) $(({first} + w * 100000 + 99999)) | sed 's/.*/INSERT INTO {here.table} VALUES (&);\n{say}/' | {client} > /told$w 2>/dev/null"
        docker("exec", "-d", here.box, "bash", "-c", f"rm -f /told*; for w in 1 2 3 4 5 6; do {one} & done; wait")
        time.sleep(1.2)
        frozen = here.tell(g.frozen(here, turn))
        assert frozen.get("position"), here.said
        told = {x.strip("; ") for x in here.sh("cat /told*").split("\n")} - {""}
        g.hashes[here.name] = frozen["hash"]
        said = other.tell(g.primary(other, [here], turn=turn, after=frozen["position"]))
        assert said["role"] == "primary" and "refused" not in said, other.said
        there = set(other.sql(f"SELECT n FROM {other.table}").split())
        assert len(told) > 50 and told <= there, sorted(told - there)[:9]
        g.until(lambda: here.tell(g.replica(here, other)).get("connected"), here)
        same(g, here, other)
        here, other = other, here
