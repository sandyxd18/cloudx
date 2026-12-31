"""`cloudx-manage ha render`: the HA data tier and entry point of three controllers, written from one inventory.

It only writes files into the output directory (docs/tutorials/ha-control-plane.md section 3 says where they go). It runs nothing and
changes nothing on any node.
"""
import ipaddress
import json
import os
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

# unit -> (service directory, port, workers, frontend); a test holds this equal to packaging/manifest.toml
APIS: dict[str, tuple[str, int, int, str]] = {
    "auth-api": ("auth", 8005, 2, "nginx"),
    "billing-api": ("billing", 8011, 2, "nginx"),
    "block-store-api": ("block_store", 8004, 2, "nginx"),
    "compute-api": ("compute", 8003, 4, "nginx"),
    "container-api": ("container", 8018, 2, "nginx"),
    "dashboard": ("dashboard", 8080, 1, "direct"),
    "database-api": ("database", 8019, 2, "nginx"),
    "dns-api": ("dns", 8016, 2, "nginx"),
    "event-api": ("event", 8012, 2, "nginx"),
    "file-store-api": ("file_store", 8017, 2, "nginx"),
    "ha-api": ("ha", 8020, 1, "nginx"),
    "image-api": ("image", 8002, 2, "nginx"),
    "k8s-engine-api": ("k8s_engine", 8015, 2, "nginx"),
    "key-manager-api": ("key_manager", 8014, 2, "nginx"),
    "load-balancer-api": ("load_balancer", 8008, 2, "nginx"),
    "messaging-api": ("messaging", 8022, 2, "nginx"),
    "metadata-api": ("metadata", 8775, 2, "direct"),
    "networking-api": ("networking", 8001, 4, "nginx"),
    "object-store-api": ("object_store", 8007, 2, "direct"),
    "orchestration-api": ("orchestration", 8013, 2, "nginx"),
    "placement-api": ("placement", 8006, 2, "nginx"),
    "reservation-api": ("reservation", 8023, 2, "nginx"),
    "telemetry-api": ("telemetry", 8010, 2, "nginx"),
}
DEFAULT_APIS = ("auth-api", "block-store-api", "compute-api", "dashboard", "ha-api", "image-api", "key-manager-api",
                "metadata-api", "networking-api", "placement-api", "telemetry-api")   # tutorial section 3.4
SECRET_KEYS = ("replication_password", "superuser_password")

_HOST = re.compile(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?")
_INTERFACE = re.compile(r"[A-Za-z0-9_.-]{1,15}")
_TOP = {"vip", "prefix", "interface", "router_id", "clients", "apis", "dns", "controller"}
_DNS = {"public", "resolver", "router_id", "domain"}
_DOMAIN = re.compile(r"[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?")
_NODE = {"name", "address", "cluster_address", "cluster_host"}


@dataclass(frozen=True)
class Controller:
    name: str
    address: str           # management: clients, HAProxy backends, VRRP
    cluster_address: str   # controller to controller: etcd, Patroni, RabbitMQ, OVN raft
    cluster_host: str      # the name of that address (the RabbitMQ node name)


@dataclass(frozen=True)
class DnsAddress:
    """An address of a name server that moves between the controllers."""
    name: str        # of its VRRP instance
    role: str        # auth or resolver
    address: str
    router_id: int


@dataclass(frozen=True)
class Inventory:
    vip: str
    prefix: int
    interface: str
    router_id: int
    clients: tuple[str, ...]
    apis: tuple[str, ...]
    controllers: tuple[Controller, ...]
    dns: tuple[DnsAddress, ...] = ()
    dns_domain: str = ""


def _only(table: dict, known: set[str], where: str) -> None:
    unknown = sorted(set(table) - known)
    if unknown:
        raise ValueError(f"{where}: unknown key {', '.join(unknown)}")


def _get(table: dict, key: str, where: str):
    if key not in table:
        raise ValueError(f"{where}: {key} is missing")
    return table[key]


def _address(value, key: str) -> str:
    try:
        address = ipaddress.ip_address(value if isinstance(value, str) else "")
    except ValueError:
        raise ValueError(f"{key}: {value!r} is not an IP address") from None
    if address.version != 4:
        raise ValueError(f"{key}: only IPv4 is supported, not {value}")
    return str(address)


def _match(value, pattern: re.Pattern, key: str) -> str:
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise ValueError(f"{key}: {value!r} is not a valid {key.rsplit('.', 1)[-1]}")
    return value


def _number(value, low: int, high: int, key: str) -> int:
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"{key}: expected a number from {low} to {high}, not {value!r}")
    return value


