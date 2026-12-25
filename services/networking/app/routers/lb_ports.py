"""For load-balancer-api and file-store-api: what the port of a load balancer or of a file share network needs (see ../lb_ports.py)."""
import ipaddress
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, field_validator, model_validator
from shared.auth_middleware import InternalAuth
from sqlalchemy.orm import Session

from .. import lb_ports
from ..db import DB
from ..models import Port
from ..serializers import port_to_dict, require_by_ref

router = APIRouter()


class IngressRule(BaseModel):
    protocol: Literal["tcp", "udp", "vrrp"]
    port: int = Field(default=0, ge=1, le=65535)   # vrrp has none
    remote_ip_prefix: str

    @field_validator("remote_ip_prefix")
    @classmethod
    def _prefix(cls, value: str) -> str:
        return str(ipaddress.ip_network(value, strict=False))

    @model_validator(mode="after")
    def _has_port(self):
        if bool(self.port) == (self.protocol == "vrrp"):
            raise ValueError("tcp and udp have a port, vrrp has none")
        return self


class ChassisIn(BaseModel):
    chassis: str | None = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,252}$")


class VirtualIn(BaseModel):
    virtual: bool


class IngressIn(BaseModel):
    rules: list[IngressRule] = Field(max_length=2000)


def _vip(db: Session, ref: str, side: bool = False) -> Port:
    port = require_by_ref(db, Port, ref, "port")
    if port.device_owner not in (lb_ports.OWNER, lb_ports.LEG_OWNER, *([lb_ports.SIDE_OWNER] if side else [])):
        raise HTTPException(status_code=409, detail=f"port {port.id} is not the address of a load balancer")
    return port


@router.put("/internal/ports/{ref}/router-leg", dependencies=[InternalAuth])
def make_router_leg(ref: str, db: DB):
    """NLB: OVN answers for the address on every node. Again: puts it right."""
    port = _vip(db, ref)
    lb_ports.make_leg(db, port)
    return port_to_dict(db, port)


@router.put("/internal/ports/{ref}/ingress", dependencies=[InternalAuth])
def set_ingress(ref: str, payload: IngressIn, db: DB):
    """ALB, and file shares: who may reach which port of the address."""
    port = require_by_ref(db, Port, ref, "port")
    if port.device_owner != lb_ports.FILE_OWNER:
        port = _vip(db, ref)
    lb_ports.require_free(port)
    lb_ports.set_ingress(db, port, [(r.protocol, r.port, r.remote_ip_prefix) for r in payload.rules])
    return port_to_dict(db, port)


@router.put("/internal/ports/{ref}/virtual", dependencies=[InternalAuth])
def set_virtual(ref: str, payload: VirtualIn, db: DB):
    """ALB on two nodes: the address moves between the ports that are its sides now. False: it is on one node, as any port."""
    port = _vip(db, ref)
    lb_ports.require_free(port)
    lb_ports.make_virtual(db, port) if payload.virtual else lb_ports.make_plain(port)
    return port_to_dict(db, port)


@router.put("/internal/ports/{ref}/chassis", dependencies=[InternalAuth])
def set_chassis(ref: str, payload: ChassisIn, db: DB):
    """ALB, and file shares: the only node that answers for the address, null for any. After a move the old node may still have it, when
    just its worker stopped."""
    port = require_by_ref(db, Port, ref, "port")
    if port.device_owner != lb_ports.FILE_OWNER:
        port = _vip(db, ref, side=True)
    if port.device_owner != lb_ports.SIDE_OWNER:
        lb_ports.require_free(port)
    lb_ports.set_chassis(port, payload.chassis)
    return port_to_dict(db, port)
