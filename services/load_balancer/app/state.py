"""What the API shows of a load balancer, and the tree of it that the OVN driver and lb-worker make true."""
import logging
from datetime import timedelta

from cryptography import x509
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import keys
from .models import PAIR, CheckPort, HealthMonitor, L7Policy, L7Rule, LBCertificate, LBStatistic, Listener, LoadBalancer, Member, Pool, now

log = logging.getLogger("load-balancer-api")
NODE_DIR = "/var/lib/cloudx/lb"   # where lb-worker keeps the files of a load balancer, on its own node
POLICY_FIELDS = ("name", "action", "position", "redirect_pool_id", "redirect_url", "redirect_prefix", "redirect_http_code", "admin_state_up")
RULE_FIELDS = ("type", "compare_type", "value", "key", "invert", "admin_state_up")
LISTENER_OPTIONS = ("connection_limit", "timeout_client", "timeout_connect", "timeout_server", "insert_headers", "allowed_cidrs", "sni_certificate_ids", "tls_min_version",
                    "tls_ciphers", "http2")
MEMBER_FIELDS = ("name", "instance_id", "address", "protocol_port", "weight", "backup", "monitor_address", "monitor_port", "operating_status")
MONITOR_FIELDS = ("type", "delay", "timeout", "max_retries", "url_path", "http_method", "expected_codes")


def _pick(row, *fields: str) -> dict:
    return {f: getattr(row, f) for f in fields}


def _at(row) -> str | None:
    return row.created_at.isoformat() if row.created_at else None


def lb_view(lb: LoadBalancer) -> dict:
    return {**_pick(lb, "id", "name", "project_id", "lb_type", "vip_address", "vip_network_id", "vip_port_id", "vip_floating_ip_id", "vip_floating_ip", "vip_mac",
                    "vip_port_name", "vip_switch", "vip_prefix", "vip_gateway", "host", "provisioning_status", "operating_status", "status_reason", "revision"),
            "managed_security_group": lb.managed_security_group if lb.lb_type == "ALB" else None,   # of an NLB those of the members decide
            "topology": lb.topology if lb.lb_type == "ALB" else None,   # an NLB runs on every node
            # the members see the connections come from these addresses, not from the VIP
            "sides": [{"host": s.host, "address": s.address, "role": "ACTIVE" if s.host == lb.host else "STANDBY", "error": s.error} for s in lb.sides] if lb.topology == PAIR else [],
            "created_at": _at(lb)}


def node_view(lb: LoadBalancer, host: str, give_away: str | None) -> dict | None:
    """What lb-worker on `host` has to know of it; None: it is not (yet) for this node."""
    if lb.topology != PAIR:
        return lb_view(lb) if lb.host == host else None
    if not lb.sides or not all(s.port_id for s in lb.sides):   # it gets its second side: until then the first goes on as it is
        return {**lb_view(lb), "revision": lb.applied_revision} if lb.host == host and lb.applied_revision else None
    view = {s.host: {**_pick(s, "id", "host", "port_name", "mac", "address"), "priority": 110 - 10 * i} for i, s in enumerate(lb.sides)}
    side = view.pop(host, None)
    return side and {**lb_view(lb), "side": side, "peer": next(iter(view.values())), "give_away": give_away}


# ── Statistics ────────────────────────────────────────────────────────────────

COUNTERS = ("total_connections", "requests", "errors", "bytes_in", "bytes_out")
FRESH = timedelta(seconds=90)   # a node says every 30 s how many connections are open


def statistics(db: Session, lb: LoadBalancer) -> dict:
    """What haproxy counted since each of them was made. OVN counts nothing, so of an NLB there is only the health of its members."""
    counted: dict[str, dict] = {}
    for row in db.scalars(select(LBStatistic).where(LBStatistic.load_balancer_id == lb.id)):
        total = counted.setdefault(row.object_id, dict.fromkeys(("active_connections", *COUNTERS), 0))
        for c in COUNTERS:
            total[c] += getattr(row, c)
        total["active_connections"] += row.active_connections if row.updated_at > now() - FRESH else 0
    none = dict.fromkeys(("active_connections", *COUNTERS), 0 if lb.lb_type == "ALB" else None)
    listeners = db.scalars(select(Listener).where(Listener.load_balancer_id == lb.id).order_by(Listener.created_at, Listener.id)).all()
    members = db.scalars(select(Member).join(Pool, Pool.id == Member.pool_id).where(Pool.load_balancer_id == lb.id).order_by(Member.created_at, Member.id)).all()
    return {"id": lb.id, **none, **counted.get(lb.id, {}),
            "listeners": [{**_pick(x, "id", "name", "protocol", "protocol_port"), **none, **counted.get(x.id, {})} for x in listeners],
            "members": [{**_pick(x, "id", "pool_id", "name", "address", "protocol_port", "operating_status"), **none, **counted.get(x.id, {})} for x in members]}