def _controller(table: dict) -> Controller:
    _only(table, _NODE, "[[controller]]")
    name = _match(_get(table, "name", "[[controller]]"), _HOST, "controller.name")
    address = _address(_get(table, "address", name), f"{name}.address")
    cluster = _address(table.get("cluster_address", address), f"{name}.cluster_address")
    host = _match(table.get("cluster_host", name if cluster == address else f"{name}-c"), _HOST, "controller.cluster_host")
    return Controller(name, address, cluster, host)


def _unique(values: list[str], what: str) -> None:
    for value in values:
        if values.count(value) > 1:
            raise ValueError(f"{what} {value} appears twice")


def _toml(path: Path) -> dict:
    with open(path, "rb") as fh:
        try:
            return tomllib.load(fh)
        except tomllib.TOMLDecodeError as exc:
            raise ValueError(f"{path}: {exc}") from None


def _dns(table: dict, taken: set[str], vip_router: int) -> tuple[DnsAddress, ...]:
    _only(table, _DNS, "[dns]")
    public = _get(table, "public", "[dns]")
    if not isinstance(public, list) or not 1 <= len(public) <= 9:
        raise ValueError("dns.public: a list of one to nine addresses is needed")
    rows = [(f"DNS_NS{i}", "auth", _address(a, "dns.public")) for i, a in enumerate(public, 1)]
    if "resolver" in table:
        rows.append(("DNS_RESOLVER", "resolver", _address(table["resolver"], "dns.resolver")))
    _unique([a for _, _, a in rows], "dns address")
    for _, _, a in rows:
        if a in taken:
            raise ValueError(f"dns address {a} is already the vip or a controller's address")
    first = _number(_get(table, "router_id", "[dns]"), 1, 256 - len(rows), "dns.router_id")
    if first <= vip_router < first + len(rows):
        raise ValueError(f"dns.router_id: {first} to {first + len(rows) - 1} are used, one for each address, and {vip_router} is that of the vip")
    return tuple(DnsAddress(name, role, a, first + i) for i, (name, role, a) in enumerate(rows))


def load_inventory(path: Path) -> Inventory:
    data = _toml(path)
    _only(data, _TOP, "inventory")
    tables = data.get("controller", [])
    if len(tables) != 3:
        raise ValueError(f"the inventory needs exactly three [[controller]] tables, not {len(tables)}")
    controllers = tuple(_controller(t) for t in tables)
    _unique([c.name for c in controllers], "name")
    _unique([c.address for c in controllers], "address")
    _unique([c.cluster_address for c in controllers], "cluster_address")
    _unique([c.cluster_host for c in controllers], "cluster_host")
    vip = _address(_get(data, "vip", "inventory"), "vip")
    own = {a for c in controllers for a in (c.address, c.cluster_address)}
    if vip in own:
        raise ValueError(f"vip {vip} is already a controller's address")
    apis = tuple(data.get("apis", DEFAULT_APIS))
    unknown = [a for a in apis if a not in APIS]
    if unknown or not apis:
        raise ValueError(f"apis: unknown unit {', '.join(map(str, unknown))}" if unknown else "apis: the list is empty")
    _unique(list(apis), "api")
    router_id = _number(_get(data, "router_id", "inventory"), 1, 255, "router_id")
    dns = data.get("dns")
    return Inventory(
        vip=vip,
        prefix=_number(_get(data, "prefix", "inventory"), 1, 32, "prefix"),
        interface=_match(_get(data, "interface", "inventory"), _INTERFACE, "interface"),
        router_id=router_id,
        clients=tuple(_address(a, "clients") for a in data.get("clients", [])),
        apis=apis,
        controllers=controllers,
        dns=() if dns is None else _dns(dns, own | {vip}, router_id),
        dns_domain="" if dns is None else _match(dns.get("domain", "cloud.lab"), _DOMAIN, "dns.domain"),
    )


