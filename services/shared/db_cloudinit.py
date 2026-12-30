"""cloud-config for a database VM. Every substituted value is validated first; nothing user-typed is interpolated raw."""
import base64
import hashlib
import hmac
import json
import os
import re

from shared.db_validate import check_cidr, check_engine, check_password

PORTS = {"postgresql": 5432, "mariadb": 3306}
READY = {"postgresql": "ready to accept connections", "mariadb": "ready for connections"}
_URL = re.compile(r"\Ahttps?://[A-Za-z0-9.:-]+(/[A-Za-z0-9._/-]*)?\Z")
_TOKEN = re.compile(r"\A[A-Za-z0-9_-]{1,64}\Z")
_NFS = re.compile(r"\A[0-9.]+:/[A-Za-z0-9._/-]+\Z")

# An image of scripts/build-db-image.sh has the packages of both engines, and neither is running. What it was made with is the same on every
# server, so the key of its certificate is made again.
_PACKAGES = """
if ! dpkg -s {pkgs} >/dev/null 2>&1; then
  export DEBIAN_FRONTEND=noninteractive
  for i in 1 2 3 4 5; do
    apt-get -q update && apt-get -q -y -o DPkg::Lock::Timeout=300 install {pkgs} && break; sleep 10
  done
  dpkg -s {pkgs} >/dev/null
elif [ -e /etc/cloudx-db-image ] && command -v make-ssl-cert >/dev/null; then
  make-ssl-cert generate-default-snakeoil --force-overwrite
fi
systemctl enable {service}
"""
_DATA = """
DATA=/srv/dbdata
mkdir -p $DATA
{mount}
"""
_MOUNT = {
    "block": """DEV=
for i in $(seq 1 120); do
  DEV=$(lsblk -dnpo NAME,TYPE | while read d t; do [ "$t" = disk ] && [ -z "$(lsblk -no MOUNTPOINT "$d" | tr -d "[:space:]")" ] && echo "$d"; done | tail -1)
  [ -n "$DEV" ] && break; sleep 5
done
[ -n "$DEV" ] || {{ echo "no data disk"; exit 1; }}
blkid "$DEV" >/dev/null 2>&1 || mkfs.ext4 -q "$DEV"
echo "UUID=$(blkid -s UUID -o value "$DEV") $DATA ext4 defaults,nofail 0 2" >> /etc/fstab
mount $DATA
for s in postgresql@ mariadb; do   # with nofail nothing else waits for the disk
  mkdir -p /etc/systemd/system/$s.service.d; printf "[Unit]\\nRequiresMountsFor=$DATA\\n" > /etc/systemd/system/$s.service.d/cloudx.conf
done
systemctl daemon-reload""",
    "file": """for i in $(seq 1 60); do mount -t nfs4 {nfs} $DATA && break; sleep 10; done
mountpoint -q $DATA || {{ echo "nfs mount failed"; exit 1; }}
echo "{nfs} $DATA nfs4 defaults,_netdev 0 0" >> /etc/fstab""",
}

_PG = """systemctl stop postgresql
V=$(ls /usr/lib/postgresql | sort -V | tail -1)
{move}
PGC=/etc/postgresql/$V/main
sed -i "s/^#\\?listen_addresses.*/listen_addresses = '*'/" $PGC/postgresql.conf
echo "host all all {cidr} scram-sha-256" >> $PGC/pg_hba.conf
{recover}systemctl start postgresql
{admin}"""
_PG_ADMIN = """runuser -u postgres -- psql -c "ALTER USER postgres PASSWORD '{secret}'"
"""
_PG_MOVE = """pg_dropcluster --stop $V main
chown postgres:postgres $DATA || true
runuser -u postgres -- mkdir -p $DATA/pgdata
runuser -u postgres -- chmod 700 $DATA/pgdata
pg_createcluster $V main -d $DATA/pgdata"""

