"""The other services: networking-api (addresses), compute-api (servers and nodes) and the event bus."""
import logging

import requests
from fastapi import HTTPException
from shared import catalog, segments
from shared.internal import internal_headers, on_behalf_headers

from .models import LoadBalancer, new_id

log = logging.getLogger("load-balancer-api")
OWNER, SIDE = "cloudx:loadbalancer", "cloudx:loadbalancer:side"
PORT_TIMEOUT = 60   # seconds: networking makes a port with several calls to OVN, each of which may wait for its turn
_rpc = None


def net(method: str, path: str, caller: dict | None = None, **kw) -> dict:
    """Call networking as the internal caller; with `caller`, as that user (X-Caller-Claims), so networking judges the names it was given."""
    try:
        identity = on_behalf_headers(caller) if caller is not None else internal_headers()
    except ValueError as exc:  # the claims do not fit in the header: networking would read the call as anonymous
        raise HTTPException(400, "caller identity cannot be sent to a peer service") from exc
    headers = {**kw.pop("headers", {}), "Content-Type": "application/json", **identity}
    r = requests.request(method, f"{catalog.url('network').rstrip('/')}{path}", headers=headers, timeout=kw.pop("timeout", 15), **kw)
    r.raise_for_status()
    return r.json() if r.content else {}


def as_project(project_id: str) -> dict:
    """The identity for what a load balancer needs after the request that made it: a member of its project, with the project's quotas."""
    return {"sub": "load-balancer", "username": "load-balancer", "role": "member", "roles": ["member"], "project_id": project_id, "scope_type": "project"}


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
    """For status_reason, which the owner of the load balancer reads."""
    if (no := refused(exc)) is not None:
        return f"networking-api: {no.detail}"
    if isinstance(exc, (requests.RequestException, catalog.CatalogError)):
        return "networking-api does not answer"
    return str(getattr(exc, "detail", exc)) or type(exc).__name__


def check_subnet(network: str, subnet: str, caller: dict) -> str:
    """The id of the named subnet, which must be on the named network. Networking resolves both as the caller (404 when the caller may not use it)."""
    on, found = net("GET", f"/networks/{network}", caller=caller), net("GET", f"/subnets/{subnet}", caller=caller)
    if found.get("network_id") != on.get("id"):
        raise HTTPException(404, "subnet not found")
    return found["id"]


def segment_hosts(network: str, subnet_id: str | None, caller: dict) -> list[str] | None:
    """The nodes that reach the segment of the VIP's network (or of its named subnet), None when it is not routed. The
    network is looked up as the caller: its name is only unique in the caller's project."""
    params = [("subnet", check_subnet(network, subnet_id, caller))] if subnet_id else [("network", net("GET", f"/networks/{network}", caller=caller)["id"])]
    return segments.ask(net, params)


def _give_back(port: str) -> None:
    """By its id, or by its name, which no other port has."""
    try:
        remove(f"/ports/{port}")
    except Exception as exc:
        log.warning("port %s of a load balancer that was not made is still there: %s", port, exc)


def allocate_vip(network_id: str, subnet_id: str | None, current: dict, host: str | None = None) -> dict:
    """Allocate the VIP port as the caller and look up what the data plane needs to answer for it (switch, mask, gateway).
    `host`, the node of an ALB: on a routed network the VIP takes the subnet of the segment that node reaches."""
    port, asked = None, None
    try:
        payload = {"name": f"lb-vip-{new_id()}", "network": network_id, "device_owner": OWNER}
        if host:
            payload["host"] = host
        if subnet_id:
            payload["fixed_ips"] = [{"subnet_id": check_subnet(network_id, subnet_id, current)}]
        asked = payload["name"]
        port = net("POST", "/ports", caller=current, json=payload, timeout=PORT_TIMEOUT)
        fixed = next((ip for ip in port["fixed_ips"] if ip.get("subnet_id")), None)
        if not fixed:
            raise HTTPException(400, "the network gives no IPv4 address; a load balancer needs one")
        subnet = net("GET", f"/subnets/{fixed['subnet_id']}")
        on = net("GET", f"/networks/{port['network_id']}")
        # the logical switch; an older networking-api shows no ovn_name, and its switches are named as the network
        return {**port, "ip": fixed["ip_address"], "switch": on.get("ovn_name") or on["name"],
                "prefix": int(subnet["cidr"].split("/")[1]), "gateway": subnet.get("gateway_ip")}
    except Exception as exc:
        if port or (asked and refused(exc) is None):   # without an answer it can have been made all the same
            _give_back(port["id"] if port else asked)
        if isinstance(exc, HTTPException):
            raise
        if (no := refused(exc)) is not None:
            raise no from None
        log.error("VIP allocation failed: %s", exc)
        raise HTTPException(status_code=502, detail=f"VIP allocation failed: {exc}")


def remove(path: str) -> None:
    """Gone already is gone."""
    try:
        net("DELETE", path)
    except requests.HTTPError as exc:
        if exc.response is None or exc.response.status_code != 404:
            raise


def release(lb: LoadBalancer) -> None:
    """The floating IP and the port of a load balancer. Raises when one of them stays."""
    if lb.vip_floating_ip_id:
        remove(f"/floating-ips/{lb.vip_floating_ip_id}")
    if lb.vip_port_id:
        remove(f"/ports/{lb.vip_port_id}")


def ports_by_ip() -> dict[str, list[dict]]:
    """fixed ip -> the ports of every project that have it."""
    out: dict[str, list[dict]] = {}
    for p in net("GET", "/ports").get("items", []):
        if p.get("fixed_ip") and p.get("logical_port_name"):
            out.setdefault(p["fixed_ip"], []).append(p)
    return out


def server_group_members(server_group_id: str, project_id: str) -> list[dict]:
    """The servers of a server group that belong to `project_id`. 503 when compute-api does not answer: "none" would empty the pool."""
    try:
        r = requests.get(f"{catalog.url('compute').rstrip('/')}/servers", params={"server_group_id": server_group_id, "limit": 1000},
                         headers=internal_headers(), timeout=10)
        r.raise_for_status()
        return [{"instance_id": s["id"], "address": address, "name": s.get("name")} for s in r.json().get("items", [])
                if s.get("project_id") == project_id and (address := s.get("fixed_ip") or s.get("ip_address"))]
    except Exception as exc:
        log.error("Failed to fetch server group members: %s", exc)
        raise HTTPException(status_code=503, detail="compute-api did not list the servers of the group, nothing was changed; try again") from None


def _compute_services() -> list[dict]:
    try:
        r = requests.get(f"{catalog.url('compute').rstrip('/')}/os-services", headers=internal_headers(), timeout=10)
        r.raise_for_status()
        return r.json().get("services", [])
    except Exception as exc:
        log.warning("could not list the compute nodes: %s", exc)
        return []


def compute_hosts() -> list[str]:
    """The nodes that are enabled; empty when compute-api does not say."""
    return [s["host"] for s in _compute_services() if s.get("status") == "enabled" and not s.get("forced_down")]


def draining() -> set[str]:
    """The nodes that are being emptied: `cloudx host drain` and the dashboard disable them with this reason."""
    return {s["host"] for s in _compute_services() if s.get("status") == "disabled" and s.get("disabled_reason") == "drain"}


def publish_event(event_type: str, payload: dict) -> None:
    """Never raises: a broker that is away does not fail a load balancer."""
    global _rpc
    try:
        if _rpc is None:
            from shared.rpc import RPCClient
            _rpc = RPCClient()
        _rpc.publish_event(event_type, payload)
    except Exception as exc:
        log.warning("event %s not sent: %s", event_type, exc)