def load_secrets(path: Path) -> dict[str, str]:
    data = _toml(path)
    _only(data, set(SECRET_KEYS), "secrets")
    for key in SECRET_KEYS:
        value = data.get(key)
        if not isinstance(value, str) or not value or not value.isprintable():
            raise ValueError(f"secrets: {key} must be a non-empty single line")
    return {key: data[key] for key in SECRET_KEYS}


Files = dict[str, tuple[str, int]]   # "ctl01/etc/..." -> (text, mode)

_HEAD = "# Written by `cloudx-manage ha render`; edit the inventory and render again rather than this file.\n"

_ADVANCED = """%% Written by `cloudx-manage ha render`. Keepalive and a 30 s TCP user timeout on the broker's sockets
%% (docs/tutorials/ha-control-plane.md section 3.2).
[
  {rabbit, [
    {tcp_listen_options, [
      {backlog, 128},
      {nodelay, true},
      {linger, {true, 0}},
      {exit_on_close, false},
      {keepalive, true},
      {raw, 6, 18, <<30000:32/native>>}
    ]}
  ]}
].
"""


def _joined(inv: Inventory, form: str) -> str:
    return ",".join(form.format(c=c) for c in inv.controllers)


def _etcd(inv: Inventory, node: Controller) -> str:
    ip = node.cluster_address
    return _HEAD + "\n".join([
        f'ETCD_NAME="{node.name}"',
        'ETCD_DATA_DIR="/var/lib/etcd/cloudx-ha"',
        f'ETCD_LISTEN_PEER_URLS="http://{ip}:2380"',
        f'ETCD_LISTEN_CLIENT_URLS="http://{ip}:2379,http://127.0.0.1:2379"',
        f'ETCD_INITIAL_ADVERTISE_PEER_URLS="http://{ip}:2380"',
        f'ETCD_ADVERTISE_CLIENT_URLS="http://{ip}:2379"',
        f'ETCD_INITIAL_CLUSTER="{_joined(inv, "{c.name}=http://{c.cluster_address}:2380")}"',
        'ETCD_INITIAL_CLUSTER_STATE="new"',
        'ETCD_INITIAL_CLUSTER_TOKEN="cloudx-ha"']) + "\n"


def _patroni(inv: Inventory, node: Controller, secrets: dict[str, str]) -> str:
    ip = node.cluster_address
    # a JSON string is a valid double-quoted YAML scalar, whatever characters the password has
    replication, superuser = (json.dumps(secrets[k], ensure_ascii=False) for k in SECRET_KEYS)
    hba = ["local all all peer", "host all all 127.0.0.1/32 scram-sha-256",
           *[f"host replication replicator {c.cluster_address}/32 scram-sha-256" for c in inv.controllers],
           *[f"host all all {c.cluster_address}/32 scram-sha-256" for c in inv.controllers]]
    rules = "".join(f"    - {rule}\n" for rule in hba)
    return _HEAD + f"""scope: cloudx
name: {node.name}
restapi: {{listen: {ip}:{PATRONI}, connect_address: {ip}:{PATRONI}}}
etcd3: {{hosts: "{_joined(inv, "{c.cluster_address}:2379")}"}}
bootstrap:
  dcs:
    ttl: 30
    loop_wait: 10
    retry_timeout: 10
    maximum_lag_on_failover: 1048576
    postgresql:
      use_pg_rewind: true
      parameters: {{max_connections: 500, shared_buffers: 256MB, wal_level: replica, hot_standby: "on", wal_keep_size: 512MB, max_wal_senders: 10, max_replication_slots: 10}}
  initdb: [{{encoding: UTF8}}, data-checksums]
  pg_hba:
{rules}postgresql:
  listen: {ip}:5432
  connect_address: {ip}:5432
  data_dir: /var/lib/postgresql/16/cloudx
  bin_dir: /usr/lib/postgresql/16/bin
  authentication:
    replication: {{username: replicator, password: {replication}}}
    superuser: {{username: postgres, password: {superuser}}}
  parameters: {{unix_socket_directories: /var/run/postgresql}}
"""