def _crl_next_update(pem: str | None) -> str | None:
    try:
        due = x509.load_pem_x509_crl(pem.encode()).next_update_utc if pem else None
    except ValueError:
        return None
    return due.isoformat() if due else None


def certificate(db: Session, lb_id: str, cert_id: str) -> LBCertificate | None:
    return db.scalar(select(LBCertificate).where(LBCertificate.id == cert_id, LBCertificate.load_balancer_id == lb_id))


def certificate_ids(ls: Listener) -> list[str]:
    """The certificates that a listener serves; the first is for clients that name no other."""
    return list(dict.fromkeys(filter(None, [ls.certificate_id, *(ls.sni_certificate_ids or [])])))


def _tls(ls: Listener) -> dict:
    """The defaults of an HTTPS listener, said."""
    return {"tls_min_version": ls.tls_min_version or "1.2", "http2": ls.http2 is not False} if ls.certificate_id else {}


def listener_view(ls: Listener) -> dict:
    return {**_pick(ls, "id", "load_balancer_id", "name", "protocol", "protocol_port", "default_pool_id", "certificate_id", "client_authentication", *LISTENER_OPTIONS), **_tls(ls),
            "has_client_crl": bool(ls.client_crl_pem), "client_crl_next_update": _crl_next_update(ls.client_crl_pem), "created_at": _at(ls)}


def _served(db: Session, ls: Listener) -> list[dict]:
    """The certificate files of a listener, on the node. A new content is a new file, so what haproxy runs is never overwritten."""
    out = []
    for cert_id in certificate_ids(ls):
        if cert := certificate(db, ls.load_balancer_id, cert_id):
            digest = keys.facts(cert)["digest"]
            out.append({"id": cert.id, "digest": digest, "path": f"{NODE_DIR}/{ls.load_balancer_id}/{cert.id}-{digest[:12]}.pem"})
        elif cert_id == ls.certificate_id:
            return []
    return out


def _old_worker(db: Session, ls: Listener) -> str | None:
    """The key for an lb-worker from before 2.0, which does not ask for it. While key-manager is away it goes on with the file it has."""
    try:
        return keys.file_of(certificate(db, ls.load_balancer_id, ls.certificate_id))
    except HTTPException as exc:
        log.warning("listener %s: %s", ls.id, exc.detail)
        return None


def _files(db: Session, ls: Listener, with_pem: bool, with_keys: bool = False) -> dict:
    """The paths of a listener's PEM files on the node; the PEM itself only goes to lb-worker, which asks for the certificates one by one."""
    served = _served(db, ls)
    crl = ls.client_crl_pem if ls.client_ca_pem else None
    own = f"{NODE_DIR}/{ls.load_balancer_id}"
    out = {"certificates": served, "ssl_cert_path": served[0]["path"] if served else None, "client_ca_path": f"{own}/{ls.id}-ca.pem" if ls.client_ca_pem else None,
           "client_crl_path": f"{own}/{ls.id}-crl.pem" if crl else None}
    if with_pem:
        pem = {"ssl_pem": _old_worker(db, ls) if served and with_keys else None, "client_ca_pem": ls.client_ca_pem, "client_crl_pem": crl}
        out.update({k: v for k, v in pem.items() if v})
    return out


def pool_view(pool: Pool) -> dict:
    return {**_pick(pool, "id", "load_balancer_id", "listener_id", "name", "protocol", "lb_algorithm", "server_group_id", "protocol_port", "session_persistence",
                    "proxy_protocol", "member_tls", "member_tls_name"), "has_member_ca": bool(pool.member_ca_pem), "created_at": _at(pool)}


def _pool_files(pool: Pool, with_pem: bool) -> dict:
    if not pool.member_ca_pem:
        return {}
    return {"member_ca_path": f"{NODE_DIR}/{pool.load_balancer_id}/{pool.id}-ca.pem", **({"member_ca_pem": pool.member_ca_pem} if with_pem else {})}


def member_view(m: Member) -> dict:
    return _pick(m, "id", "pool_id", *MEMBER_FIELDS)


