"""Runs as root on the server of a CloudX database instance. database-api hands it out, and a new version by itself.

CloudX has no way into the network of a project, so this program says every few seconds how the database is, and asks what there is to
do. It has the standard library only, and is not imported by the service. No password reaches it: a user comes with the hash that the
engine keeps."""
import calendar
import glob
import gzip
import hashlib
import json
import os
import re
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


def sql(engine, text, database=None):
    p = subprocess.run([*CLIENT[engine], database or FIRST[engine]], input=text, capture_output=True, text=True, timeout=60)
    if p.returncode:
        raise RuntimeError((p.stderr.strip().splitlines() or ["the client failed"])[0][:300])
    return [line.split("|" if engine == "postgresql" else "\t") for line in p.stdout.splitlines() if line]


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".new", "w") as f:
        f.write(text)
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


def opened(path):
    return open(path, "rb")


def remove(path):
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

    def sql(self, text, database=None):
        return sql(self.engine, text, database)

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
        if os.path.exists(STALE):
            os.remove(STALE)


def name(text):
    """The API checks names too. They go into SQL here, so this does not depend on it."""
    if not isinstance(text, str) or not NAME.fullmatch(text):
        raise ValueError("invalid name")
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
        users = [u for u, in self.sql("SELECT rolname FROM pg_roles WHERE rolcanlogin AND NOT rolsuper")]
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
        users = [u for u, in self.sql("SELECT User FROM mysql.global_priv WHERE Host = '%' AND User NOT IN ('root', '')")]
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
        super().logs_on()
        self.sql("RESET MASTER")   # a restored volume can have the logs of its source

    def logs_off(self):
        if os.path.exists(self.logs_path()):
            os.remove(self.logs_path())
        shutil.rmtree(self.spool(), ignore_errors=True)
        self.restart()

    def closed(self):
        there = [n for n, *_ in self.sql("SHOW BINARY LOGS")][:-1]
        self.dropped = {n: m for n, m in self.dropped.items() if n in there}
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
        there = [n for n, *_ in self.sql("SHOW BINARY LOGS")]
        self.sql(f"PURGE BINARY LOGS TO '{there[there.index(names[-1]) + 1]}'")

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
        """False when there is a newer version of this program, None when there may be more to do."""
        try:
            seen, error = self.db.look(), None
            seen = {k: v[:MOST] if isinstance(v, list) else v for k, v in seen.items()}
        except Exception as exc:   # the database is down: that is what CloudX has to hear
            seen, error = None, str(exc)[:300]
            try:
                self.repair()
            except Exception as why:
                print("repair:", why, flush=True)
        try:
            self.grow()
        except Exception as exc:   # the database works without it
            print("the file system did not grow:", exc, flush=True)
        said = dict(self.done)
        todo = self.ask({"seen": seen, "error": error, "disk": self.disk(), "done": said, "now": time.time()})
        for i in said:
            del self.done[i]
        if todo["version"] != self.version:
            return False
        for t in todo["tasks"]:
            with self.busy:
                self.done[t["id"]] = self.work(t)
        if seen:
            self.turn(todo.get("logs", False))
        return None if todo["tasks"] else True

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
        if on == self.db.logs_are_on() or self.refused:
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
    threading.Thread(target=agent.shipping, daemon=True).start()
    while True:
        more = True
        try:
            more = agent.step()
        except Exception as exc:   # CloudX is away for a moment
            print(type(exc).__name__, exc, flush=True)
        if more is False:
            sys.exit("a newer version is there")
        if more:
            time.sleep(EVERY)


if __name__ == "__main__":
    main()