def _ovn(inv: Inventory, node: Controller) -> str:
    options = []
    for db in ("nb", "sb"):
        options += [f"--db-{db}-addr={node.address}", f"--db-{db}-create-insecure-remote=yes",
                    f"--db-{db}-cluster-local-addr={node.cluster_address}"]
    options += [f"--ovn-northd-nb-db={_joined(inv, 'tcp:{c.address}:6641')}",
                f"--ovn-northd-sb-db={_joined(inv, 'tcp:{c.address}:6642')}"]
    first = inv.controllers[0]
    if node != first:   # the first node creates the raft clusters, the others join through it
        options += [f"--db-{db}-cluster-remote-addr={first.cluster_address}" for db in ("nb", "sb")]
    return _HEAD + f'OVN_CTL_OPTS="{" ".join(options)}"\n'


def _data_tier(inv: Inventory, node: Controller, secrets: dict[str, str]) -> Files:
    return {
        "etc/default/etcd": (_etcd(inv, node), 0o644),
        "etc/patroni/config.yml": (_patroni(inv, node, secrets), 0o600),
        "etc/rabbitmq/rabbitmq-env.conf": (_HEAD + f"NODENAME=rabbit@{node.cluster_host}\n", 0o644),
        "etc/rabbitmq/rabbitmq.conf": (_HEAD + f"listeners.tcp.1 = {node.cluster_address}:5672\n"
                                       "cluster_partition_handling = pause_minority\n", 0o644),
        "etc/rabbitmq/advanced.config": (_ADVANCED, 0o644),
        "etc/default/ovn-central": (_ovn(inv, node), 0o644),
        "etc/sysctl.d/60-nonlocal-bind.conf": (_HEAD + "net.ipv4.ip_nonlocal_bind=1\n", 0o644),
        "etc/sysctl.d/90-cloudx-keepalive.conf": (_HEAD + "net.ipv4.tcp_keepalive_time = 30\nnet.ipv4.tcp_keepalive_intvl = 10\n"
                                                  "net.ipv4.tcp_keepalive_probes = 3\n", 0o644),
    }


_HAPROXY_BASE = """global
    log /dev/log local0
    maxconn 4096
    user haproxy
    group haproxy
    daemon

# TCP and long timeouts: Ubuntu's stock defaults (HTTP, 50 s) break idle database and AMQP connections.
defaults
    log global
    mode tcp
    option tcplog
    timeout connect 5s
    timeout client 30m
    timeout server 30m
    timeout check 5s
"""

_WRAPPER = """#!/opt/cloudx/venv/bin/python
\"\"\"shared.launcher.run_api for a 'direct' service, bound to one address so HAProxy can own the same port on the VIP.
Usage: cloudx-bind-direct NAME APP_DIR PORT WORKERS ADDRESS. Written by `cloudx-manage ha render`.\"\"\"
import os
import sys
from pathlib import Path

from shared.config import load_service_config
from shared.launcher import gunicorn_argv, resolve_workers, tls_for

name, app_dir, port, workers, address = sys.argv[1:6]
workers = resolve_workers(name, int(workers), load_service_config(name))
gunicorn = str(Path(sys.executable).parent / "gunicorn")
os.execv(gunicorn, [gunicorn, *gunicorn_argv(app_dir, f"{address}:{port}", workers, "direct", tls_for(name, "direct"))])
"""


def _servers(inv: Inventory, port: int, check: str = "check", cluster: bool = False) -> list[str]:
    return [f"server {c.name} {c.cluster_address if cluster else c.address}:{port} {check}" for c in inv.controllers]


