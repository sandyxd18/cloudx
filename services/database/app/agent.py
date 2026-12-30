"""Runs as root on the server of a CloudX database instance. database-api hands it out, and a new version by itself.

CloudX has no way into the network of a project, so this program says every few seconds how the database is, and asks what there is to
do. It has the standard library only, and is not imported by the service. No password reaches it: a user comes with the hash that the
engine keeps."""
import base64
import calendar
import glob
import gzip
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

CONF = "/etc/cloudx-db-agent.json"
EVERY = 10
MOST = 2000   # users, and databases, that are told to CloudX
CLIENT = {"postgresql": ["runuser", "-u", "postgres", "--", "psql", "-XAtq", "-v", "ON_ERROR_STOP=1", "-d"],
          "mariadb": ["mariadb", "--batch", "--skip-column-names", "--database"]}
FIRST = {"postgresql": "postgres", "mariadb": "mysql"}   # a database that is always there
UNIT = {"postgresql": "postgresql@{major}-main", "mariadb": "mariadb"}
SETTINGS = {"postgresql": "/etc/postgresql/{major}/main/conf.d/90-cloudx.conf", "mariadb": "/etc/mysql/mariadb.conf.d/98-cloudx-settings.cnf"}
STALE = "/run/cloudx-db-restart"   # MariaDB: what runs is not what its file says, until the restart
LOGS = {"postgresql": "/etc/postgresql/{major}/main/conf.d/91-cloudx-logs.conf", "mariadb": "/etc/mysql/mariadb.conf.d/97-cloudx-logs.cnf"}
MEMBER = {"postgresql": "/etc/postgresql/{major}/main/conf.d/92-cloudx-replica.conf", "mariadb": "/etc/mysql/mariadb.conf.d/97-cloudx-member.cnf"}
SECRET = "/etc/cloudx-db-replica.json"   # the password with which this server reads from a primary. CloudX has its hash only.
REPLICA = "cloudx_replica_"              # how the user and the slot of a replica begin
CATCH_UP = 60      # seconds for a replica to get the last changes of a primary that writes no more
HOLD = .25         # of the disk: logs that are kept for a replica that is away. After that it has to be made again
SHIP = 45          # seconds between two rounds of sending the logs
BATCH = 20         # logs of one request
FULL = .9          # of the disk: logs that cannot be sent are thrown away, so that the database goes on
PROGRAM = "/usr/local/lib/cloudx-db-agent.py"
RECOVER = "/run/cloudx-db-recover"
FETCH = f'python3 -I {PROGRAM} fetch "%f" "%p"'   # what PostgreSQL runs for a log that it needs
BINLOG = ["mariadb-binlog"]
SEGMENT = re.compile(r"[0-9A-F]{24}")
VALUE = re.compile(r"-?\d{1,15}(MB|M)?")
NAME = re.compile(r"[a-z][a-z0-9_]{0,31}")
HASH = {"postgresql": re.compile(r"SCRAM-SHA-256\$\d+:[A-Za-z0-9+/=]+\$[A-Za-z0-9+/=]+:[A-Za-z0-9+/=]+"), "mariadb": re.compile(r"\*[0-9A-F]{40}")}
GROUP = "cloudx_db_"   # PostgreSQL: the role that owns a database made here. Its users act as this role, so they share what they make.
OWN = {"mysql", "sys", "information_schema", "performance_schema"}


class Refused(RuntimeError):
    """A change of roles that did not begin: everything is as it was before."""


def reason(said):
    """The client of MariaDB can show the statement before it says what is wrong with it."""
    said = said.strip().splitlines() or ["the client failed"]
    return next((line for line in said if line.startswith("ERROR")), said[0])[:300]


def sql(engine, text, database=None, timeout=60):
    p = subprocess.run([*CLIENT[engine], database or FIRST[engine]], input=text, capture_output=True, text=True, timeout=timeout)
    if p.returncode:
        raise RuntimeError(reason(p.stderr))
    return [line.split("|" if engine == "postgresql" else "\t") for line in p.stdout.splitlines() if line]


def write(path, text, mode=0o644, owner=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    remove(path + ".new")
    with open(os.open(path + ".new", os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode), "w") as f:
        f.write(text)
    if owner:
        shutil.chown(path + ".new", owner, owner)
    os.replace(path + ".new", path)


def read(path):
    try:
        with open(path) as f:
            return f.read()
    except FileNotFoundError:
        return ""


def lines(settings):
    if not all(re.fullmatch(r"[a-z_]{1,64}", k) and VALUE.fullmatch(v) for k, v in settings.items()):
        raise ValueError("invalid setting")
    return "".join(f"{k} = {v}\n" for k, v in sorted(settings.items()))


def logs_conf(engine, spool):
    if engine == "postgresql":   # a log is in the spool under its name only when all of it is on the disk: PostgreSQL uses its own file again
        return (f"archive_mode = on\narchive_command = 'test -f {spool}/%f || {{ cp %p {spool}/.%f && sync {spool}/.%f && mv {spool}/.%f {spool}/%f && sync {spool}; }}'\n")
    return "[mysqld]\nlog_bin = binlog\nserver_id = 1\nsync_binlog = 1\nbinlog_format = ROW\nexpire_logs_days = 0\nmax_binlog_size = 64M\n"


def verifier(engine, password):
    """What the engine keeps to check a password."""
    if engine == "mariadb":
        return "*" + hashlib.sha1(hashlib.sha1(password.encode()).digest()).hexdigest().upper()
    salt = os.urandom(16)
    salted = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 4096)
    stored, server = hashlib.sha256(hmac.digest(salted, b"Client Key", "sha256")).digest(), hmac.digest(salted, b"Server Key", "sha256")
    salt, stored, server = (base64.b64encode(x).decode() for x in (salt, stored, server))
    return f"SCRAM-SHA-256$4096:{salt}${stored}:{server}"


def own_secret(engine):
    """The password of this server as a replica, and its hash. Made once."""
    if not (have := read(SECRET)):
        password = secrets.token_hex(24)
        have = json.dumps({"password": password, "hash": verifier(engine, password)})
        write(SECRET, have, 0o600)
    return json.loads(have)


def opened(path):
    return open(path, "rb")


def remove(path):
    if os.path.exists(path):
        os.remove(path)


def download(url, path):
    for wait in (1, 5, 20, 60, 0):
        try:
            with urllib.request.urlopen(url, timeout=60) as r, gzip.open(r) as log, open(path, "wb") as f:
                return shutil.copyfileobj(log, f)
        except (OSError, EOFError) as exc:   # URLError is one too
            if not wait:
                raise RuntimeError(f"a log could not be read: {type(exc).__name__} {exc}") from None
            time.sleep(wait)


