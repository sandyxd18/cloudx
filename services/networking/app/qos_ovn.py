"""QoS of a port as rows of the OVN `QoS` table.

A port is limited by its own `qos_max_kbps` / `qos_burst_kbps` (egress) and by the rules of the QoS policy it refers to. The
rows are kept per port and direction in the `qos_rules` of its logical switch, and carry `external_ids:cloudx_port=<port id>`
so that they can be found and replaced without reading the match:

  from-lport  inport == "<lsp>"    what the VM sends (egress): bandwidth limit, DSCP marking
  to-lport    outport == "<lsp>"   what the VM receives (ingress): bandwidth limit

A port without a policy of its own takes the policy of its network (a port of the network service, `network:*`, does not).

A floating IP and a router limit traffic on the external switch, where it passes the router's gateway port `lsp-<router>-external`;
their rows carry `external_ids:cloudx_fip=<id>` / `cloudx_router=<id>`:

  from-lport  inport == "<gateway lsp>"  && ip4.src == <address>   what leaves through the address (egress)
  to-lport    outport == "<gateway lsp>" && ip4.dst == <address>   what arrives at the address (ingress)

For a floating IP the address is the floating IP, and its rows exist only while it is associated. For a router it is the
gateway address, the one the SNAT of every instance without a floating IP leaves from: the limit is shared by all of them.

OVN enforces the rate with meters on the chassis that hosts the port; nothing runs on the compute node.
"""
import json
import logging
from dataclasses import dataclass
from types import SimpleNamespace

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from . import ovn_cli
from .models import FloatingIP, Network, Port, QosBandwidthLimitRule, QosDscpRule, Router

log = logging.getLogger("networking-api")

PRIORITY = "1000"
EGRESS, INGRESS = "from-lport", "to-lport"
DIRECTION = {"egress": EGRESS, "ingress": INGRESS}
# the values Neutron accepts for a DSCP marking rule
DSCP_VALUES = frozenset({0, 8, 10, 12, 14, 16, 18, 20, 22, 24, 26, 28, 30, 32, 34, 36, 38, 40, 46, 48, 56})


@dataclass(frozen=True)
class QosRow:
    direction: str      # from-lport | to-lport
    rate: int | None    # kilobits per second, None = no limit (a row that only marks)
    burst: int          # kilobits, 0 = none
    dscp: int | None


def wanted_rows(port, bandwidth_rules: list, dscp_rules: list) -> list[QosRow]:
    """The rows `port` should have. The limit stored on the port is an egress limit; a policy rule replaces it for the same
    direction; several bandwidth rules for one direction (the API once allowed that) make one row with the lowest limit."""
    limits: dict[str, tuple[int, int]] = {}
    if port.qos_max_kbps:
        limits["egress"] = (port.qos_max_kbps, port.qos_burst_kbps or 0)
    chosen: dict[str, tuple[int, int]] = {}
    for rule in bandwidth_rules:
        if rule.direction not in chosen or rule.max_kbps < chosen[rule.direction][0]:
            chosen[rule.direction] = (rule.max_kbps, rule.max_burst_kbps or 0)
    limits.update(chosen)
    dscp = dscp_rules[0].dscp_mark if dscp_rules else None
    rows = []
    if "egress" in limits or dscp is not None:
        rate, burst = limits.get("egress", (None, 0))
        rows.append(QosRow(EGRESS, rate, burst, dscp))
    if "ingress" in limits:
        rows.append(QosRow(INGRESS, *limits["ingress"], None))
    return rows


def _create_args(switch: str, match: str, row: QosRow, owner_key: str, owner_id: str) -> list[str]:
    """One ovn-nbctl call that creates the row and hangs it on the logical switch."""
    args = ["--id=@q", "create", "QoS", f"direction={row.direction}", f"priority={PRIORITY}",
            f"match={json.dumps(match)}"]  # OVSDB quotes a string with = in it like JSON does
    if row.rate is not None:
        args.append(f"bandwidth:rate={row.rate}")
        if row.burst:
            args.append(f"bandwidth:burst={row.burst}")
    if row.dscp is not None:
        args.append(f"action:dscp={row.dscp}")
    args.append(f"external_ids:{owner_key}={owner_id}")
    return args + ["--", "add", "Logical_Switch", switch, "qos_rules", "@q"]