def _listen(name: str, body: list[str]) -> str:
    return f"listen {name}\n" + "".join(f"    {line}\n" for line in body)


def _haproxy(inv: Inventory) -> str:
    allowed = " ".join([*[c.address for c in inv.controllers], *inv.clients, inv.vip])
    postgres = _listen("postgres", [
        f"bind {inv.vip}:5432 tcp-ut 30s",   # with the two keepalive lines: the sessions of a node that lost power do not use up max_connections
        f"acl allowed src {allowed}",   # the database user is a superuser and pg_hba sees every client as a controller
        "tcp-request connection reject if !allowed",
        "option clitcpka",
        "option srvtcpka",
        "option httpchk GET /primary",
        "http-check expect status 200",
        "default-server inter 3s fall 3 rise 2 on-marked-down shutdown-sessions",
        *_servers(inv, 5432, f"check port {PATRONI}", cluster=True)])
    rabbitmq = _listen("rabbitmq", [
        f"bind {inv.vip}:5672 tcp-ut 30s",   # the same three lines, for a compute node that lost power
        "option tcp-check",
        "option clitcpka",
        "option srvtcpka",
        "default-server inter 3s fall 3 rise 2",
        *_servers(inv, 5672, cluster=True)])
    return _HEAD + _HAPROXY_BASE + "\n" + postgres + "\n" + rabbitmq


PATRONI = 8008   # its REST API, on the cluster address of every controller


def _node_port(inv: Inventory, port: int) -> int:
    """Where nginx of a controller listens for an API. Patroni has 8008 when controllers have one address for everything: load-balancer-api
    then moves to 18008 on the nodes. On the VIP it stays 8008."""
    return port + 10000 if port == PATRONI and any(c.address == c.cluster_address for c in inv.controllers) else port


def _api_listeners(inv: Inventory) -> str:
    blocks = []
    for unit in sorted(inv.apis, key=lambda u: APIS[u][1]):
        port = APIS[unit][1]
        body = [f"bind {inv.vip}:{port}", "mode http", "option httplog", "option forwardfor",
                "timeout client 1h", "timeout server 1h"]
        if unit == "dashboard":
            body.append("balance source")   # a session lives in the memcached of the controller that served the login
        body += ["option httpchk GET /health", "http-check expect status 200",
                 # a controller that is being upgraded answers 502 or refuses, until the checks notice: another one takes the request
                 "option redispatch 1", "http-request disable-l7-retry unless METH_GET", "retry-on conn-failure empty-response 502"]
        body += ["default-server inter 3s fall 3 rise 2", *_servers(inv, _node_port(inv, port))]
        blocks.append(_listen(f"api_{port}_{unit.removesuffix('-api').replace('-', '_')}", body))
    return _HEAD + "\n".join(blocks)


def _keepalived(inv: Inventory, node: Controller) -> str:
    priority = (150, 100, 90)[inv.controllers.index(node)]
    peers = "".join(f"        {c.address}\n" for c in inv.controllers if c != node)
    return _HEAD.replace("#", "!") + f"""global_defs {{
    enable_script_security
    script_user root
}}

vrrp_script chk_haproxy {{
    script "/usr/bin/systemctl is-active --quiet haproxy"
    interval 2
    fall 2
    rise 2
}}

# All three are BACKUP with nopreempt: a recovered controller does not take the VIP back.
vrrp_instance VI_1 {{
    state BACKUP
    nopreempt
    interface {inv.interface}
    virtual_router_id {inv.router_id}
    priority {priority}
    advert_int 1
    unicast_src_ip {node.address}
    unicast_peer {{
{peers}    }}
    virtual_ipaddress {{
        {inv.vip}/{inv.prefix} dev {inv.interface}
    }}
    track_script {{
        chk_haproxy
    }}
}}
"""


DNS_CHECK_PORTS = {"auth": 5301, "resolver": 5302}   # where the name servers of dns-worker answer on 127.0.0.1