def upload(path, url):
    with opened(path) as log, tempfile.TemporaryFile() as packed:
        with gzip.GzipFile(fileobj=packed, mode="wb", compresslevel=3) as z:
            shutil.copyfileobj(log, z)
        size = packed.tell()
        packed.seek(0)
        req = urllib.request.Request(url, packed, {"Content-Type": "application/gzip", "Content-Length": str(size)}, method="PUT")
        try:
            urllib.request.urlopen(req, timeout=300).close()
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"the object store refused a log: {exc.code} {exc.read(200).decode(errors='replace')}") from None
        except OSError as exc:
            raise RuntimeError(f"the object store could not be reached: {exc}") from None


class Engine:
    engine = ""

    def __init__(self, data="/srv/dbdata"):
        self.data = data

    def spool(self):
        return self.data.rstrip("/") + "/cloudx-logs"

    def mark(self, name):
        """Tells a log from another of the same name: MariaDB begins at 1 again after RESET MASTER."""
        with opened(self.log(name)) as f:
            return hashlib.sha256(f.read(4096)).hexdigest()[:16]

    def logs_path(self):
        return LOGS[self.engine].format(major=self.major())

    def logs_are_on(self):
        return read(self.logs_path()) == logs_conf(self.engine, self.spool())

    def logs_on(self):
        """The database restarts for it. When it does not start so, it goes on without logs."""
        shutil.rmtree(self.spool(), ignore_errors=True)   # a restored volume can have what its source did not send
        os.makedirs(self.spool(), 0o700)
        shutil.chown(self.spool(), *[{"postgresql": "postgres", "mariadb": "mysql"}[self.engine]] * 2)
        write(self.logs_path(), logs_conf(self.engine, self.spool()))
        try:
            self.restart()
        except Exception:
            self.logs_off()
            raise

    def sql(self, text, database=None, **kw):
        return sql(self.engine, text, database, **kw)

    def major(self):
        """PostgreSQL: the version whose files are here."""
        return (sorted(os.path.basename(os.path.dirname(p)) for p in glob.glob("/etc/postgresql/*/main")) or ["0"])[-1]

    def conf(self):
        return SETTINGS[self.engine].format(major=self.major())

    def settings(self):
        """Those that CloudX wrote."""
        return dict(re.findall(r"^(\w+) = (\S+)$", read(self.conf()), re.M))

    def systemctl(self, what):
        return subprocess.run(["systemctl", what, UNIT[self.engine].format(major=self.major())], capture_output=True, timeout=300).returncode == 0

    def failed(self):
        return self.systemctl("is-failed")

    def stopped(self):
        """Not while it starts, which takes long after a power loss."""
        return subprocess.run(["systemctl", "is-active", UNIT[self.engine].format(major=self.major())], capture_output=True, text=True, timeout=60).stdout.strip() in ("inactive", "failed")

    def member_path(self):
        return MEMBER[self.engine].format(major=self.major())

    def marker(self):
        """There while this primary is stopped for another one: up to which change it got."""
        return self.data.rstrip("/") + "/.cloudx-frozen"

    def lead(self, group):
        """Become the primary, or go on as one after a change of roles that was given up."""
        if self.role() == "frozen":
            self.thaw(group)
        elif self.role() == "replica":
            self.promote(group.get("after"), group)

    def off(self):
        """Another one is the primary now, and this one was not asked."""
        subprocess.run(["systemctl", "disable", "postgresql" if self.engine == "postgresql" else "mariadb"], capture_output=True, timeout=60)
        self.systemctl("stop")

    def room_for_logs(self):
        s = os.statvfs(self.data)
        return int(HOLD * s.f_blocks * s.f_frsize)

    def starts(self):
        """None, or what is wrong."""
        try:
            if not self.systemctl("restart"):
                return "it does not start"
        except subprocess.SubprocessError:
            return "it does not start"
        end = time.monotonic() + 60
        while True:
            try:
                self.sql("SELECT 1")
                return None
            except Exception:  # best-effort: it is still starting
                if time.monotonic() >= end:
                    return "it does not answer"
                time.sleep(1)

    def restart(self):
        """With the settings of its last good start when it does not start with the new ones: a database that is down helps nobody."""
        path = self.conf()
        new, good = read(path), read(path + ".good")
        error = self.starts()
        if error and new != good:
            write(path, good)
            if not self.starts():
                raise RuntimeError(f"{error} with the new settings, so those of before are back")
            write(path, new)   # they are not the reason
        if error:
            raise RuntimeError(f"{error}: see its log")
        write(path + ".good", new)
        remove(STALE)


def name(text):
    """The API checks names too. They go into SQL here, so this does not depend on it."""
    if not isinstance(text, str) or not NAME.fullmatch(text):
        raise ValueError("invalid name")
    return text


def replica(text):
    if not isinstance(text, str) or not re.fullmatch(REPLICA + r"[0-9a-f]{8}", text):
        raise ValueError("invalid name of a replica")
    return text


def address(text):
    return str(ipaddress.ip_address(text))


def lsn(text):
    if not re.fullmatch(r"[0-9A-F]{1,8}/[0-9A-F]{1,8}", text):
        raise ValueError("invalid position")
    return text


def covers(have, need):
    """Whether a server at the position `have` has all that `need` names."""
    have = {d: int(n) for d, _, n in (x.split("-") for x in have.split(",") if x)}
    return all(have.get(d, -1) >= int(n) for d, _, n in (x.split("-") for x in need.split(",") if x))


def gtid(text):
    if not re.fullmatch(r"\d+-\d+-\d+(,\d+-\d+-\d+)*", text):
        raise ValueError("invalid position")
    return text


def secret(engine, text):
    if not isinstance(text, str) or not HASH[engine].fullmatch(text):
        raise ValueError("invalid password hash")
    return text


