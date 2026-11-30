"""QoS of a port as rows of the OVN `QoS` table.

A port is limited by its own `qos_max_kbps` / `qos_burst_kbps` (egress) and by the rules of the QoS policy it refers to. The
rows are kept per port and direction in the `qos_rules` of its logical switch, and carry `external_ids:cloudx_port=<port id>`
so that they can be found and replaced without reading the match:

  from-lport  inport == "<lsp>"    what the VM sends (egress): bandwidth limit, DSCP marking
  to-lport    outport == "<lsp>"   what the VM receives (ingress): bandwidth limit

OVN enforces the rate with meters on the chassis that hosts the port; nothing runs on the compute node.
"""
import json
import logging
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import ovn_cli
from .models import Port, QosBandwidthLimitRule, QosDscpRule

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


def create_args(port, row: QosRow) -> list[str]:
    """One ovn-nbctl call that creates the row and hangs it on the port's logical switch."""
    side = "inport" if row.direction == EGRESS else "outport"
    match = json.dumps(f"{side} == {json.dumps(port.logical_port_name)}")  # OVSDB quotes a string with = in it like JSON does
    args = ["--id=@q", "create", "QoS", f"direction={row.direction}", f"priority={PRIORITY}", f"match={match}"]
    if row.rate is not None:
        args.append(f"bandwidth:rate={row.rate}")
        if row.burst:
            args.append(f"bandwidth:burst={row.burst}")
    if row.dscp is not None:
        args.append(f"action:dscp={row.dscp}")
    args.append(f"external_ids:cloudx_port={port.id}")
    return args + ["--", "add", "Logical_Switch", port.logical_switch_name, "qos_rules", "@q"]


def clear_port_qos(port) -> None:
    """Remove every QoS row of the port from its switch (the rows are not roots: OVN deletes them with the reference)."""
    if not port.logical_switch_name:
        return
    found = ovn_cli.ovn("--format=list", "--columns=_uuid", "find", "QoS", f"external_ids:cloudx_port={port.id}", check=False)
    for line in found.splitlines():
        if line.startswith("_uuid"):
            ovn_cli.ovn("--if-exists", "remove", "Logical_Switch", port.logical_switch_name, "qos_rules", line.split(":", 1)[1].strip())


def apply_rows(port, rows: list[QosRow]) -> None:
    """Make the port's rows exactly `rows`: remove what is there, create what is wanted."""
    if not port.logical_switch_name:
        return
    clear_port_qos(port)
    for row in rows:
        ovn_cli.ovn(*create_args(port, row))


def has_qos(port) -> bool:
    """Only a port that has a limit or a policy can have rows, so only such a port costs ovn-nbctl calls."""
    return bool(port.qos_max_kbps or port.qos_policy_id)


def apply_port_qos(db: Session, port: Port) -> None:
    """Rows of `port` from its stored limit and the rules of its policy now."""
    bandwidth, dscp = [], []
    if port.qos_policy_id:
        bandwidth = list(db.scalars(select(QosBandwidthLimitRule).where(QosBandwidthLimitRule.qos_policy_id == port.qos_policy_id)))
        dscp = list(db.scalars(select(QosDscpRule).where(QosDscpRule.qos_policy_id == port.qos_policy_id).order_by(QosDscpRule.created_at, QosDscpRule.id)))
    apply_rows(port, wanted_rows(port, bandwidth, dscp))


def apply_policy_ports(db: Session, policy_id: str) -> None:
    """A rule of the policy changed: every port that uses it gets the new rows."""
    for port in db.scalars(select(Port).where(Port.qos_policy_id == policy_id)):
        apply_port_qos(db, port)


def restore_all(db: Session) -> None:
    """networking-api start: put back the rows of every port that has QoS (the OVN database may have been rebuilt)."""
    for port in db.scalars(select(Port).where((Port.qos_policy_id.is_not(None)) | (Port.qos_max_kbps.is_not(None)))):
        try:
            apply_port_qos(db, port)
        except Exception as exc:  # best-effort: one port or an unreachable OVN must not keep the service from starting
            log.warning("QoS rows of port %s not restored: %s", port.id, exc)
