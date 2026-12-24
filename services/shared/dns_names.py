"""Automatic platform names (AWS style) and the best-effort client other services use to register them in dns-api."""
import ipaddress
import logging
import os
import re
import unicodedata

import requests

from shared import catalog
from shared.internal import internal_headers

log = logging.getLogger("dns-names")


def slug(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "-", s).strip("-")[:40].strip("-") or "x"


def fip_fqdn(ip: str, base: str) -> str:
    return f"{ip.replace('.', '-').replace(':', '-')}.compute.{base}"


def fip_records(fip: dict, base: str, reverse: list[str] | None = None) -> list[dict]:
    """The name of a floating IP, and the way back from its address (PTR): the name that its owner gave it, else the automatic one.
    `reverse`: the reverse zones there are; None when the caller does not know."""
    ip = fip.get("floating_ip_address")
    if not ip:
        return []
    name, back = fip_fqdn(ip, base), ipaddress.ip_address(ip).reverse_pointer
    out = [{"owner": f"floating_ip:{fip['id']}", "project_id": fip.get("project_id"), "scope": "public", "type": "A", "fqdn": name, "records": [ip]}]
    if reverse is None or any(back.endswith("." + z) for z in reverse):
        out.append({"owner": f"floating_ip_ptr:{fip['id']}", "project_id": fip.get("project_id"), "scope": "reverse", "type": "PTR", "fqdn": back,
                    "records": [f"{fip.get('ptr') or name}."]})
    return out


def lb_fqdn(name: str, lb_id: str, base: str) -> str:
    return f"{slug(name)}-{lb_id[:6]}.elb.{base}"


def bucket_fqdn(bucket: str, project_id: str, base: str) -> str:
    return f"{slug(bucket)}-{project_id[:8]}.s3.{base}"


def internal_fqdn(name: str, project: str, base: str) -> str:
    return f"{slug(name)}.{slug(project)}.internal.{base}"


def host_label(name: str) -> str | None:
    """A server's name as one DNS label, as Nova makes a host name of it; None when nothing usable is left."""
    s = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9-]+", "-", s).strip("-")[:63].strip("-") or None


def port_records(port: dict) -> list[dict]:
    """The records of a port with a dns_name on a network with a dns_domain, in a zone of the port's project (scope "user")."""
    if not (port.get("dns_name") and port.get("dns_domain") and port.get("project_id")):
        return []
    return [{"owner": f"{kind}:{port['id']}", "project_id": port["project_id"], "scope": "user", "type": rtype,
             "fqdn": f"{port['dns_name'].lower()}.{port['dns_domain']}", "records": [port[key]]}
            for kind, rtype, key in (("port", "A", "fixed_ip"), ("port_v6", "AAAA", "ipv6_address")) if port.get(key)]


def base() -> str:
    return os.getenv("DNS_PLATFORM_DOMAIN", "cloud.lab").strip().lower().rstrip(".")


def public_addresses() -> list[str]:
    """Of the public name servers: ns1, ns2 and so on."""
    return [str(ipaddress.IPv4Address(x.strip())) for x in os.getenv("DNS_PUBLIC_ADDRESS", "").split(",") if x.strip()] or ["172.20.0.120"]


def bucket_address() -> str:
    """Where the names of buckets lead to: the S3 endpoint."""
    return os.getenv("DNS_S3_ADDRESS", "").strip() or public_addresses()[0]


def _url() -> str:
    return catalog.url("dns").rstrip("/")


def register(owner: str, project_id: str, fqdn: str, rtype: str, records: list[str], scope: str = "public") -> None:
    """Create or replace the record owned by `owner` (e.g. 'floating_ip:<id>'). Never raises: DNS must not fail a create."""
    try:
        r = requests.post(f"{_url()}/internal/records", headers=internal_headers(), timeout=3, json={
            "owner": owner, "project_id": project_id, "fqdn": fqdn, "type": rtype, "records": records, "scope": scope,
        })
        if not (scope == "reverse" and r.status_code == 404):   # a cloud without reverse zones
            r.raise_for_status()
    except Exception as exc:  # best-effort: the dns sweep repairs a missed registration
        log.warning("dns register %s failed: %s", owner, exc)


def unregister(owner: str) -> None:
    try:
        requests.delete(f"{_url()}/internal/records", params={"owner": owner}, headers=internal_headers(), timeout=3).raise_for_status()
    except Exception as exc:  # best-effort: the dns sweep removes orphans
        log.warning("dns unregister %s failed: %s", owner, exc)
