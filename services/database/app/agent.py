"""Runs as root on the server of a CloudX database instance. database-api hands it out, and a new version by itself.

CloudX has no way into the network of a project, so this program says every few seconds how the database is, and asks what there is to
do. It has the standard library only, and is not imported by the service. No password reaches it: a user comes with the hash that the
engine keeps."""
import glob
import hashlib
import json
import os
import re
import subprocess
import sys
import time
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


class Engine:
    engine = ""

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


ENGINES = {"postgresql": PostgreSQL, "mariadb": MariaDB}
TASKS = {"create_database", "delete_database", "create_user", "delete_user", "set_password", "grant", "revoke", "reset_admin", "configure", "restart"}


class Agent:
    def __init__(self, conf, version):
        self.conf, self.version, self.db = conf, version, ENGINES[conf["engine"]]()
        self.size = None   # of the disk, when the file system was made to fill it
        self.done = {}   # id of a task -> what went wrong, or None. Said until CloudX has heard it.

    def ask(self, body):
        req = urllib.request.Request(self.conf["url"] + "/sync", json.dumps(body).encode(), {
            "Content-Type": "application/json", "X-Database-Agent": self.conf["token"]})
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)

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
        todo = self.ask({"seen": seen, "error": error, "disk": self.disk(), "done": said})
        for i in said:
            del self.done[i]
        if todo["version"] != self.version:
            return False
        for t in todo["tasks"]:
            self.done[t["id"]] = self.work(t)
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


def main():
    with open(__file__, "rb") as f:
        version = hashlib.sha256(f.read()).hexdigest()
    with open(CONF) as f:
        agent = Agent(json.load(f), version)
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
