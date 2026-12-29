"""
L4 Network Load Balancer driver backed by OVN's native load balancer.

One OVN Load_Balancer per listener (named cloudx-ls-<listener id>, tagged external_ids:cloudx_lb=<lb id>), attached to
the VIP's logical switch. OVN balances by hash: SOURCE_IP pins a client to a backend (selection_fields=ip_src); for
ROUND_ROBIN / LEAST_CONNECTIONS OVN has nothing finer, so connections are spread by 5-tuple hash. Use an ALB for those.
ponytail: delete + re-add on every change (a flap of a few ms); in-place `set vips` if that ever matters.
"""
from __future__ import annotations

import ipaddress
import json
import logging
import os

from shared.proc import run

from .base import LoadBalancerDriver

log = logging.getLogger("lb-driver.ovn-l4")
NB_DB = os.getenv("OVN_NB_DB", "tcp:127.0.0.1:6641")
SB_DB = os.getenv("OVN_SB_DB", "tcp:127.0.0.1:6642")


def _nb(*args: str, check: bool = True) -> str:
    p = run(["ovn-nbctl", f"--db={NB_DB}", "--timeout=8", *args], check=False, timeout=20)
    if check and p.returncode != 0:
        raise RuntimeError(f"ovn-nbctl {' '.join(args[:2])} failed: {p.stderr.strip()[:200]}")
    return p.stdout.strip()


def _rows(out: str) -> list[dict]:
    """The rows of ovn-nbctl/ovn-sbctl --format=json. An empty optional column is None, a map is a dict."""
    def value(v):
        if isinstance(v, list) and v[0] == "map":
            return dict(v[1])
        return None if v == ["set", []] else v
    table = json.loads(out or '{"headings": [], "data": []}')
    return [dict(zip(table["headings"], map(value, row))) for row in table["data"]]


def _balancers() -> dict[str, dict]:
    """The load balancers of listeners in OVN: name -> {protocol, ip_port_mappings}."""
    rows = _rows(_nb("--format=json", "--columns=name,protocol,ip_port_mappings", "list", "load_balancer"))
    return {r["name"]: r for r in rows if r["name"].startswith(_name(""))}


def service_monitor_status() -> dict[tuple[str, str, int], str]:
    """(listener id, backend ip, port) -> online|offline|error, as measured by ovn-controller's health checks.

    Two projects may use the same address, so a check belongs to the listener whose ip_port_mappings name its logical port."""
    p = run(["ovn-sbctl", f"--db={SB_DB}", "--timeout=8", "--format=json", "--columns=ip,port,protocol,logical_port,status", "list", "service_monitor"],
            check=False, timeout=20)
    checks: dict[tuple, list] = {}
    for r in _rows(p.stdout.strip()):
        if r["status"] in ("online", "offline", "error"):
            checks.setdefault((r["logical_port"], r["ip"], r["protocol"] or "tcp"), []).append((int(r["port"]), r["status"]))
    if not checks:
        return {}
    return {(name.removeprefix(_name("")), ip, port): status
            for name, lb in _balancers().items() for ip, source in (lb["ip_port_mappings"] or {}).items()
            for port, status in checks.get((source.rsplit(":", 1)[0], ip, lb["protocol"] or "tcp"), [])}


def _name(listener_id: str) -> str:
    return f"cloudx-ls-{listener_id}"