class PostgreSQL(Engine):
    engine = "postgresql"

    def configure(self, settings):
        path = self.conf()
        before = read(path)
        write(path, lines(settings))
        (ok, wrong), = self.sql("SELECT pg_reload_conf(), (SELECT string_agg(f.name || ': ' || f.error, ', ') FROM pg_file_settings f LEFT JOIN pg_settings s USING (name) "
                                "WHERE f.error IS NOT NULL AND f.sourcefile LIKE '%90-cloudx.conf' AND s.context IS DISTINCT FROM 'postmaster')")   # those wait for a restart
        if wrong:
            write(path, before)
            self.sql("SELECT pg_reload_conf()")
            raise RuntimeError(wrong[:300])
        if ok != "t":
            raise RuntimeError("the settings were not read")

    def look(self):
        """What CloudX shows. Superusers and the roles of CloudX are not users of the API."""
        bases = sorted(d for d, in self.sql("SELECT datname FROM pg_database WHERE NOT datistemplate AND datname <> 'postgres'"))
        users = [u for u, in self.sql(f"SELECT rolname FROM pg_roles WHERE rolcanlogin AND NOT rolsuper AND NOT starts_with(rolname, '{REPLICA}')")]
        may = self.sql(f"SELECT u.rolname, substr(g.rolname, {len(GROUP) + 1}) FROM pg_auth_members m JOIN pg_roles u ON u.oid = m.member "
                       f"JOIN pg_roles g ON g.oid = m.roleid WHERE starts_with(g.rolname, '{GROUP}')")
        (version, used, room), = self.sql("SELECT current_setting('server_version'), (SELECT count(*) FROM pg_stat_activity WHERE backend_type = 'client backend'), "
                                          "current_setting('max_connections')")
        (stale,), = self.sql("SELECT count(*) FROM pg_settings WHERE pending_restart")
        return {"version": version.split()[0], "connections": int(used), "max_connections": int(room), "databases": bases, "settings": self.settings(), "restart_needed": stale != "0",
                "users": [{"name": u, "databases": sorted(d for n, d in may if n == u)} for u in sorted(users)]}

    def create_database(self, database):
        d = name(database)
        if not self.sql(f"SELECT 1 FROM pg_roles WHERE rolname = '{GROUP}{d}'"):
            self.sql(f'CREATE ROLE "{GROUP}{d}" NOLOGIN')
        if not self.sql(f"SELECT 1 FROM pg_database WHERE datname = '{d}'"):
            self.sql(f'CREATE DATABASE "{d}" OWNER "{GROUP}{d}"')
        self.sql(f'REVOKE ALL ON DATABASE "{d}" FROM PUBLIC')   # else every user may connect to it

    def delete_database(self, database):
        d = name(database)
        self.sql(f'DROP DATABASE IF EXISTS "{d}" WITH (FORCE)')
        self.sql(f'DROP ROLE IF EXISTS "{GROUP}{d}"')

    def create_user(self, user, password_hash, databases=()):
        u, h = name(user), secret(self.engine, password_hash)
        there = self.sql(f"SELECT rolsuper FROM pg_roles WHERE rolname = '{u}'")
        if there and there[0][0] != "f":
            raise ValueError("this is a superuser")
        self.sql(f"""{'ALTER' if there else 'CREATE'} ROLE "{u}" LOGIN PASSWORD '{h}'""")
        for d in databases:
            self.grant(u, d)

    def set_password(self, user, password_hash):
        self.sql(f"""ALTER ROLE "{name(user)}" PASSWORD '{secret(self.engine, password_hash)}'""")

    def grant(self, user, database):
        u, d = name(user), name(database)
        if not self.sql(f"SELECT 1 FROM pg_roles r JOIN pg_database d ON d.datdba = r.oid WHERE r.rolname = '{GROUP}{d}' AND d.datname = '{d}'"):
            raise ValueError(f"the database {d} was not made through CloudX: use GRANT in it")
        self.sql(f'GRANT "{GROUP}{d}" TO "{u}"; ALTER ROLE "{u}" IN DATABASE "{d}" SET role = \'{GROUP}{d}\'')

    def revoke(self, user, database):
        u, d = name(user), name(database)
        self.sql(f'REVOKE "{GROUP}{d}" FROM "{u}"; ALTER ROLE "{u}" IN DATABASE "{d}" RESET role')
        self.sql(f"SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = '{u}' AND datname = '{d}'")

    def delete_user(self, user):
        u = name(user)
        there = self.sql(f"SELECT rolsuper FROM pg_roles WHERE rolname = '{u}'")
        if not there:
            return
        if there[0][0] != "f":
            raise ValueError("this is a superuser")
        self.sql(f'ALTER ROLE "{u}" NOLOGIN')
        self.sql(f"SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = '{u}'")
        for d, in self.sql("SELECT datname FROM pg_database WHERE datallowconn"):   # what it made stays, for the others
            owner, = self.sql("SELECT datdba::regrole FROM pg_database WHERE datname = current_database()", d)[0]
            self.sql(f'REASSIGN OWNED BY "{u}" TO {owner}; DROP OWNED BY "{u}"', d)
        self.sql(f'DROP ROLE "{u}"')

    def reset_admin(self, password_hash):
        self.sql(f"ALTER ROLE postgres PASSWORD '{secret(self.engine, password_hash)}'")

    def logs_off(self):
        """Without a restart. The command says that each log was kept, else PostgreSQL would hold on to all of them."""
        write(self.logs_path(), "archive_mode = on\narchive_command = 'true'\n")
        shutil.rmtree(self.spool(), ignore_errors=True)
        if self.failed():
            self.restart()
        else:
            self.sql("SELECT pg_reload_conf()")

    def closed(self):
        return sorted(n for n in os.listdir(self.spool()) if SEGMENT.fullmatch(n))

    def log(self, name):
        return f"{self.spool()}/{name}"

    def cut(self):
        """Close the log that is written to. (a time up to which every change is in the closed logs, those that were not sent)"""
        (until,), = self.sql("SELECT to_char((clock_timestamp() - interval '1 second') AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS')")
        self.sql("SELECT pg_switch_wal()")   # does nothing when nothing was written
        end = time.monotonic() + 60
        while self.sql("SELECT count(*) FROM pg_ls_archive_statusdir() WHERE name ~ '^[0-9A-F]{24}[.]ready$'") != [["0"]]:
            if time.monotonic() >= end:
                raise RuntimeError("PostgreSQL does not hand over its logs: see its log")
            time.sleep(.5)
        return until, self.closed()

    def drop(self, names):
        for n in names:
            os.remove(self.log(n))

    # ── one of a group: a primary, and replicas that read from it ──

    def signal(self):
        return f"{self.data}/pgdata/standby.signal"

    def role(self):
        return "frozen" if os.path.exists(self.marker()) else "replica" if os.path.exists(self.signal()) else "primary"

    def control(self):
        p = subprocess.run([f"/usr/lib/postgresql/{self.major()}/bin/pg_controldata", f"{self.data}/pgdata"], check=True, capture_output=True, text=True, timeout=60, env={"LC_ALL": "C"})
        return dict(re.findall(r"^([^:]+):\s+(.*)$", p.stdout, re.M))

    def standby(self, group):
        """Its configuration as a replica. A standby has to allow as many connections as its primary, or it does not go on."""
        most, mine = int(self.control()["max_connections setting"]), int(self.settings().get("max_connections", 100))
        secret_, number = own_secret(self.engine)["password"], int(group["port"])
        host, me = address(group["host"]), replica(group["name"])
        return (f"primary_conninfo = 'host={host} port={number} user={me} password={secret_} application_name={me} connect_timeout=10 keepalives_idle=10 keepalives_interval=5 keepalives_count=3'\n"
                f"primary_slot_name = '{me}'\nwal_receiver_timeout = 20s\nwal_keep_size = 256MB\n" + (f"max_connections = {most}\n" if most > mine else ""))

    def begin(self, group):
        """In the files of a copy of the primary, before the first start."""
        self.clear_slots()
        write(self.member_path(), self.standby(group), 0o600, "postgres")
        write(self.signal(), "", 0o600, "postgres")

    def clear_slots(self):
        for path in glob.glob(f"{self.data}/pgdata/pg_replslot/*"):   # those of the primary: here they would keep logs for nobody
            shutil.rmtree(path)

    def follow(self, group):
        was, conf = self.role(), self.standby(group)
        if was == "primary":
            raise RuntimeError("it was a primary until now, and can have changes that the others do not have")
        if was != "replica":
            self.systemctl("stop")
            self.begin(group)
            remove(self.marker())
            if error := self.starts():
                raise RuntimeError(f"it does not start as a replica: {error}")
        elif read(self.member_path()) != conf:
            write(self.member_path(), conf, 0o600, "postgres")
            self.sql("SELECT pg_reload_conf()")
        if int(self.sql("SELECT current_setting('max_connections')")[0][0]) < int(self.control()["max_connections setting"]) and (error := self.starts()):
            raise RuntimeError(f"it does not start with the connections of its primary: {error}")

    def standing(self):
        """How far this replica is: seconds behind the primary, None when that is not known."""
        (at, lag, status), = self.sql("SELECT pg_last_wal_replay_lsn(), CASE WHEN pg_last_wal_receive_lsn() = pg_last_wal_replay_lsn() THEN 0 "
                                      "ELSE greatest(extract(epoch FROM clock_timestamp() - pg_last_xact_replay_timestamp()), 0) END, (SELECT status FROM pg_stat_wal_receiver)")
        there = status == "streaming"
        return {"connected": there, "position": at, "lag": round(float(lag), 1) if there and lag else None, "error": None}

    def freeze(self, group):
        """Stop. PostgreSQL sends all that it has to its replicas before it ends. If it is started, it is as a replica of nobody."""
        if not os.path.exists(self.marker()):
            try:
                self.systemctl("stop")
                state = self.control()
                if state["Database cluster state"] != "shut down":
                    raise RuntimeError(f"it is {state['Database cluster state']}")
                write(self.marker(), state["Latest checkpoint location"])
                write(self.signal(), "", 0o600, "postgres")
            except Exception as exc:
                self.thaw(group)
                raise Refused(f"the primary did not stop: {exc}") from None
        return read(self.marker())

    def thaw(self, group):
        self.systemctl("stop")
        remove(self.signal())
        remove(self.marker())
        remove(self.member_path())
        if error := self.starts():
            raise RuntimeError(error)

    def promote(self, after, group):
        end = time.monotonic() + CATCH_UP
        while after and self.sql(f"SELECT pg_last_wal_replay_lsn() > '{lsn(after)}'") != [["t"]]:
            if time.monotonic() >= end:
                raise Refused("the replica did not get the last changes of the primary")
            time.sleep(.2)
        self.sql("SELECT pg_promote(true, 50)")   # from here on there is no way back: when it takes longer, the next round sees it
        if self.sql("SELECT pg_is_in_recovery()") != [["f"]]:
            raise RuntimeError("it is becoming the primary")
        remove(self.signal())
        remove(self.member_path())
        self.sql("SELECT pg_reload_conf()")

    def reached(self):
        """Up to where a primary has changes."""
        return self.sql("SELECT pg_current_wal_lsn()")[0][0]

    def serve(self, replicas, group):
        """As the primary: a user and a slot for each replica, and nothing for others."""
        want = {replica(x["name"]): x["hash"] for x in replicas}
        users = dict(self.sql(f"SELECT rolname, coalesce(rolpassword, '') FROM pg_authid WHERE starts_with(rolname, '{REPLICA}')"))
        slots = {n: (state, pid) for n, state, pid in self.sql(f"SELECT slot_name, wal_status, active_pid FROM pg_replication_slots WHERE starts_with(slot_name, '{REPLICA}')")}
        if want:
            self.let_in(want)
        for n, h in want.items():
            if n not in slots:
                self.sql(f"SELECT pg_create_physical_replication_slot('{n}', true)")
            if h and users.get(n) != h:
                self.sql(f"""{'ALTER' if n in users else 'CREATE'} ROLE "{n}" LOGIN REPLICATION PASSWORD '{secret(self.engine, h)}'""")
        for n in slots.keys() - want.keys():
            if slots[n][1]:
                self.sql(f"SELECT pg_terminate_backend({int(slots[n][1])}, 5000)")
            self.sql(f"SELECT pg_drop_replication_slot('{replica(n)}')")
        for n in users.keys() - want.keys():
            self.sql(f'DROP ROLE "{replica(n)}"')
        return {"ready": sorted(want), "lost": sorted(n for n in want if slots.get(n, ("",))[0] == "lost")}

    def trim(self, keep):
        """The slots do it."""

    def let_in(self, names):
        top = f"/etc/postgresql/{self.major()}/main"
        hba = read(f"{top}/pg_hba.conf").partition("\n# CloudX: replicas\n")[0]
        new = hba + "\n# CloudX: replicas\n" + "".join(f"host replication {n} all scram-sha-256\n" for n in sorted(names))
        limit = f"max_slot_wal_keep_size = {self.room_for_logs() >> 20}MB\nwal_keep_size = 256MB\nwal_sender_timeout = 15s\n"   # a stop waits so long for a replica that is gone
        if new != read(f"{top}/pg_hba.conf") or limit != read(f"{top}/conf.d/93-cloudx-primary.conf"):
            write(f"{top}/pg_hba.conf", new, 0o640, "postgres")
            write(f"{top}/conf.d/93-cloudx-primary.conf", limit)
            self.sql("SELECT pg_reload_conf()")

    def server(self, *options):
        v = self.major()
        return ["runuser", "-u", "postgres", "--", f"/usr/lib/postgresql/{v}/bin/postgres", "-c", f"config_file=/etc/postgresql/{v}/main/postgresql.conf", *options]

    def halt(self):
        subprocess.run(["runuser", "-u", "postgres", "--", f"/usr/lib/postgresql/{self.major()}/bin/pg_ctl", "stop", "-D", f"{self.data}/pgdata", "-m", "fast", "-w", "-t", "600"],
                       check=True, capture_output=True, timeout=660)

    def prepare(self, logs):
        """For `fetch`, which PostgreSQL runs as its own user."""
        os.makedirs(RECOVER, 0o700, exist_ok=True)
        write(f"{RECOVER}/logs.json", json.dumps(logs))
        write(f"{self.data}/pgdata/recovery.signal", "")
        for path in (RECOVER, f"{RECOVER}/logs.json", f"{self.data}/pgdata/recovery.signal"):
            shutil.chown(path, "postgres", "postgres")

    def fetched(self, name):
        return os.path.exists(f"{RECOVER}/{name}")

    def recover(self, logs, until):
        """Play the logs back into the files of a backup, and stop before the first change after `until` (UTC)."""
        self.prepare(logs)
        if not self.play("-c", f"recovery_target_time={until}+00"):
            # PostgreSQL does not start when there is no change after that time. Then all that there is, is what is wanted: if it had the last log.
            if logs and not self.fetched(list(logs)[-1]):
                raise RuntimeError("the logs of the backup do not follow each other, or one is damaged")
            if not self.play():
                raise RuntimeError("PostgreSQL does not start from the backup and its logs")

    def play(self, *target):
        """Without hot standby it takes no connection before it is done, and does not mind that the source allowed more of them."""
        p = subprocess.Popen(self.server("-c", "hot_standby=off", "-c", "listen_addresses=", "-c", "archive_mode=off", "-c", f"restore_command={FETCH}",
                                         "-c", "recovery_target_action=promote", *target))
        while p.poll() is None:
            try:
                if self.sql("SELECT pg_is_in_recovery()") == [["f"]]:
                    self.halt()
                    p.wait(60)
                    return True
            except RuntimeError:
                pass   # it is still at it
            time.sleep(1)
        return False


