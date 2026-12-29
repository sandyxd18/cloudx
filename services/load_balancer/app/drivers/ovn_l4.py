"""Network load balancers in OVN.

One OVN Load_Balancer per listener (cloudx-ls-<listener id>, external_ids:cloudx_lb=<lb id>) on the switch of the VIP, on the routers
joined to it and on their other switches. `Ovn` reads what is there, `apply` changes only what differs, in one transaction for each
listener: open connections and the other listeners do not notice. OVN spreads connections by a hash of the addresses and ports, or of
the client's address alone (SOURCE_IP). It knows no weights and counts no connections: that takes an ALB.
"""
from __future__ import annotations

import ipaddress
import json
import logging
import os

from shared.proc import run

log = logging.getLogger("lb-driver.ovn-l4")
NB_DB = os.getenv("OVN_NB_DB", "tcp:127.0.0.1:6641")
SB_DB = os.getenv("OVN_SB_DB", "tcp:127.0.0.1:6642")
PREFIX = "cloudx-ls-"
COLUMNS = ("protocol", "vips", "options", "selection_fields", "ip_port_mappings", "external_ids")


def _nb(*args: str) -> str:
    p = run(["ovn-nbctl", f"--db={NB_DB}", "--timeout=8", *args], check=False, timeout=20)
    if p.returncode != 0:
        raise RuntimeError(f"OVN: {p.stderr.strip()[:300] or 'ovn-nbctl failed'}")
    return p.stdout.strip()


def _value(v):
    """A cell of --format=json: a map is a dict, a set a list, an empty optional column None, a uuid its text."""
    if not isinstance(v, list):
        return v
    kind, content = v
    if kind == "map":
        return dict(content)
    if kind == "set":
        return [_value(x) for x in content] or None
    return content


def _rows(out: str) -> list[dict]:
    table = json.loads(out or '{"headings": [], "data": []}')
    return [dict(zip(table["headings"], map(_value, row))) for row in table["data"]]


def _many(v) -> list:
    """OVSDB writes a set of one as that one."""
    return [] if v is None else v if isinstance(v, list) else [v]


def _table(name: str, *columns: str) -> list[dict]:
    return _rows(_nb("--format=json", f"--columns={','.join(columns)}", "list", name))


def _host(address: str) -> str:
    return f"[{address}]" if ":" in address else address


def _hostport(address: str, port: int) -> str:
    return f"{_host(address)}:{port}"


class Ovn:
    """What OVN has: read once for many load balancers."""

    def __init__(self) -> None:
        self.balancers = [r for r in _table("load_balancer", "_uuid", "name", *COLUMNS, "health_check") if r["name"].startswith(PREFIX)]
        self.checks = {r["_uuid"]: (r["vip"], r["options"]) for r in _table("load_balancer_health_check", "_uuid", "vip", "options")}
        self.ports = {r["_uuid"]: r for r in _table("logical_switch_port", "_uuid", "name", "type", "options")}
        self.port_ids = {r["name"]: u for u, r in self.ports.items()}
        self.switches = _table("logical_switch", "_uuid", "name", "ports", "load_balancer")
        self.legs = {r["_uuid"]: r for r in _table("logical_router_port", "_uuid", "name", "networks", "gateway_chassis", "ha_chassis_group")}
        self.routers = _table("logical_router", "_uuid", "ports", "load_balancer", "external_ids")

    def is_leg(self, port_name: str) -> bool:
        return self.ports.get(self.port_ids.get(port_name), {}).get("type") == "router"

    def places(self, port_name: str, switch_name: str | None, address: str) -> dict[str, set[str]]:
        """Where a load balancer has to be: on the switch of the VIP, on every router joined to it, and on each other switch of such a
        router, unless the router reaches it by a gateway (the reply is translated back on the client's own switch). Not on a router with
        a gateway in a network that has the `address` too: it would answer there for an address that is somebody else's."""
        vip = self.port_ids.get(port_name)
        home = next((s for s in self.switches if vip in _many(s["ports"])), None) or next((s for s in self.switches if s["name"] == switch_name), None)
        if not home:
            raise RuntimeError("OVN does not have the network of the address")
        joined: dict[str, set[str]] = {}   # router port -> the switches it is on
        for s in self.switches:
            for p in _many(s["ports"]):
                if leg := (self.ports.get(p, {}).get("options") or {}).get("router-port"):
                    joined.setdefault(leg, set()).add(s["_uuid"])
        switches, routers, at = {home["_uuid"]}, set(), ipaddress.ip_address(address)
        for r in self.routers:
            legs = [self.legs[p] for p in _many(r["ports"]) if p in self.legs]
            if "cloudx_port" in (r["external_ids"] or {}) or not any(home["_uuid"] in joined.get(leg["name"], ()) for leg in legs):
                continue   # the first: the small router of an address, see networking's lb_ports
            gateways = [leg for leg in legs if _many(leg["gateway_chassis"]) or _many(leg["ha_chassis_group"])]
            if any(at in ipaddress.ip_interface(n).network and home["_uuid"] not in joined.get(leg["name"], ()) for leg in gateways for n in _many(leg["networks"])):
                continue
            routers.add(r["_uuid"])
            for leg in legs:
                if leg not in gateways:
                    switches |= joined.get(leg["name"], set())
        return {"logical_switch": switches, "logical_router": routers}

    def holders(self, uuid: str) -> dict[str, set[str]]:
        return {"logical_switch": {s["_uuid"] for s in self.switches if uuid in _many(s["load_balancer"])},
                "logical_router": {r["_uuid"] for r in self.routers if uuid in _many(r["load_balancer"])}}


