"""What a load balancer can do with a request. Refused here, with the reason: one line that HAProxy or OVN does not take keeps every
other change of the load balancer out, and an option that is taken and does nothing is worse than none."""
import ipaddress

from fastapi import HTTPException

from .models import Listener, LoadBalancer, Pool
from .schemas import TLS13

HTTP = ("HTTP", "HTTPS")
ALB_ONLY = {
    "certificate_id": "it passes TLS on to its members",
    "client_ca_pem": "it passes TLS on to its members",
    "connection_limit": "OVN counts no connections",
    "timeout_client": "OVN has no timeouts", "timeout_connect": "OVN has no timeouts", "timeout_server": "OVN has no timeouts",
    "insert_headers": "it does not read what it passes on",
    "allowed_cidrs": "its members see the address of the client, so their security groups decide",
    "member_tls": "it passes on what the client sends",
    "proxy_protocol": "its members see the address of the client anyway",
    "session_persistence": "use lb_algorithm SOURCE_IP, which keeps a client on its member",
    "backup": "OVN has no backup members",
    "monitor_address": "OVN checks the address and the port that get the traffic", "monitor_port": "OVN checks the address and the port that get the traffic",
}


def bad(detail: str) -> HTTPException:
    return HTTPException(400, detail)


def _alb_only(lb: LoadBalancer, values: dict) -> None:
    for field, why in ALB_ONLY.items():
        if lb.lb_type == "NLB" and values.get(field):
            raise bad(f"{field} needs an ALB. An NLB cannot do it: {why}")


def _tls(lb: LoadBalancer, v: dict) -> None:
    for field in ("sni_certificate_ids", "tls_min_version", "tls_ciphers", "http2"):
        if v.get(field) is not None and (lb.lb_type == "NLB" or v["protocol"] != "HTTPS"):
            raise bad(f"{field} needs an HTTPS listener of an ALB")
    for_12 = [c for c in v.get("tls_ciphers") or [] if c not in TLS13]
    if v.get("tls_min_version") == "1.3" and for_12:
        raise bad(f"tls_ciphers: {', '.join(for_12)} is for TLS 1.2, and tls_min_version is 1.3")
    if v.get("tls_min_version") != "1.3" and v.get("tls_ciphers") and not for_12:
        raise bad("tls_ciphers has none for TLS 1.2: add one, or set tls_min_version 1.3")


def listener(lb: LoadBalancer, v: dict) -> None:
    """`v`: the listener as it will be."""
    _alb_only(lb, v)
    if lb.lb_type == "ALB" and v["protocol"] == "UDP":
        raise bad("UDP needs an NLB")
    if lb.lb_type == "ALB" and v["protocol"] == "HTTPS" and not v.get("certificate_id"):
        raise bad("an HTTPS listener of an ALB needs certificate_id")
    if v["protocol"] != "HTTPS" and v.get("certificate_id"):
        raise bad("certificate_id needs protocol HTTPS")
    _tls(lb, v)
    if v.get("insert_headers") and v["protocol"] not in HTTP:
        raise bad("insert_headers needs protocol HTTP or HTTPS")
    if any(ipaddress.ip_network(c).version != _version(lb) for c in v.get("allowed_cidrs") or []):
        raise bad(f"allowed_cidrs: the load balancer has an IPv{_version(lb)} address")


def pool(lb: LoadBalancer, protocol: str, v: dict) -> None:
    _alb_only(lb, v)
    if lb.lb_type == "NLB" and v.get("lb_algorithm") == "LEAST_CONNECTIONS":
        raise bad("LEAST_CONNECTIONS needs an ALB: OVN counts no connections")
    if (v.get("session_persistence") or {}).get("type") == "COOKIE" and protocol not in HTTP:
        raise bad("session_persistence COOKIE needs an HTTP or HTTPS listener")
    if not v.get("member_tls") and (v.get("member_ca_pem") or v.get("member_tls_name")):
        raise bad("member_ca_pem and member_tls_name need member_tls")


def _version(lb: LoadBalancer) -> int:
    return ipaddress.ip_address(lb.vip_address).version if lb.vip_address else 4


def member(lb: LoadBalancer, v: dict) -> None:
    _alb_only(lb, v)
    if lb.lb_type == "NLB" and v.get("weight", 1) > 1:
        raise bad("OVN knows no weights: a member of an NLB has weight 1, or 0 to get no new connections")
    for field in ("address", "monitor_address"):
        if v.get(field) and ipaddress.ip_address(v[field]).version != _version(lb):
            raise bad(f"{field}: the load balancer has an IPv{_version(lb)} address")
    if v.get("address") == lb.vip_address:
        raise bad("the load balancer cannot be a member of itself")


def monitor(lb: LoadBalancer, of: Pool, kind: str) -> None:
    can = ("TCP", "HTTP", "HTTPS") if lb.lb_type == "ALB" else ("UDP",) if of.protocol == "UDP" else ("TCP",)
    if kind not in can:
        why = "" if lb.lb_type == "ALB" else ": OVN only sees whether the port answers"
        raise bad(f"this pool takes a monitor of type {' or '.join(can)}{why}")


def serves(ls: Listener) -> str:
    """Two listeners may share a port number only when one of them is UDP."""
    return f"{'UDP' if ls.protocol == 'UDP' else 'TCP'}/{ls.protocol_port}"
