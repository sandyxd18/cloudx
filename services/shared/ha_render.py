"""`cloudx-manage ha render`: the HA data tier and entry point of three controllers, written from one inventory.

It only writes files into the output directory (docs/tutorials/ha-control-plane.md section 3 says where they go). It runs nothing and
changes nothing on any node.
"""
import ipaddress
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