_MY = """systemctl stop mariadb
{move}
cat > /etc/mysql/mariadb.conf.d/99-cloudx.cnf <<CNF
[mysqld]
bind-address = 0.0.0.0
skip-name-resolve
CNF
{recover}systemctl start mariadb
{admin}"""
_MY_ADMIN = """mariadb -e "ALTER USER 'root'@'localhost' IDENTIFIED VIA unix_socket OR mysql_native_password USING '{secret}'; CREATE USER IF NOT EXISTS 'root'@'%' IDENTIFIED BY PASSWORD '{secret}'; ALTER USER 'root'@'%' IDENTIFIED BY PASSWORD '{secret}'; GRANT ALL ON *.* TO 'root'@'%' WITH GRANT OPTION; FLUSH PRIVILEGES"
"""
_MY_MOVE = """echo "alias /var/lib/mysql/ -> $DATA/mysql/," >> /etc/apparmor.d/tunables/alias
systemctl reload apparmor || true
chown mysql:mysql $DATA || true
runuser -u mysql -- mkdir -p $DATA/mysql
runuser -u mysql -- mysql_install_db --datadir=$DATA/mysql --skip-test-db --auth-root-authentication-method=normal >/dev/null
sed -i "s|^datadir.*|datadir = $DATA/mysql|" /etc/mysql/mariadb.conf.d/50-server.cnf
grep -q "^datadir" /etc/mysql/mariadb.conf.d/50-server.cnf || echo -e "[mysqld]\\ndatadir = $DATA/mysql" > /etc/mysql/mariadb.conf.d/60-cloudx-data.cnf"""

# Restore: the data directory already holds a database from the backup, so point the engine at it (no initdb/install_db).
_PG_RESTORE = """sed -i "s|^#\\?data_directory.*|data_directory = '$DATA/pgdata'|" /etc/postgresql/$V/main/postgresql.conf
chown -R postgres:postgres $DATA/pgdata
chmod 700 $DATA/pgdata"""
_MY_COPY = """echo "alias /var/lib/mysql/ -> $DATA/mysql/," >> /etc/apparmor.d/tunables/alias
systemctl reload apparmor || true
sed -i "s|^datadir.*|datadir = $DATA/mysql|" /etc/mysql/mariadb.conf.d/50-server.cnf
grep -q "^datadir" /etc/mysql/mariadb.conf.d/50-server.cnf || echo -e "[mysqld]\\ndatadir = $DATA/mysql" > /etc/mysql/mariadb.conf.d/60-cloudx-data.cnf"""
_MY_RESTORE = _MY_COPY + """
# the backup's root@localhost has the old password and no socket login: reset it with grants off, no network. A source that kept its logs
# needs them for its own recovery, and what is changed here is not to be in them.
reset_root() {{
  systemctl set-environment MYSQLD_OPTS="--skip-grant-tables --skip-networking $([ -e $DATA/mysql/binlog.index ] && echo "--log-bin=binlog --server-id=1")"
  systemctl start mariadb
  mariadb -e "SET sql_log_bin = 0; FLUSH PRIVILEGES; ALTER USER 'root'@'localhost' IDENTIFIED VIA unix_socket OR mysql_native_password USING '{secret}'"
  systemctl stop mariadb
  systemctl unset-environment MYSQLD_OPTS
}}
reset_root"""
# The logs after the backup, up to one moment: the agent program does it, before anybody can connect.
_RECOVER = """curl -fsS --max-time 30 --retry 5 --retry-all-errors -K /etc/cloudx-db-agent.curl -o /usr/local/lib/cloudx-db-agent.py
python3 -I /usr/local/lib/cloudx-db-agent.py recover
"""
# A replica: the copy is told where its primary is before it starts. The admin and all others are those of the primary.
_REPLICA = _RECOVER.replace("recover", "replica")

# The user data can be read by the whole project, so it has a token that works once: the server makes the one that stays, and gives CloudX its hash.
_JOIN = """umask 077
T=$(openssl rand -hex 32)
H=$(printf %s "$T" | sha256sum | cut -d" " -f1)
JOINED=
for i in $(seq 1 60); do
  curl -fsS --max-time 30 -X POST -H 'X-Ready-Token: {token}' -H 'Content-Type: application/json' -d '{{"hash": "'$H'"}}' '{url}/join' && JOINED=1 && break; sleep 10
done
[ -n "$JOINED" ] || {{ echo "CloudX did not take the agent"; exit 1; }}
echo '{conf}, "token": "'$T'"}}' > /etc/cloudx-db-agent.json
printf 'header = "X-Database-Agent: %s"\\nurl = "{url}/agent"\\n' "$T" > /etc/cloudx-db-agent.curl
umask 022
"""
_AGENT = """cat > /etc/systemd/system/cloudx-db-agent.service <<'UNIT'
[Unit]
Description=CloudX agent of this database
After=network-online.target postgresql.service mariadb.service
Wants=network-online.target
StartLimitIntervalSec=0

[Service]
ExecStartPre=/usr/bin/curl -sf --max-time 30 -K /etc/cloudx-db-agent.curl -o /usr/local/lib/cloudx-db-agent.py
ExecStart=/usr/bin/python3 -I /usr/local/lib/cloudx-db-agent.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable --now cloudx-db-agent
"""