_DNS_CHECK = """#!/bin/sh
# Written by `cloudx-manage ha render`. Whether the name server of this host answers for the platform's zone: only then may this host
# have one of the DNS addresses. Usage: cloudx-check-dns PORT DOMAIN
dig +short +norecurse +time=1 +tries=1 -p "$1" @127.0.0.1 "$2." SOA 2>/dev/null | grep -q '^[^;]'
"""


def _dns_instances(inv: Inventory, node: Controller) -> str:
    """One VRRP instance for each address, each with another controller that is its first choice. Unlike the VIP they go back to it:
    otherwise one controller has them all after some restarts, and ns1 and ns2 stop together."""
    if not inv.dns:
        return ""
    out = "\n# DNS: every address moves alone, to a controller whose own name server answers.\n"
    for role in sorted({d.role for d in inv.dns}):
        out += f"""vrrp_script chk_dns_{role} {{
    script "/usr/local/sbin/cloudx-check-dns {DNS_CHECK_PORTS[role]} {inv.dns_domain}"
    interval 2
    timeout 2
    fall 2
    rise 2
}}

"""
    at = inv.controllers.index(node)
    peers = "".join(f"        {c.address}\n" for c in inv.controllers if c != node)
    return out + "\n".join(f"""vrrp_instance {d.name} {{
    state BACKUP
    preempt_delay 30
    interface {inv.interface}
    virtual_router_id {d.router_id}
    priority {(150, 100, 90)[(at - i) % 3]}
    advert_int 1
    unicast_src_ip {node.address}
    unicast_peer {{
{peers}    }}
    virtual_ipaddress {{
        {d.address}/{inv.prefix} dev {inv.interface}
    }}
    track_script {{
        chk_dns_{d.role}
    }}
}}
""" for i, d in enumerate(inv.dns))


def _entry_point(inv: Inventory, node: Controller) -> Files:
    files: Files = {
        "etc/haproxy/haproxy.cfg": (_haproxy(inv), 0o644),
        "etc/haproxy/conf.d/api.cfg": (_api_listeners(inv), 0o644),
        "etc/default/haproxy": (_HEAD + 'ENABLED=1\nCONFIG="/etc/haproxy/haproxy.cfg"\nEXTRAOPTS="-f /etc/haproxy/conf.d"\n', 0o644),
        "etc/keepalived/keepalived.conf": (_keepalived(inv, node) + _dns_instances(inv, node), 0o644),
        "etc/systemd/system/keepalived.service.d/restart.conf": (_HEAD + "[Service]\nRestart=on-failure\nRestartSec=2\n", 0o644),
    }
    if inv.dns:
        files["usr/local/sbin/cloudx-check-dns"] = (_DNS_CHECK, 0o755)
    for unit in inv.apis:
        directory, port, workers, frontend = APIS[unit]
        if frontend == "nginx":
            files[f"etc/cloudx/tls/listen/{unit}.inc"] = (f"listen {node.address}:{_node_port(inv, port)};\n", 0o644)
            continue
        files[f"etc/systemd/system/cloudx-{unit}.service.d/ha-bind.conf"] = (
            _HEAD + "[Service]\nExecStart=\n"
            f"ExecStart=/usr/local/sbin/cloudx-bind-direct {unit} /opt/cloudx/services/{directory} {port} {workers} {node.address}\n",
            0o644)
        files["usr/local/sbin/cloudx-bind-direct"] = (_WRAPPER, 0o755)
    return files


def _hosts(inv: Inventory) -> str:
    out = [f"{c.address} {c.name}" for c in inv.controllers]
    out += [f"{c.cluster_address} {c.cluster_host}" for c in inv.controllers if c.cluster_host != c.name]
    return _HEAD + "\n".join(out) + "\n"