def _wanted(lb: dict, ls: dict) -> tuple[dict, dict[str, dict]]:
    """(the columns of the row, its health checks by VIP)."""
    pool = next((p for p in ls["pools"] if p["id"] == ls["default_pool_id"]), None) or {"members": []}
    members = [m for m in pool["members"] if m["weight"] > 0]
    backends = ",".join(sorted({_hostport(m["address"], m["protocol_port"]) for m in members}))
    # the router replaces a floating IP by the VIP *after* the load balancer had its look, so it has to be a VIP too
    vips = {_hostport(a, ls["protocol_port"]): backends for a in (lb["vip_address"], lb.get("vip_floating_ip")) if a}
    hm = pool.get("health_monitor")
    sources = {_host(m["address"]): f"{m['port_name']}:{_host(m['check_from'])}" for m in members
               if m.get("port_name") and m.get("check_from")} if hm and hm["type"] in ("TCP", "UDP") else {}
    checks = {vip: {"interval": str(hm["delay"]), "timeout": str(hm["timeout"]), "failure_count": str(hm["max_retries"]), "success_count": "1"}
              for vip in vips} if sources else {}
    return {"protocol": "udp" if ls["protocol"] == "UDP" else "tcp", "vips": vips, "options": {"reject": "true"},   # no member: refused at once
            "selection_fields": ["ip_src"] if pool.get("lb_algorithm") == "SOURCE_IP" else [], "ip_port_mappings": sources,
            "external_ids": {"cloudx_lb": lb["id"]}}, checks


def _text(value) -> str:
    if isinstance(value, dict):
        return "{" + ",".join(f'"{k}"="{v}"' for k, v in sorted(value.items())) + "}"
    return f"[{','.join(value)}]" if isinstance(value, list) else value