def monitor_view(hm: HealthMonitor) -> dict:
    return _pick(hm, "id", "pool_id", *MONITOR_FIELDS)


def rule_view(r: L7Rule) -> dict:
    return _pick(r, "id", "policy_id", *RULE_FIELDS)


def policy_view(db: Session, p: L7Policy) -> dict:
    return {**_pick(p, "id", "listener_id", *POLICY_FIELDS), "rules": [rule_view(r) for r in db.scalars(select(L7Rule).where(L7Rule.policy_id == p.id))]}


def members_of(db: Session, pool_id: str) -> list[Member]:
    return list(db.scalars(select(Member).where(Member.pool_id == pool_id).order_by(Member.created_at, Member.id)))


def monitor_of(db: Session, pool_id: str) -> HealthMonitor | None:
    return db.scalar(select(HealthMonitor).where(HealthMonitor.pool_id == pool_id).order_by(HealthMonitor.created_at).limit(1))


def _port_of(lb: LoadBalancer, m: Member, ports: dict[str, list[dict]]) -> dict | None:
    """The port that a member lives on, which is what OVN's health checks probe: the one with its address on the VIP's network, else
    the only one of the load balancer's project. None when that is not clear: such a member is not checked."""
    vip_network = next((p.get("network_id") for p in ports.get(lb.vip_address or "", []) if p.get("id") == lb.vip_port_id), lb.vip_network_id)
    found = ports.get(m.address, [])
    near = [p for p in found if p.get("network_id") == vip_network] or [p for p in found if p.get("project_id") == lb.project_id]
    if len(near) > 1 and m.instance_id:
        near = [p for p in near if p.get("device_id") == m.instance_id]
    return near[0] if len(near) == 1 else None


def _on_ovn(db: Session, lb: LoadBalancer, tree: list[dict], ports: dict[str, list[dict]]) -> None:
    """Of an NLB: the logical port and the subnet of each member, and the address that OVN checks it from."""
    sources = dict(db.execute(select(CheckPort.subnet_id, CheckPort.address).where(CheckPort.load_balancer_id == lb.id)).all())
    for pool in (p for ls in tree for p in ls["pools"]):
        for m in pool["members"]:
            port = _port_of(lb, db.get(Member, m["id"]), ports) or {}
            subnet = next((f["subnet_id"] for f in port.get("fixed_ips") or [] if f.get("ip_address") == m["address"]), None)
            m.update(port_name=port.get("logical_port_name"), network_id=port.get("network_id"), subnet_id=subnet, check_from=sources.get(subnet))


def tree(db: Session, lb: LoadBalancer, ports: dict[str, list[dict]] | None = None, with_pem: bool = False, with_keys: bool = False) -> list[dict]:
    """The listeners of a load balancer, each with the pools it leads to and its L7 policies. `ports`, for an NLB: see peers.ports_by_ip."""
    out = []
    pools = {p.id: p for p in db.scalars(select(Pool).where(Pool.load_balancer_id == lb.id))}
    for ls in db.scalars(select(Listener).where(Listener.load_balancer_id == lb.id).order_by(Listener.created_at, Listener.id)):
        d = {**listener_view(ls), **_files(db, ls, with_pem, with_keys), "pools": [], "policies": []}
        if lb.lb_type == "ALB" and ls.protocol == "HTTPS" and ls.certificate_id and not d["ssl_cert_path"]:
            continue   # its certificate is not this load balancer's: neither that key nor plain HTTP on this port
        wanted = [ls.default_pool_id]
        for pol in db.scalars(select(L7Policy).where(L7Policy.listener_id == ls.id, L7Policy.admin_state_up).order_by(L7Policy.position, L7Policy.created_at)):
            rules = db.scalars(select(L7Rule).where(L7Rule.policy_id == pol.id, L7Rule.admin_state_up).order_by(L7Rule.created_at, L7Rule.id))
            d["policies"].append({**_pick(pol, *POLICY_FIELDS), "rules": [rule_view(r) for r in rules]})
            wanted.append(pol.redirect_pool_id)
        for p in (pools[i] for i in dict.fromkeys(wanted) if i in pools):
            hm = monitor_of(db, p.id)
            d["pools"].append({**pool_view(p), **_pool_files(p, with_pem), "members": [member_view(m) for m in members_of(db, p.id)], "health_monitor": monitor_view(hm) if hm else None})
        out.append(d)
    if ports is not None:
        _on_ovn(db, lb, out, ports)
    return out