_SECTIONS = (   # tutorial order; every rendered file of a node falls into the first section whose prefix it starts with
    ("Before 3.1 (then: sudo sysctl --system)", ("etc/sysctl.d/60-",)),
    ("3.1 etcd and Patroni (then: restart etcd on all three; start Patroni on the first controller, the others after it leads)", ("etc/default/etcd", "etc/patroni/")),
    ("3.2 RabbitMQ (then: sudo sysctl --system; restart RabbitMQ one node at a time)", ("etc/rabbitmq/", "etc/sysctl.d/90-")),
    ("3.3 OVN raft (first delete /var/lib/ovn/ovnnb_db.db and ovnsb_db.db; the first controller starts first)", ("etc/default/ovn-central",)),
    ("3.5 HAProxy and keepalived, after the CloudX packages of 3.4 (then: sudo systemctl daemon-reload; restart nginx and every "
     "service that got an ha-bind.conf, before HAProxy)",
     ("etc/default/haproxy", "etc/haproxy/", "etc/keepalived/", "etc/systemd/", "etc/cloudx/", "usr/")),
)


def _dns_readme(inv: Inventory) -> str:
    if not inv.dns:
        return ""
    public = ", ".join(d.address for d in inv.dns if d.role == "auth")
    resolver = "".join(f"  dns_resolver_address = {d.address}\n" for d in inv.dns if d.role == "resolver")
    return ("\nDNS: install cloudx-dns-worker on all three controllers, with the same addresses in /etc/cloudx/cloudx.conf of every controller:\n"
            f"  dns_public_address = {public}\n{resolver}"
            f"  dns_platform_domain = {inv.dns_domain}\nAn address comes to a controller only when its own name server answers (docs/dns.md).\n")


def readme(files: Files) -> str:
    first = next(p.split("/")[0] for p in files if "/" in p)
    nodes: dict[str, Files] = {}
    for path, entry in files.items():
        node, _, rest = path.partition("/")
        if rest:
            nodes.setdefault(node, {})[rest] = entry
    out = [
        "CloudX HA configuration pack, written by `cloudx-manage ha render`. Nothing on any node was changed.",
        "The order and the gate of each step are in docs/tutorials/ha-control-plane.md section 3.",
        "",
        "1. Add hosts.snippet to /etc/hosts on every node (with cloud-init also /etc/cloud/templates/hosts.debian.tmpl).",
        f"2. Copy each controller's folder to that controller ({', '.join(nodes)}) and run the commands below inside it.",
        "   The same commands apply on every controller. etc/patroni/config.yml holds passwords: delete the copies afterwards.",
    ]
    for title, prefixes in _SECTIONS:
        out += ["", f"## {title}"]
        for rest, (_, mode) in nodes[first].items():
            if rest.startswith(prefixes):
                owner = " -o postgres -g postgres" if rest == "etc/patroni/config.yml" else ""
                out.append(f"sudo install -D -m {mode:o}{owner} {rest} /{rest}")
    out += ["", "The pack is plain. On a cloud that already uses internal TLS, haproxy.cfg, conf.d/api.cfg and the listen includes would",
            "replace the TLS settings: follow docs/internal-tls.md again afterwards (`cloudx-manage tls enable` and its HAProxy part)."]
    return "\n".join(out) + "\n"


def write(files: Files, out: Path, force: bool = False) -> list[Path]:
    """Write the pack into `out` (made private: it holds passwords). A directory with content needs `force`."""
    out = Path(out)
    if not force and out.is_dir() and any(out.iterdir()):
        raise FileExistsError(f"{out} is not empty (use --force to replace the files in it)")
    out.mkdir(parents=True, exist_ok=True)
    out.chmod(0o700)
    written = []
    for name, (text, mode) in files.items():
        path = out / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.unlink(missing_ok=True)   # a new file gets its mode at creation: a password is never readable, not even briefly
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode), "w") as fh:
            fh.write(text)
        path.chmod(mode)
        written.append(path)
    return written


def render(inv: Inventory, secrets: dict[str, str]) -> Files:
    files: Files = {"hosts.snippet": (_hosts(inv), 0o644)}
    for node in inv.controllers:
        for path, entry in {**_data_tier(inv, node, secrets), **_entry_point(inv, node)}.items():
            files[f"{node.name}/{path}"] = entry
    files["README.txt"] = (readme(files) + _dns_readme(inv), 0o644)
    return files