def verifier(engine: str, password: str) -> str:
    """What the engine stores to check a password. It is given this and never the password: whoever may read a server or a container of the
    project can read its user data or its environment. It does not log in by itself."""
    check_password(password)
    if engine == "mariadb":   # mysql_native_password, the one that both the image and every client take
        return "*" + hashlib.sha1(hashlib.sha1(password.encode()).digest()).hexdigest().upper()
    salt = os.urandom(16)
    salted = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 4096)
    stored, server = hashlib.sha256(hmac.digest(salted, b"Client Key", "sha256")).digest(), hmac.digest(salted, b"Server Key", "sha256")
    salt, stored, server = (base64.b64encode(x).decode() for x in (salt, stored, server))
    return f"SCRAM-SHA-256$4096:{salt}${stored}:{server}"

def render(engine: str, storage: str, password: str | None, agent_url: str, token: str, *, cidr: str,
           nfs: str | None = None, restore: bool = False, recover: bool = False, replica: bool = False) -> str:
    check_engine(engine)
    secret = "" if replica else verifier(engine, password).replace("$", "\\$")   # inside double quotes of the shell
    cidr = check_cidr(cidr)
    if storage not in ("local", "block", "file"):
        raise ValueError("storage must be local, block or file")
    if not _URL.match(agent_url) or not _TOKEN.match(token):
        raise ValueError("invalid callback url or token")
    if storage == "file" and not (nfs and _NFS.match(nfs)):
        raise ValueError("file storage needs a valid nfs target host:/path")
    pkg = "postgresql" if engine == "postgresql" else "mariadb-server"
    pkgs = [pkg] + (["nfs-common"] if storage == "file" else [])
    local = storage == "local"
    body = _PACKAGES.format(pkgs=" ".join(pkgs + ["curl", "openssl"]), service="postgresql" if engine == "postgresql" else "mariadb")
    body += "" if local else _DATA.format(mount=_MOUNT[storage].format(nfs=nfs))
    body += _JOIN.format(token=token, url=agent_url, conf=json.dumps({"url": agent_url, "engine": engine, "data": "/" if local else "/srv/dbdata"})[:-1])
    if engine == "postgresql":
        move = "" if local else (_PG_RESTORE if restore else _PG_MOVE)
        body += _PG.format(move=move, cidr=cidr, recover=_REPLICA if replica else _RECOVER if recover else "", admin="" if replica else _PG_ADMIN.format(secret=secret))
    else:
        move = "" if local else _MY_COPY.format() if replica else (_MY_RESTORE.format(secret=secret) if restore else _MY_MOVE)
        body += _MY.format(move=move, recover=_REPLICA if replica else _RECOVER + "reset_root   # the logs can have changed it\n" if recover else "",
                           admin="" if replica else _MY_ADMIN.format(secret=secret))
    body += _AGENT
    script = "#!/bin/bash\nset -eu\nexec > >(tee -a /var/log/cloudx-db-setup.log >/dev/console) 2>&1\ntrap 'echo \"cloudx-db-setup FAILED at line $LINENO\"' ERR\n" + body
    ind = "\n".join("      " + ln if ln else "" for ln in script.splitlines())
    return (
        "#cloud-config\n"
        "write_files:\n"
        "  - path: /usr/local/sbin/cloudx-db-setup.sh\n"
        "    permissions: '0700'\n"
        "    content: |\n" + ind + "\n"
        "runcmd:\n"
        "  - [bash, /usr/local/sbin/cloudx-db-setup.sh]\n"
    )