class MariaDB(Engine):
    engine = "mariadb"

    def configure(self, settings):
        path, text = self.conf(), "[mysqld]\n" + lines(settings)
        before, done = self.settings(), 0
        try:
            for k, v in settings.items():   # all that can be set here can be set while it runs
                self.sql(f"SET GLOBAL {k} = {int(v[:-1]) * 1024 * 1024 if v.endswith('M') else int(v)}")
                done += 1
        except Exception:
            if done:
                write(STALE, "")
            raise
        write(path, text)
        if before.keys() - settings.keys():
            write(STALE, "")

    def look(self):
        bases = sorted(d for d, in self.sql("SELECT schema_name FROM information_schema.schemata") if d not in OWN)
        users = [u for u, in self.sql("SELECT User FROM mysql.global_priv WHERE Host = '%' AND User NOT IN ('root', '')") if not u.startswith(REPLICA)]
        may = self.sql("SELECT User, REPLACE(Db, CHAR(92), '') FROM mysql.db WHERE Host = '%'")
        (version, room), = self.sql("SELECT @@version, @@max_connections")
        (_, used), = self.sql("SHOW GLOBAL STATUS LIKE 'Threads_connected'")
        return {"version": version.split("-")[0], "connections": int(used), "max_connections": int(room), "databases": bases, "settings": self.settings(), "restart_needed": os.path.exists(STALE),
                "users": [{"name": u, "databases": sorted(d for n, d in may if n == u)} for u in sorted(users)]}

    @staticmethod
    def pattern(database):
        """In GRANT an underscore stands for any character: a_b would give axb too."""
        return name(database).replace("_", "\\_")

    def create_database(self, database):
        self.sql(f"CREATE DATABASE IF NOT EXISTS `{name(database)}`")

    def delete_database(self, database):
        d = name(database)
        if d in OWN:
            raise ValueError("this database belongs to MariaDB")
        for u, in self.sql(f"SELECT User FROM mysql.db WHERE Host = '%' AND Db IN ('{d}', '{d.replace('_', chr(92) * 2 + '_')}')"):
            self.revoke(u, d)   # else a new database of this name would be theirs
        self.sql(f"DROP DATABASE IF EXISTS `{d}`")

    def create_user(self, user, password_hash, databases=()):
        u, h = name(user), secret(self.engine, password_hash)
        if u == "root":
            raise ValueError("this is the admin")
        self.sql(f"CREATE USER IF NOT EXISTS '{u}'@'%' IDENTIFIED BY PASSWORD '{h}'; ALTER USER '{u}'@'%' IDENTIFIED BY PASSWORD '{h}'")
        for d in databases:
            self.grant(u, d)

    def set_password(self, user, password_hash):
        self.sql(f"ALTER USER '{name(user)}'@'%' IDENTIFIED BY PASSWORD '{secret(self.engine, password_hash)}'")

    def grant(self, user, database):
        u, d = name(user), name(database)
        if d in OWN or not self.sql(f"SELECT 1 FROM information_schema.schemata WHERE schema_name = '{d}'"):
            raise ValueError(f"there is no database {d}")
        self.sql(f"GRANT ALL PRIVILEGES ON `{self.pattern(d)}`.* TO '{u}'@'%'")

    def revoke(self, user, database):
        u, d = name(user), name(database)
        if d in next((x["databases"] for x in self.look()["users"] if x["name"] == u), []):   # else MariaDB says that there is no such grant
            self.sql(f"REVOKE ALL PRIVILEGES ON `{self.pattern(d)}`.* FROM '{u}'@'%'")
        for i, in self.sql(f"SELECT id FROM information_schema.processlist WHERE user = '{u}' AND db = '{d}'"):
            self.sql(f"KILL {int(i)}")   # a connection keeps the rights on the database that it uses

    def delete_user(self, user):
        u = name(user)
        if u == "root":
            raise ValueError("this is the admin")
        self.sql(f"DROP USER IF EXISTS '{u}'@'%'")
        for i, in self.sql(f"SELECT id FROM information_schema.processlist WHERE user = '{u}'"):
            self.sql(f"KILL {int(i)}")

    def reset_admin(self, password_hash):
        h = secret(self.engine, password_hash)
        self.sql(f"ALTER USER 'root'@'%' IDENTIFIED BY PASSWORD '{h}'; ALTER USER 'root'@'localhost' IDENTIFIED VIA unix_socket OR mysql_native_password USING '{h}'")

    position = None   # of the last change that is in a closed log

    def __init__(self, *args):
        super().__init__(*args)
        self.dropped = {}   # the logs that were sent, and are still there

    def logs_on(self):
        version = self.sql("SELECT @@version")[0][0]
        if tuple(int(x) for x in re.findall(r"\d+", version)[:2]) < (10, 8):
            raise RuntimeError(f"MariaDB {version.split('-')[0]} is too old for it: 10.8 is needed")
        if self.grouped():   # its replicas read these logs, so they are there, and stay
            os.makedirs(self.spool(), 0o700, exist_ok=True)
            return write(self.logs_path(), logs_conf(self.engine, self.spool()))
        super().logs_on()
        self.sql("RESET MASTER")   # a restored volume can have the logs of its source

    def logs_off(self):
        remove(self.logs_path())
        shutil.rmtree(self.spool(), ignore_errors=True)
        self.dropped = {}
        if not self.grouped():
            self.restart()

    def closed(self):
        there = [n for n, *_ in self.sql("SHOW BINARY LOGS")][:-1]
        sent = self.dropped or json.loads(read(f"{self.spool()}/sent") or "{}")   # by this program before it was started again
        self.dropped = {n: m for n, m in sent.items() if n in there}
        return [n for n in there if n not in self.dropped or self.dropped[n] != self.mark(n)]

    def log(self, name):
        return self.sql("SELECT @@datadir")[0][0] + name

    def cut(self):
        (until, position), = self.sql("SELECT DATE_FORMAT(UTC_TIMESTAMP() - INTERVAL 1 SECOND, '%Y-%m-%d %H:%i:%s'), @@gtid_binlog_pos")
        if position != self.position:
            self.sql("FLUSH BINARY LOGS")
            self.position = position
        return until, self.closed()

    def drop(self, names):
        """MariaDB deletes them itself, up to the one after the last of these, but those later that it would need after a power loss."""
        self.dropped.update({n: self.mark(n) for n in names})
        if self.grouped():
            write(f"{self.spool()}/sent", json.dumps(self.dropped))
        self.trim(self.keep)

    # ── one of a group: a primary, and replicas that read from it ──

    keep = ()   # up to which change each of the others has them; None: not known

    def grouped(self):
        return os.path.exists(self.member_path())

    def role(self):
        return "frozen" if os.path.exists(self.marker()) else "replica" if "\nread_only = ON" in read(self.member_path()) else "primary"

    def member(self, group, reads):
        """No transaction can change anything on a replica, also not one of the admin, whom read_only does not stop. Only what applies the changes
        of the primary may (init_slave). There is no moment without this: one change of its own, and a replica can never follow again."""
        return (f"[mysqld]\nlog_bin = binlog\nserver_id = {int(replica(group['name'])[-8:], 16) or 1}\nlog_slave_updates = ON\nsync_binlog = 1\nbinlog_format = ROW\n"
                "expire_logs_days = 0\nmax_binlog_size = 64M\ngtid_strict_mode = ON\n" + ("read_only = ON\ntransaction_read_only = ON\ninit_slave = 'SET SESSION tx_read_only = 0'\nskip_slave_start = ON\n" if reads else ""))

    def begin(self, group):
        """In the files of a copy of the primary, before the first start."""
        write(self.member_path(), self.member(group, True))

    def slave(self):
        p = subprocess.run([*CLIENT[self.engine][:-1], "--column-names"], input="SHOW SLAVE STATUS", capture_output=True, text=True, timeout=60)
        if p.returncode:
            raise RuntimeError(reason(p.stderr))
        names, *rows = [line.split("\t") for line in p.stdout.splitlines()] or [[]]
        return dict(zip(names, rows[0])) if rows else {}

    def follow(self, group):
        if self.role() == "primary":
            raise RuntimeError("it was a primary until now, and can have changes that the others do not have")
        host, me, number = address(group["host"]), replica(group["name"]), int(group["port"])
        if self.stopped() and (error := self.starts()):
            raise RuntimeError(f"it does not start as a replica: {error}")
        now = self.slave()
        if (now.get("Master_Host"), now.get("Master_User")) != (host, me):
            fresh = "" if now else "SET GLOBAL gtid_slave_pos = @@gtid_binlog_pos; "   # its own logs say what is in the copy
            self.sql(f"SET SESSION tx_read_only = 0; STOP SLAVE; {fresh}CHANGE MASTER TO MASTER_HOST = '{host}', MASTER_PORT = {number}, MASTER_USER = '{me}', "
                     f"MASTER_PASSWORD = '{own_secret(self.engine)['password']}', MASTER_USE_GTID = slave_pos, MASTER_CONNECT_RETRY = 5, MASTER_HEARTBEAT_PERIOD = 5")
            now = {}
        if "No" in (now.get("Slave_IO_Running", "No"), now.get("Slave_SQL_Running", "No")):
            self.sql("START SLAVE")
        remove(self.marker())

    def standing(self):
        now, (at,) = self.slave(), (self.sql("SELECT @@gtid_slave_pos") or [[""]])[0]
        there, lag = now.get("Slave_IO_Running") == "Yes", now.get("Seconds_Behind_Master", "NULL")
        return {"connected": there, "position": at, "lag": float(lag) if there and lag != "NULL" else None,
                "error": (now.get("Last_SQL_Error") or now.get("Last_IO_Error") or None) if now else None, "lost": now.get("Last_IO_Errno") == "1236"}

    def freeze(self, group):
        """Stop, after the replicas have got every change. If it is started, nothing can be changed in it."""
        if not os.path.exists(self.marker()):
            if self.stopped():
                self.starts()
            try:   # one session: what it locked is locked until the end
                (logs,), = self.sql("SET lock_wait_timeout = 20; FLUSH TABLES WITH READ LOCK; SELECT @@log_bin_basename; SHUTDOWN WAIT FOR ALL SLAVES", timeout=90)
            except Exception as exc:
                if self.stopped():
                    self.starts()
                raise Refused(f"the primary did not stop: {exc}") from None
            self.systemctl("stop")   # waits for it
            last = {}   # where it ended, as it wrote it itself: a change can still have come in when its session was ended. `domain-server-number` on each line
            for domain, server, n in re.findall(r"^(\d+)-(\d+)-(\d+)$", read(f"{logs}.state"), re.M):
                if int(n) >= int(last.get(domain, "0-0-0").split("-")[2]):
                    last[domain] = f"{domain}-{server}-{n}"
            if not last:
                self.starts()
                raise Refused("the primary did not stop properly, so it is not known which change was its last")
            write(self.member_path(), self.member(group, True))
            write(self.marker(), ",".join(last[d] for d in sorted(last, key=int)))
        return read(self.marker())

    def thaw(self, group):
        self.systemctl("stop")
        write(self.member_path(), self.member(group, False))
        remove(self.marker())
        if error := self.starts():
            raise RuntimeError(error)

    def promote(self, after, group):
        if after := after or self.slave().get("Gtid_IO_Pos"):   # without the primary: all that came from it
            if self.sql(f"SELECT MASTER_GTID_WAIT('{gtid(after)}', {CATCH_UP})", timeout=CATCH_UP + 30) != [["0"]]:
                raise Refused("the replica did not get the last changes of the primary")
        self.sql("STOP SLAVE; RESET SLAVE ALL")
        write(self.member_path(), self.member(group, False))
        self.sql("SET GLOBAL read_only = 0; SET GLOBAL tx_read_only = 0")

    def reached(self):
        return self.sql("SELECT @@gtid_binlog_pos")[0][0]

    def serve(self, replicas, group):
        want = {replica(x["name"]): x["hash"] for x in replicas}
        if want and read(self.member_path()) != (conf := self.member(group, False)):
            write(self.member_path(), conf)
            if self.sql("SELECT @@log_bin") != [["1"]]:
                self.restart()
            else:   # it has logs for a point in time
                self.sql("".join(f"SET GLOBAL {k} = {v}; " for k, v in re.findall(r"^(server_id|sync_binlog|expire_logs_days|gtid_strict_mode) = (\w+)$", conf, re.M)))
        users = dict(self.sql(f"SELECT User, JSON_VALUE(Priv, '$.authentication_string') FROM mysql.global_priv WHERE LEFT(User, {len(REPLICA)}) = '{REPLICA}'"))
        for n, h in want.items():
            if h and users.get(n) != h:
                self.sql(f"CREATE OR REPLACE USER '{n}'@'%' IDENTIFIED BY PASSWORD '{secret(self.engine, h)}'; GRANT REPLICATION SLAVE ON *.* TO '{n}'@'%'")
        for n in users.keys() - want.keys():
            self.sql(f"DROP USER '{replica(n)}'@'%'")
            for i, in self.sql(f"SELECT id FROM information_schema.processlist WHERE user = '{n}'"):
                self.sql(f"KILL {int(i)}")
        return {"ready": sorted(want), "lost": []}

    def trim(self, keep):
        """Delete the logs that are in the object store, when they go there, and that the others of the group have, unless these take too much of the disk."""
        self.keep = keep
        logs, last = [(n, int(size)) for n, size, *_ in self.sql("SHOW BINARY LOGS")], None
        much, sending = sum(size for _, size in logs) - self.room_for_logs(), self.logs_are_on()
        for (n, size), (after, _) in zip(logs, logs[1:]):
            if sending and self.dropped.get(n) != self.mark(n):
                break
            if keep and much <= 0:
                start = (self.sql(f"SELECT BINLOG_GTID_POS('{after}', 4)") or [[""]])[0][0]
                if not all(k is not None and covers(k, start) for k in keep):
                    break
            much, last = much - size, after
        if last:   # not those that it would need after a power loss
            self.sql(f"PURGE BINARY LOGS TO '{last}'")

    def starting(self, options):
        subprocess.run(["systemctl", "set-environment", f"MYSQLD_OPTS={options}"], check=True, timeout=30)
        if not self.systemctl("start"):
            raise RuntimeError("MariaDB does not start from the backup: see its log")

    def stopping(self):
        self.systemctl("stop")
        subprocess.run(["systemctl", "unset-environment", "MYSQLD_OPTS"], timeout=30)

    def recover(self, logs, until):
        """Play the logs back into the files of a backup, and stop before the first change at or after `until` (UTC). The backup itself says
        which change was its last. Nobody else can connect meanwhile."""
        numbers = [int(n.split(".")[1]) for n in logs]
        if numbers != list(range(numbers[0], numbers[0] + len(numbers)) if numbers else []):   # that the first goes on where the backup ends, mariadb-binlog sees
            raise RuntimeError("the logs of the backup do not follow each other")
        os.makedirs(self.spool(), 0o700, exist_ok=True)
        self.starting("--log-bin=binlog --server-id=1 --skip-networking --max-allowed-packet=1G")
        try:
            start = self.sql("SELECT @@gtid_binlog_pos")[0]
            start = start[0] if start else ""
            for name, url in logs.items():
                path = f"{self.spool()}/{name}"
                download(url, path)
                start, end = self.play(path, start, until), self.reaches(path, until)
                remove(path)
                if end:
                    break
            self.sql("RESET MASTER")
        finally:
            self.stopping()

    def play(self, path, start, until):
        """`start` again when this log ends before that change, else nothing: the next logs are played from their beginning."""
        read_it = [*BINLOG, "--disable-log-bin", f"--stop-datetime={until}", *([f"--start-position={start}"] if start else []), path]
        with tempfile.TemporaryFile() as said:
            p = subprocess.Popen(read_it, stdout=subprocess.PIPE, stderr=said, env={**os.environ, "TZ": "UTC"})
            c = subprocess.run([*CLIENT[self.engine][:-1], "--binary-mode", "--max-allowed-packet=1G"], stdin=p.stdout, capture_output=True)
            p.stdout.close()
            p.wait()
            said.seek(0)
            wrong = said.read().decode(errors="replace").strip()
        early = bool(start) and "never reached expected GTID" in wrong   # an error for some versions, a warning for others
        if c.returncode or (p.returncode and not early):
            raise RuntimeError(f"a log could not be played back: {(c.stderr.decode(errors='replace').strip() or wrong)[-200:]}")
        return start if early else ""

    @staticmethod
    def reaches(path, until):
        """Whether mariadb-binlog stopped in this log. Then the next is not for it: a change that took long is written late, with its early time."""
        end = calendar.timegm(time.strptime(until, "%Y-%m-%d %H:%M:%S"))
        with opened(path) as f:
            at, size = 4, f.seek(0, 2)
            while at + 19 <= size:
                f.seek(at)
                when, _, _, length = struct.unpack("<IBII", f.read(13))
                if when >= end:
                    return True
                if length < 19:
                    raise RuntimeError("a log is damaged")
                at += length
        return False