def create_args(port, row: QosRow) -> list[str]:
    side = "inport" if row.direction == EGRESS else "outport"
    return _create_args(port.logical_switch_name, f"{side} == {json.dumps(port.logical_port_name)}", row, "cloudx_port", port.id)


def _clear(switch: str, owner_key: str, owner_id: str) -> None:
    """Remove every QoS row of the owner from the switch (the rows are not roots: OVN deletes them with the reference)."""
    found = ovn_cli.ovn("--format=list", "--columns=_uuid", "find", "QoS", f"external_ids:{owner_key}={owner_id}", check=False)
    for line in found.splitlines():
        if line.startswith("_uuid"):
            ovn_cli.ovn("--if-exists", "remove", "Logical_Switch", switch, "qos_rules", line.split(":", 1)[1].strip())


def clear_port_qos(port) -> None:
    if port.logical_switch_name:
        _clear(port.logical_switch_name, "cloudx_port", port.id)


def apply_rows(port, rows: list[QosRow]) -> None:
    """Make the port's rows exactly `rows`: remove what is there, create what is wanted."""
    if not port.logical_switch_name:
        return
    clear_port_qos(port)
    for row in rows:
        ovn_cli.ovn(*create_args(port, row))


def effective_policy_id(db: Session, port) -> str | None:
    """The policy that limits the port: its own, else the one of its network (not for a port of the network service)."""
    if port.qos_policy_id:
        return port.qos_policy_id
    if (port.device_owner or "").startswith("network:"):
        return None
    network = db.get(Network, port.network_id)
    return network.qos_policy_id if network else None


def has_qos(db: Session, port) -> bool:
    """Only a port that has a limit or a policy can have rows, so only such a port costs ovn-nbctl calls."""
    return bool(port.qos_max_kbps or effective_policy_id(db, port))


def _policy_rules(db: Session, policy_id: str | None) -> tuple[list, list]:
    if not policy_id:
        return [], []
    bandwidth = list(db.scalars(select(QosBandwidthLimitRule).where(QosBandwidthLimitRule.qos_policy_id == policy_id)))
    dscp = list(db.scalars(select(QosDscpRule).where(QosDscpRule.qos_policy_id == policy_id).order_by(QosDscpRule.created_at, QosDscpRule.id)))
    return bandwidth, dscp


def apply_port_qos(db: Session, port: Port) -> None:
    """Rows of `port` from its stored limit and the rules of its policy now."""
    apply_rows(port, wanted_rows(port, *_policy_rules(db, effective_policy_id(db, port))))


def apply_network_qos(db: Session, network: Network) -> None:
    """The policy of the network changed: every port of it that has no policy of its own gets the new rows (or loses them)."""
    for port in db.scalars(select(Port).where(Port.network_id == network.id, Port.qos_policy_id.is_(None))):
        apply_port_qos(db, port)


# ── floating IP and router: rows on the external switch ──────────────────────────

_NO_PORT_LIMIT = SimpleNamespace(qos_max_kbps=None, qos_burst_kbps=None)


@dataclass(frozen=True)
class Target:
    switch: str     # the external network
    lsp: str        # the gateway port of the router on that switch
    address: str


def fip_target(db: Session, fip: FloatingIP) -> Target | None:
    """Where the rows of an associated floating IP go; None while it is not associated or its router has no gateway."""
    router = db.get(Router, fip.router_id) if fip.router_id else None
    return _router_target(db, router, fip.floating_ip) if router and fip.floating_ip else None


def router_target(db: Session, router: Router) -> Target | None:
    if not router.external_network_id:
        return None
    from .routers.l3 import _router_external_ip  # imported here: routers.l3 imports this module
    network = db.get(Network, router.external_network_id)
    return _router_target(db, router, _router_external_ip(db, network)) if network else None


