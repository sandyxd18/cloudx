from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from shared import policy
from shared.auth_middleware import CurrentUser, require_user_or_internal
from shared.events import about
from sqlalchemy import select

from .. import port_forwards
from ..access import own
from ..db import DB
from ..events import _publish_net_event
from ..models import PortForwarding, Router
from ..schemas import PortForwardingIn
from ..serializers import require_floating_ip

router = APIRouter()
Changer = Annotated[dict, Depends(policy.require("networking:floating-ip:associate", require_user_or_internal))]


def _pf_to_dict(pf: PortForwarding) -> dict:
    return {
        "id": pf.id,
        "floatingip_id": pf.floatingip_id,
        "protocol": pf.protocol,
        "external_port": pf.external_port,
        "internal_port": pf.internal_port,
        "internal_port_id": pf.internal_port_id,
        "internal_ip_address": pf.internal_ip_address,
        "description": pf.description,
        "created_at": pf.created_at.isoformat(),
    }


def _event(fip, pf: PortForwarding, current: dict) -> dict:
    return {"port_forwarding_id": pf.id, "floating_ip_id": fip.id, "floating_ip": fip.floating_ip, "protocol": pf.protocol,
            "external_port": pf.external_port, "internal_ip_address": pf.internal_ip_address, "internal_port": pf.internal_port,
            **about(fip.project_id, current)}


@router.post("/floatingips/{fip_ref}/port_forwardings", status_code=201)
def create_port_forwarding(fip_ref: str, payload: PortForwardingIn, current: Changer, db: DB):
    """A port of a floating IP without a server leads to a port of a server."""
    fip = port_forwards.locked(db, own(current, require_floating_ip(db, fip_ref, current), "floating-ip"))
    if fip.port_id:
        raise HTTPException(status_code=409, detail="the floating IP belongs to a server; disassociate it first, or use another one")
    if any((r.protocol, r.external_port) == (payload.protocol, payload.external_port) for r in port_forwards.rules(db, fip)):
        raise HTTPException(status_code=409, detail=f"port forwarding already exists for {payload.protocol}:{payload.external_port}")
    port = port_forwards.destination(db, current, fip, payload.internal_port_id, payload.internal_ip_address)
    through = port_forwards.router_to(db, current, fip, port)
    pf = PortForwarding(
        floatingip_id=fip.id,
        protocol=payload.protocol,
        external_port=payload.external_port,
        internal_port=payload.internal_port,
        internal_port_id=port.id,
        internal_ip_address=port.fixed_ip,
        description=payload.description,
    )
    db.add(pf)
    port_forwards.sync(db, fip, through)
    db.commit()
    db.refresh(pf)
    _publish_net_event("network.port_forwarding.create", _event(fip, pf, current))
    return _pf_to_dict(pf)


@router.get("/floatingips/{fip_ref}/port_forwardings")
def list_port_forwardings(fip_ref: str, current: CurrentUser, db: DB):
    """List all port forwarding rules for a floating IP."""
    fip = own(current, require_floating_ip(db, fip_ref, current), "floating-ip")
    return {"port_forwardings": [_pf_to_dict(pf) for pf in port_forwards.rules(db, fip)]}


@router.get("/floatingips/{fip_ref}/port_forwardings/{pf_id}")
def show_port_forwarding(fip_ref: str, pf_id: str, current: CurrentUser, db: DB):
    """Get a specific port forwarding rule."""
    fip = own(current, require_floating_ip(db, fip_ref, current), "floating-ip")
    return _pf_to_dict(_rule(db, fip, pf_id))


def _rule(db, fip, pf_id: str) -> PortForwarding:
    pf = db.scalar(select(PortForwarding).where(PortForwarding.id == pf_id, PortForwarding.floatingip_id == fip.id))
    if not pf:
        raise HTTPException(status_code=404, detail="port forwarding not found")
    return pf


@router.delete("/floatingips/{fip_ref}/port_forwardings/{pf_id}", status_code=204)
def delete_port_forwarding(fip_ref: str, pf_id: str, current: Changer, db: DB):
    """Delete a port forwarding rule, also in OVN."""
    fip = port_forwards.locked(db, own(current, require_floating_ip(db, fip_ref, current), "floating-ip"))
    pf = _rule(db, fip, pf_id)
    gone = _event(fip, pf, current)
    db.delete(pf)
    if not fip.port_id:
        port_forwards.sync(db, fip, db.get(Router, fip.router_id) if fip.router_id else None)
    db.commit()
    _publish_net_event("network.port_forwarding.delete", gone)