ENGINES = {"postgresql": PostgreSQL, "mariadb": MariaDB}
TASKS = {"create_database", "delete_database", "create_user", "delete_user", "set_password", "grant", "revoke", "reset_admin", "configure", "restart"}


class Agent:
    def __init__(self, conf, version):
        self.conf, self.version, self.db = conf, version, ENGINES[conf["engine"]](conf["data"])
        self.busy = threading.Lock()   # the engine is being restarted, or its log closed
        self.refused = None   # why the logs could not be turned on. Not tried again: each time stops the database
        self.size = None   # of the disk, when the file system was made to fill it
        self.done = {}   # id of a task -> what went wrong, or None. Said until CloudX has heard it.
        self.group = None   # what CloudX said last about the group of this database, and what came of it
        self.part = {}
        self.tidy = False

    def ask(self, body, path="/sync"):
        req = urllib.request.Request(self.conf["url"] + path, None if body is None else json.dumps(body).encode(), {
            "Content-Type": "application/json", "X-Database-Agent": self.conf["token"]})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)
        except urllib.error.HTTPError as exc:
            try:
                said = json.load(exc)["detail"]
            except (ValueError, KeyError, TypeError):   # not from CloudX, but from a proxy before it
                raise exc from None
            raise RuntimeError(str(said)) from None

    def disk(self):
        s = os.statvfs(self.conf["data"])
        return {"size": s.f_blocks * s.f_frsize, "used": (s.f_blocks - s.f_bfree) * s.f_frsize}

    def grow(self):
        """The volume can be larger than it was, also after the start of this program: the file system follows, once for every size."""
        if self.conf["data"] == "/" or not os.path.ismount(self.conf["data"]):
            return
        dev = os.stat(self.conf["data"]).st_dev
        where = f"/sys/dev/block/{os.major(dev)}:{os.minor(dev)}"
        with open(where + "/size") as f:
            size = int(f.read())
        if size != self.size:
            p = subprocess.run(["resize2fs", "/dev/" + os.path.basename(os.path.realpath(where))], capture_output=True, text=True, timeout=600)
            print("resize2fs:", *(p.stdout + p.stderr).strip().splitlines()[-1:], flush=True)
            self.size = size

    def repair(self):
        """A volume that was attached after the boot, which nothing else mounts then, and a boot with settings that were not tried before."""
        if self.conf["data"] != "/" and not os.path.ismount(self.conf["data"]):
            subprocess.run(["mount", self.conf["data"]], check=True, capture_output=True, timeout=120)
            print("mounted", self.conf["data"], flush=True)
            self.db.restart()
        elif self.db.failed() and read(self.db.conf()) != read(self.db.conf() + ".good"):
            self.db.restart()

    def step(self):
        """False when there is a newer version of this program, else after how many seconds to ask again."""
        try:
            seen, error = self.db.look(), None
            seen = {k: v[:MOST] if isinstance(v, list) else v for k, v in seen.items()}
        except Exception as exc:   # the database is down: that is what CloudX has to hear
            seen, error = None, str(exc)[:300] if self.db.role() != "frozen" else "it is stopped while another one becomes the primary"
            try:
                self.repair()
            except Exception as why:
                print("repair:", why, flush=True)
        try:
            self.grow()
        except Exception as exc:   # the database works without it
            print("the file system did not grow:", exc, flush=True)
        said = dict(self.done)
        todo = self.ask({"seen": seen, "error": error, "disk": self.disk(), "done": said, "now": time.time(), "member": self.standing(seen)})
        for i in said:
            del self.done[i]
        if todo["version"] != self.version:
            return False
        with self.busy:
            self.member(todo.get("group"), seen)
        for t in todo["tasks"]:
            with self.busy:
                self.done[t["id"]] = self.work(t)
        if seen:
            self.turn(todo.get("logs", False))
        return 0 if todo["tasks"] else 1 if todo.get("soon") else EVERY

    def standing(self, seen):
        """What CloudX has to know of a member of a group."""
        role = self.db.role()
        if not self.group and role == "primary":
            return None
        try:
            now = {} if not seen or role == "frozen" else self.db.standing() if role == "replica" else {"position": self.db.reached()}
        except Exception as exc:
            now = {"error": str(exc)}
        now = {"role": role, "hash": own_secret(self.db.engine)["hash"], **now, **self.part}
        return {**now, "error": now["error"][:300] if now.get("error") else None}

    def member(self, group, seen):
        """The part of this database in its group: the primary, a replica, or stopped while another one becomes the primary. It is said each
        time, so nothing is lost when a message is."""
        if not group:
            if seen and not self.tidy:   # a volume from a backup of a primary: what its replicas needed is of no use here
                self.db.serve([], None)
                self.tidy = True
            self.group, self.part = None, {}
            return
        db, role, turn = self.db, group["role"], group.get("turn")
        if role != (self.group or {}).get("role"):
            print("now", role, group.get("host", ""), flush=True)
        self.group = group
        if self.part.get("refused") and self.part["turn"] == turn:
            return   # not tried again: the others go on without it
        try:
            if role == "frozen":
                self.part = {"turn": turn, "position": db.freeze(group)}
            elif role == "off":
                db.off()
                self.part = {}
            elif role == "replica":
                db.follow(group)
                db.trim(group["keep"])
                self.part = {}
            elif role == "primary":
                db.lead(group)
                self.part = {"turn": turn, **db.serve(group["replicas"], group)}
                db.trim(group["keep"])
        except Refused as exc:
            print("refused:", exc, flush=True)
            self.part = {"turn": turn, "refused": str(exc)[:300]}
        except Exception as exc:   # it is said to CloudX, and tried again
            print("failed:", exc, flush=True)
            self.part = {"error": str(exc)[:300] or type(exc).__name__}

    def work(self, task):
        print(task["kind"], *(str(v) for k, v in task["args"].items() if k != "password_hash"), flush=True)
        try:
            if task["kind"] not in TASKS:
                raise ValueError(f"this agent cannot do {task['kind']}")
            getattr(self.db, task["kind"])(**task["args"])
        except Exception as exc:   # it is said to CloudX, which shows it
            print("failed:", exc, flush=True)
            return str(exc)[:300] or type(exc).__name__
        return None

    def turn(self, on):
        if not on:
            self.refused = None
        if on == self.db.logs_are_on() or self.refused or self.db.role() == "frozen":
            return
        print("the logs are turned", "on" if on else "off", flush=True)
        try:
            with self.busy:
                self.db.logs_on() if on else self.db.logs_off()
        except Exception as exc:
            print("failed:", exc, flush=True)
            if on:
                self.refused = f"the logs cannot be kept: {exc}; disable it and enable it again to try once more"[:300]

    def ship(self):
        """One round of sending the logs. CloudX hears of each before it is deleted here."""
        try:
            if self.refused:
                raise RuntimeError(self.refused)
            with self.busy:
                until, names = self.db.cut()
            while names:
                batch, names = names[:BATCH], names[BATCH:]
                urls = self.ask({"offer": [[n, self.db.mark(n)] for n in batch]}, "/logs")["urls"]
                for n in batch:
                    upload(self.db.log(n), urls[n])
                self.ask({"sent": batch, "until": until}, "/logs")
                self.db.drop(batch)
            self.ask({"until": until}, "/logs")
        except Exception as exc:
            error = str(exc) or type(exc).__name__
            print("the logs were not sent:", error, flush=True)
            if not self.refused:
                error = self.room(error)
            self.ask({"error": error[:300]}, "/logs")

    def room(self, error):
        """Logs that pile up must not stop the database. CloudX sees that there is a gap."""
        disk = self.disk()
        if disk["used"] < FULL * disk["size"] or not (names := self.db.closed()):
            return error
        self.db.drop(names)
        return f"the disk is almost full, so logs that were not sent were deleted: {error}"

    def shipping(self):
        """In a thread of its own: a slow upload does not silence the agent."""
        while True:
            time.sleep(SHIP)
            try:
                if self.refused or self.db.logs_are_on():
                    self.ship()
            except Exception as exc:   # CloudX is away for a moment
                print("logs:", type(exc).__name__, exc, flush=True)