def _router_target(db: Session, router: Router, address: str | None) -> Target | None:
    network = db.get(Network, router.external_network_id) if router.external_network_id else None
    if not network or not address:
        return None
    return Target(network.ovn_name, ovn_cli.router_external_port_names(router.ovn_name)[1], address)


def _target_matches(target: Target) -> dict[str, str]:
    return {EGRESS: f'inport == {json.dumps(target.lsp)} && ip4.src == {target.address}',
            INGRESS: f'outport == {json.dumps(target.lsp)} && ip4.dst == {target.address}'}


def _apply_target(db: Session, target: Target, policy_id: str | None, key: str, owner_id: str) -> None:
    _clear(target.switch, key, owner_id)
    matches = _target_matches(target)
    for row in wanted_rows(_NO_PORT_LIMIT, *_policy_rules(db, policy_id)):
        ovn_cli.ovn(*_create_args(target.switch, matches[row.direction], row, key, owner_id))


def apply_fip_qos(db: Session, fip: FloatingIP) -> None:
    target = fip_target(db, fip)
    if target:
        _apply_target(db, target, fip.qos_policy_id, "cloudx_fip", fip.id)


def clear_fip_qos(db: Session, fip: FloatingIP) -> None:
    target = fip_target(db, fip)
    if target and fip.qos_policy_id:
        _clear(target.switch, "cloudx_fip", fip.id)


def apply_router_qos(db: Session, router: Router) -> None:
    target = router_target(db, router)
    if target:
        _apply_target(db, target, router.qos_policy_id, "cloudx_router", router.id)


def clear_router_qos(db: Session, router: Router) -> None:
    target = router_target(db, router)
    if target and router.qos_policy_id:
        _clear(target.switch, "cloudx_router", router.id)


def apply_policy_users(db: Session, policy_id: str) -> None:
    """A rule of the policy changed: every port, network, floating IP and router that uses it gets the new rows."""
    for port in db.scalars(select(Port).where(Port.qos_policy_id == policy_id)):
        apply_port_qos(db, port)
    for network in db.scalars(select(Network).where(Network.qos_policy_id == policy_id)):
        apply_network_qos(db, network)
    for fip in db.scalars(select(FloatingIP).where(FloatingIP.qos_policy_id == policy_id)):
        apply_fip_qos(db, fip)
    for router in db.scalars(select(Router).where(Router.qos_policy_id == policy_id)):
        apply_router_qos(db, router)


RESTORE_LOCK = 0x636C6F757478  # an arbitrary number that names the lock below


def _is_first(db: Session) -> bool:
    """The workers of networking-api start together; two that restore at once both find no rows and both create them, so the
    rows come twice. On PostgreSQL the first gets this lock (held until its transaction ends) and the others skip the restore."""
    if db.get_bind().dialect.name != "postgresql":
        return True
    return bool(db.scalar(text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": RESTORE_LOCK}))


def restore_all(db: Session) -> None:
    """networking-api start: put back the rows of everything that has QoS (the OVN database may have been rebuilt)."""
    if not _is_first(db):
        return
    with_policy = select(Network.id).where(Network.qos_policy_id.is_not(None))
    ports = select(Port).where((Port.qos_policy_id.is_not(None)) | (Port.qos_max_kbps.is_not(None)) | Port.network_id.in_(with_policy))
    jobs = [("port", p, apply_port_qos) for p in db.scalars(ports)]
    jobs += [("floating IP", f, apply_fip_qos) for f in db.scalars(select(FloatingIP).where(FloatingIP.qos_policy_id.is_not(None)))]
    jobs += [("router", r, apply_router_qos) for r in db.scalars(select(Router).where(Router.qos_policy_id.is_not(None)))]
    for kind, obj, apply in jobs:
        try:
            apply(db, obj)
        except Exception as exc:  # best-effort: one object or an unreachable OVN must not keep the service from starting
            log.warning("QoS rows of %s %s not restored: %s", kind, obj.id, exc)