class OVNL4Driver(LoadBalancerDriver):
    name = "ovn_l4"
    layer = "L4"

    def __init__(self, config: dict) -> None:
        pass

    def _existing(self, lb_id: str) -> list[str]:
        out = _nb("--bare", "--columns=name", "find", "load_balancer", f"external_ids:cloudx_lb={lb_id}")
        return [n for n in out.split() if n]

    def _attach(self, switch: str, lb_name: str, address: str) -> None:
        """Like ovn-octavia-provider: LB on the VIP switch, on every router joined to it, and on each of that router's
        non-gateway switches (the reply is un-DNATed by conntrack on the client's own switch; lr_out_undnat only covers the
        gateway port). Not on a router with a gateway in a network that has the `address` too: it would answer there for an address
        that is somebody else's."""
        short = lambda s: s.split("(")[-1].rstrip(")")  # noqa: E731  "uuid (name)" -> name
        lsp_switch = {short(p): short(s) for s in _nb("ls-list").splitlines() for p in _nb("lsp-list", short(s)).splitlines()}
        _nb("--may-exist", "ls-lb-add", switch, lb_name)
        lrp_of = lambda lsp: _nb("get", "logical_switch_port", lsp, "options:router-port", check=False).strip('"')  # noqa: E731
        vip_lrps = {lrp_of(lsp) for lsp, sw in lsp_switch.items() if sw == switch}
        for r in map(short, _nb("lr-list").splitlines()):
            lrps = [short(p) for p in _nb("lrp-list", r).splitlines()]
            if not vip_lrps & set(lrps):
                continue
            if any(self._is_gateway(p) and self._has(p, address) for p in lrps if p not in vip_lrps):
                _nb("--if-exists", "lr-lb-del", r, lb_name)
                continue
            _nb("--may-exist", "lr-lb-add", r, lb_name)
            for lsp, sw in lsp_switch.items():
                lrp = lrp_of(lsp)
                if lrp in lrps and not self._is_gateway(lrp):
                    _nb("--may-exist", "ls-lb-add", sw, lb_name)

    @staticmethod
    def _is_gateway(lrp: str) -> bool:
        return any(_nb("get", "logical_router_port", lrp, column) != "[]" for column in ("gateway_chassis", "ha_chassis_group"))

    @staticmethod
    def _has(lrp: str, address: str) -> bool:
        """The network of a router port has the address."""
        return any(ipaddress.ip_address(address) in ipaddress.ip_interface(n).network for n in json.loads(_nb("get", "logical_router_port", lrp, "networks")))

    def repair_health_checks(self, lb: dict, listeners: list[dict]) -> None:
        """Point the health checks of an NLB that exists at the ports of its members, and put it on the routers that it has to be on. Nothing
        else of it is touched, so no connection breaks."""
        have = _balancers()
        for ls in listeners:
            name = _name(ls["id"])
            pool = next((p for p in ls["pools"] if p["id"] == ls["default_pool_id"]), None)
            if name in have and lb.get("vip_switch"):
                try:
                    self._attach(lb["vip_switch"], name, lb["vip_address"])
                except RuntimeError as exc:   # best-effort: the others have to get their turn
                    log.warning("routers of %s: %s", name, exc)
            if name not in have or not pool or not pool.get("health_monitor"):
                continue
            want = {m["address"]: f"{m['port_name']}:{lb['vip_address']}" for m in pool["members"] if m.get("port_name")}
            if (have[name]["ip_port_mappings"] or {}) != want:
                _nb("clear", "load_balancer", name, "ip_port_mappings",
                    *(["--", "set", "load_balancer", name, *(f"ip_port_mappings:{ip}={source}" for ip, source in want.items())] if want else []))
                log.info("health checks of %s corrected", name)

    def reconcile_attachments(self, lb: dict, listeners: list[dict]) -> None:
        if not lb.get("vip_switch"):
            return
        for ls in listeners:
            self._attach(lb["vip_switch"], _name(ls["id"]), lb["vip_address"])

    def apply(self, lb: dict, listeners: list[dict]) -> None:
        want = {}
        for ls in listeners:
            pool = next((p for p in ls["pools"] if p["id"] == ls["default_pool_id"]), None)
            backends = ",".join(f"{m['address']}:{m['protocol_port']}" for m in (pool or {"members": []})["members"]
                                if m["weight"] > 0)
            if backends:  # OVN refuses a VIP with no backend
                want[_name(ls["id"])] = (ls, pool, backends)
        for name in self._existing(lb["id"]):
            _nb("--if-exists", "lb-del", name)
        for name, (ls, pool, backends) in want.items():
            proto = "udp" if ls["protocol"] == "UDP" else "tcp"
            _nb("lb-add", name, f"{lb['vip_address']}:{ls['protocol_port']}", backends, proto)
            if lb.get("vip_floating_ip"):  # the router DNATs FIP->VIP *after* the LB match, so the FIP must be a VIP too
                _nb("set", "load_balancer", name, f"vips:\"{lb['vip_floating_ip']}:{ls['protocol_port']}\"=\"{backends}\"")
            _nb("set", "load_balancer", name, f"external_ids:cloudx_lb={lb['id']}")
            if pool["lb_algorithm"] == "SOURCE_IP":
                _nb("set", "load_balancer", name, "selection_fields=ip_src")
            hm = pool.get("health_monitor")
            if hm and hm["type"] in ("TCP", "HTTP"):
                vip = f"{lb['vip_address']}:{ls['protocol_port']}"
                _nb("--id=@hc", "create", "Load_Balancer_Health_Check", f'vip="{vip}"', f"options:interval={hm['delay']}",
                    f"options:timeout={hm['timeout']}", f"options:failure_count={hm['max_retries']}",
                    "--", "add", "Load_Balancer", name, "health_check", "@hc")
                for m in pool["members"]:
                    if m.get("port_name"):  # source ip = the VIP: ovn-controller probes from there
                        _nb("set", "load_balancer", name, f'ip_port_mappings:{m["address"]}={m["port_name"]}:{lb["vip_address"]}')
            if lb.get("vip_switch"):
                self._attach(lb["vip_switch"], name, lb["vip_address"])

    def delete(self, lb: dict) -> None:
        for name in self._existing(lb["id"]):
            _nb("--if-exists", "lb-del", name)

    def health(self) -> dict:
        try:
            _nb("show")
            return {"ok": True}
        except Exception as exc:  # best-effort: report, never raise
            return {"ok": False, "error": str(exc)}
