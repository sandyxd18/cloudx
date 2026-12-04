"""`cloudx-manage ha render`: the HA data tier and entry point of three controllers, written from one inventory.

It only writes files into the output directory (docs/tutorials/ha-control-plane.md section 3 says where they go). It runs nothing and
changes nothing on any node.
"""
import ipaddress
import json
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
_TOP = {"vip", "prefix", "interface", "router_id", "clients", "apis", "controller"}
_NODE = {"name", "address", "cluster_address", "cluster_host"}


@dataclass(frozen=True)
class Controller:
    name: str
    address: str           # management: clients, HAProxy backends, VRRP
    cluster_address: str   # controller to controller: etcd, Patroni, RabbitMQ, OVN raft
    cluster_host: str      # the name of that address (the RabbitMQ node name)


@dataclass(frozen=True)
class Inventory:
    vip: str
    prefix: int
    interface: str
    router_id: int
    clients: tuple[str, ...]
    apis: tuple[str, ...]
    controllers: tuple[Controller, ...]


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


def load_inventory(path: Path) -> Inventory:
    with open(path, "rb") as fh:
        data = tomllib.load(fh)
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
    if vip in {a for c in controllers for a in (c.address, c.cluster_address)}:
        raise ValueError(f"vip {vip} is already a controller's address")
    apis = tuple(data.get("apis", DEFAULT_APIS))
    unknown = [a for a in apis if a not in APIS]
    if unknown or not apis:
        raise ValueError(f"apis: unknown unit {', '.join(map(str, unknown))}" if unknown else "apis: the list is empty")
    _unique(list(apis), "api")
    return Inventory(
        vip=vip,
        prefix=_number(_get(data, "prefix", "inventory"), 1, 32, "prefix"),
        interface=_match(_get(data, "interface", "inventory"), _INTERFACE, "interface"),
        router_id=_number(_get(data, "router_id", "inventory"), 1, 255, "router_id"),
        clients=tuple(_address(a, "clients") for a in data.get("clients", [])),
        apis=apis,
        controllers=controllers,
    )


def load_secrets(path: Path) -> dict[str, str]:
    with open(path, "rb") as fh:
        data = tomllib.load(fh)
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
restapi: {{listen: {ip}:8008, connect_address: {ip}:8008}}
etcd3: {{hosts: "{_joined(inv, "{c.cluster_address}:2379")}"}}
bootstrap:
  dcs:
    ttl: 30
    loop_wait: 10
    retry_timeout: 10
    maximum_lag_on_failover: 1048576
    postgresql:
      use_pg_rewind: true
      parameters: {{max_connections: 300, shared_buffers: 256MB, wal_level: replica, hot_standby: "on", wal_keep_size: 512MB, max_wal_senders: 10, max_replication_slots: 10}}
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


def render(inv: Inventory, secrets: dict[str, str]) -> Files:
    files: Files = {}
    for node in inv.controllers:
        for path, entry in _data_tier(inv, node, secrets).items():
            files[f"{node.name}/{path}"] = entry
    return files