def recover(agent):
    """Once, on a new server, before its database starts: a backup and the logs after it, up to one moment."""
    try:
        plan = agent.ask(None, "/recover")
        print("back to", plan["time"], "UTC with", len(plan["logs"]), "logs", flush=True)
        agent.db.recover(plan["logs"], plan["time"])
    except Exception as exc:
        agent.ask({"error": f"the point in time could not be restored: {exc}"[:300]}, "/failed")
        sys.exit(f"failed: {exc}")


def join(agent):
    """Once, on a new server with a copy of the files of a primary, before its database starts."""
    try:
        agent.db.begin(agent.ask({"hash": own_secret(agent.db.engine)["hash"]}, "/replica"))
    except Exception as exc:
        agent.ask({"error": f"the replica could not be made: {exc}"[:300]}, "/failed")
        sys.exit(f"failed: {exc}")


def fetch(name, path):
    """PostgreSQL asks for a log. 1: there is none, which is how it finds the end. Above 125 it stops, and does not take this for the end."""
    logs = json.loads(read(f"{RECOVER}/logs.json"))
    if name not in logs:
        return 1
    try:
        download(logs[name], path)
    except Exception as exc:
        print(exc, flush=True)
        return 200
    with open(f"{RECOVER}/{name}", "w"):
        return 0


def main():
    if sys.argv[1:2] == ["fetch"]:
        sys.exit(fetch(*sys.argv[2:4]))
    with open(__file__, "rb") as f:
        version = hashlib.sha256(f.read()).hexdigest()
    with open(CONF) as f:
        agent = Agent(json.load(f), version)
    if sys.argv[1:2] == ["recover"]:
        return recover(agent)
    if sys.argv[1:2] == ["replica"]:
        return join(agent)
    threading.Thread(target=agent.shipping, daemon=True).start()
    while True:
        more = EVERY
        try:
            more = agent.step()
        except Exception as exc:   # CloudX is away for a moment
            print(type(exc).__name__, exc, flush=True)
        if more is False:
            sys.exit("a newer version is there")
        time.sleep(more)


if __name__ == "__main__":
    main()