def _changes(lb: dict, listeners: list[dict], ovn: Ovn) -> list[list[str]]:
    """The commands that make OVN what the database says, one transaction for each listener. None: nothing differs."""
    out: list[list[str]] = []
    rows: dict[str, list[dict]] = {}
    for r in ovn.balancers:
        rows.setdefault(r["name"], []).append(r)
    places = ovn.places(lb["vip_port_name"], lb.get("vip_switch"), lb["vip_address"]) if listeners else {}
    for ls in listeners:
        name = PREFIX + ls["id"]
        columns, checks = _wanted(lb, ls)
        have, *twice = rows.get(name) or [None]
        steps = [["destroy", "load_balancer", r["_uuid"]] for r in twice]
        ref = have["_uuid"] if have else "@lb"
        new_checks = [["--id=@check%d" % i, "create", "load_balancer_health_check", f'vip="{vip}"', f"options={_text(o)}"]
                      for i, (vip, o) in enumerate(checks.items())]
        refs = f"health_check=[{','.join('@check%d' % i for i in range(len(checks)))}]"
        if not have:
            steps += [*new_checks, ["--id=@lb", "create", "load_balancer", f"name={name}", *(f"{c}={_text(v)}" for c, v in columns.items()), refs]]
        else:
            differ = [f"{c}={_text(v)}" for c, v in columns.items() if (sorted(_many(have[c])) if c == "selection_fields" else have[c] or type(v)()) != v]
            if sorted((ovn.checks.get(u, ("", {})) for u in _many(have["health_check"])), key=str) != sorted(checks.items(), key=str):
                steps += new_checks
                differ.append(refs)
            steps += [["set", "load_balancer", ref, *differ]] if differ else []
        now = ovn.holders(ref)
        for table, wanted in places.items():
            steps += [["add", table, u, "load_balancer", ref] for u in sorted(wanted - now[table])]
            steps += [["remove", table, u, "load_balancer", ref] for u in sorted(now[table] - wanted)]
        if steps:
            out.append(steps)
    known = {PREFIX + ls["id"] for ls in listeners}
    out += [[["destroy", "load_balancer", r["_uuid"]]] for r in ovn.balancers if (r["external_ids"] or {}).get("cloudx_lb") == lb["id"] and r["name"] not in known]
    return out


def _do(steps: list[list[str]]) -> None:
    args = [a for step in steps for a in ("--", *step)][1:]
    _nb(*args)


def differs(lb: dict, listeners: list[dict], ovn: Ovn) -> bool:
    return bool(_changes(lb, listeners, ovn))


def apply(lb: dict, listeners: list[dict]) -> None:
    for steps in _changes(lb, listeners, Ovn()):
        _do(steps)


def delete(lb_id: str) -> None:
    for r in _table("load_balancer", "_uuid", "name", "external_ids"):
        if r["name"].startswith(PREFIX) and (r["external_ids"] or {}).get("cloudx_lb") == lb_id:
            _do([["--if-exists", "destroy", "load_balancer", r["_uuid"]]])


def remove_strays(ovn: Ovn, listener_ids: set[str]) -> int:
    """Load balancers in OVN of listeners that are gone. `listener_ids` has to be read after `ovn`: a listener is stored before it is in OVN."""
    strays = [r for r in ovn.balancers if r["name"].removeprefix(PREFIX) not in listener_ids]
    for r in strays:
        _do([["--if-exists", "destroy", "load_balancer", r["_uuid"]]])
        log.warning("removed %s from OVN: its listener does not exist any more", r["name"])
    return len(strays)


def health() -> dict[tuple[str, str, int], str]:
    """(listener id, address of a member, port) -> online|offline|error, as measured by ovn-controller.

    Two projects may use the same address, so a check belongs to the listener whose ip_port_mappings name its logical port."""
    p = run(["ovn-sbctl", f"--db={SB_DB}", "--timeout=8", "--format=json", "--columns=ip,port,protocol,logical_port,status", "list", "service_monitor"],
            check=False, timeout=20)
    checks: dict[tuple, list] = {}
    for r in _rows(p.stdout.strip()):
        if r["status"] in ("online", "offline", "error"):
            checks.setdefault((r["logical_port"], r["ip"], r["protocol"] or "tcp"), []).append((int(r["port"]), r["status"]))
    if not checks:
        return {}
    rows = _table("load_balancer", "name", "protocol", "ip_port_mappings")
    out = {}
    for lb in rows:
        for key, source in (lb["ip_port_mappings"] or {}).items() if lb["name"].startswith(PREFIX) else ():
            ip, port_name = key.strip("[]"), source.split(":[")[0] if source.endswith("]") else source.rsplit(":", 1)[0]
            for port, status in checks.get((port_name, ip, lb["protocol"] or "tcp"), []):
                out[(lb["name"].removeprefix(PREFIX), ip, port)] = status
    return out
