"""networking-api: the port of a share network, and who may reach it."""
import ipaddress
import json
import logging

import requests
from fastapi import HTTPException
from shared import catalog
from shared.internal import internal_headers, on_behalf_headers
from sqlalchemy import select
from sqlalchemy.orm import Session

from .db import SessionLocal
from .models import AccessRule, Share, ShareNetwork, new_id

log = logging.getLogger("file-store-api")
OWNER, NFS = "cloudx:fileshare", 2049
AWAY = (requests.RequestException, catalog.CatalogError)


def net(method: str, path: str, caller: dict | None = None, **kw) -> dict:
    """Call networking as the internal caller; with `caller`, as that user (X-Caller-Claims), so networking judges the names it was given."""
    try:
        identity = on_behalf_headers(caller) if caller is not None else internal_headers()
    except ValueError as exc:  # the claims do not fit in the header: networking would read the call as anonymous
        raise HTTPException(400, "caller identity cannot be sent to a peer service") from exc
    headers = {**kw.pop("headers", {}), "Content-Type": "application/json", **identity}
    r = requests.request(method, f"{catalog.url('network').rstrip('/')}{path}", headers=headers, timeout=15, **kw)
    r.raise_for_status()
    return r.json() if r.content else {}


def refused(exc: Exception) -> HTTPException | None:
    """Networking's own refusal, passed on as is: 404 (`<label> not found`) for a name the caller may not use, 400 and 409 for
    a port it will not make (on a routed network: no subnet named, or a node that does not reach the segment), 413 for a quota."""
    response = getattr(exc, "response", None)
    if isinstance(exc, requests.HTTPError) and response is not None and response.status_code in (400, 404, 409, 413):
        try:
            return HTTPException(response.status_code, response.json().get("detail", "refused by networking"))
        except ValueError:
            return HTTPException(response.status_code, "not found" if response.status_code == 404 else "refused by networking")
    return None


def reason(exc: Exception) -> str:
    """For status_reason, which the owner reads."""
    no = refused(exc)
    return f"networking-api: {no.detail}" if no else "networking-api does not answer"


def _check_subnet(network: str, subnet_id: str, caller: dict) -> None:
    """The named subnet must be on the named network, which networking resolves as the caller (404 when the caller may not use it)."""
    on = net("GET", f"/networks/{network}", caller=caller)
    if net("GET", f"/subnets/{subnet_id}").get("network_id") != on.get("id"):
        raise HTTPException(404, "subnet not found")


def allocate(network: str, subnet_id: str | None, host: str, current: dict) -> dict:
    """The port of a new share network, made as the caller and closed: access rules open it. Returns the columns of the share network."""
    payload = {"name": f"fs-{new_id()}", "network": network, "device_owner": OWNER}
    if host:   # on a routed network the subnet is that of the segment this node reaches; elsewhere it changes nothing
        payload["host"] = host
    if subnet_id:
        payload["fixed_ips"] = [{"subnet_id": subnet_id}]
    port = None
    try:
        if subnet_id:
            _check_subnet(network, subnet_id, current)
        port = net("POST", "/ports", caller=current, json=payload)
        fixed = port["fixed_ips"][0]
        subnet, on = net("GET", f"/subnets/{fixed['subnet_id']}"), net("GET", f"/networks/{port['network_id']}")
        set_ingress(port["id"], [])
        return {"network_id": port["network_id"], "subnet_id": fixed["subnet_id"], "port_id": port["id"], "port_name": port.get("logical_port_name") or port["name"],
                "ip": fixed["ip_address"], "mac": port["mac_address"], "prefix": int(subnet["cidr"].split("/")[1]), "gateway": subnet.get("gateway_ip"),
                "switch": on.get("ovn_name") or on["name"], "ingress": "[]"}
    except (*AWAY, KeyError, IndexError, ValueError) as exc:
        if port:
            try:
                release(port["id"])
            except AWAY as failed:
                log.warning("port %s of a share network that was not made is still there: %s", port["id"], failed)
        if (no := refused(exc)) is not None:
            raise no from None
        log.error("share network port allocation failed: %s", exc)
        raise HTTPException(502, f"Port allocation failed: {exc}") from None


def release(port_id: str | None) -> None:
    """Gone already is gone. Raises when it stays."""
    if port_id:
        try:
            net("DELETE", f"/ports/{port_id}")
        except requests.HTTPError as exc:
            if exc.response is None or exc.response.status_code != 404:
                raise


def set_ingress(port_id: str, cidrs: list[str]) -> None:
    net("PUT", f"/internal/ports/{port_id}/ingress", json={"rules": [{"protocol": "tcp", "port": NFS, "remote_ip_prefix": c} for c in cidrs]})


def wanted_ingress(db: Session, n: ShareNetwork) -> str:
    """The addresses that may mount any share of the network, as few prefixes as they fit in."""
    rules = db.scalars(select(AccessRule.to_cidr).join(Share, Share.id == AccessRule.share_id).where(Share.share_network_id == n.id))
    return json.dumps([str(c) for c in ipaddress.collapse_addresses(ipaddress.ip_network(r) for r in rules)])


def sync_ingress(nid: str) -> None:
    """The security group of the port follows the access rules. What fails is tried again when the worker asks for its work."""
    with SessionLocal() as db:
        n = db.get(ShareNetwork, nid, with_for_update=True)   # one at a time: the last list sent is the last one written down
        if not n or n.status == "deleting" or not n.port_id or (want := wanted_ingress(db, n)) == n.ingress:
            return
        try:
            set_ingress(n.port_id, json.loads(want))
            n.ingress = want
            if n.status == "active":
                n.status_reason = None
        except AWAY as exc:
            n.status_reason = f"the access rules are not all in force: {reason(exc)}"
            log.warning("share network %s: %s", nid, n.status_reason)
        db.commit()
