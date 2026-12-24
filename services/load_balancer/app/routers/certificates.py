"""Certificates of a load balancer. The API never shows a private key."""
import logging

from fastapi import APIRouter, HTTPException
from sqlalchemy import select

from .. import keys, state
from ..access import Caller, changes, lb_of, save
from ..db import DB
from ..models import LBCertificate, Listener, LoadBalancer, new_id
from ..schemas import CertificateIn, CertificateUpdate

router = APIRouter(prefix="/load-balancers/{ref}/certificates")
log = logging.getLogger("load-balancer-api")


def _of(db, lb: LoadBalancer, cert_id: str, change: bool = False) -> LBCertificate:
    """`change`: locked until the commit; the controller may be moving its key to key-manager."""
    cert = state.certificate(db, lb.id, cert_id)
    if cert and change:
        cert = db.get(LBCertificate, cert.id, with_for_update=True, populate_existing=True)
    if not cert:
        raise HTTPException(404, "certificate not found")
    return cert


def _users(db, lb: LoadBalancer) -> dict[str, list[str]]:
    """certificate id -> the listeners that serve it"""
    out: dict[str, list[str]] = {}
    for ls in db.scalars(select(Listener).where(Listener.load_balancer_id == lb.id).order_by(Listener.created_at, Listener.id)):
        for cert_id in state.certificate_ids(ls):
            out.setdefault(cert_id, []).append(ls.id)
    return out


def _view(cert: LBCertificate, users: dict[str, list[str]]) -> dict:
    known = keys.facts(cert)
    return {"id": cert.id, "name": cert.name, "container_id": cert.container_id, "dns_names": known["dns_names"],
            "not_after": known["not_after"].isoformat() if known["not_after"] else None, "listeners": users.get(cert.id, []), "created_at": cert.created_at.isoformat()}


def _get(cert_id: str, name: str | None, payload: CertificateUpdate, lb: LoadBalancer, current: dict) -> dict:
    """The columns of the certificate in the request, which key-manager has from here on. `let_go` when they are not stored."""
    if payload.container_id:
        theirs, columns = keys.use(cert_id, payload.container_id, current)
        return {**columns, "name": name or theirs}
    return {**keys.store(cert_id, name, lb.project_id, current.get("sub"), payload.pair()), "name": name}


def _let_go(cert_id: str, columns: dict) -> None:
    """It is not worth failing for: what stays is a consumer that its owner can remove."""
    try:
        keys.let_go(cert_id, columns["container_id"], columns["stored"])
    except HTTPException as exc:
        log.warning("certificate %s: container %s is still in use in key-manager: %s", cert_id, columns["container_id"], exc.detail)


@router.post("", status_code=201)
def upload_certificate(ref: str, payload: CertificateIn, current: Caller("certificate:create"), db: DB):
    lb, cert_id = lb_of(db, current, ref), new_id()
    columns = _get(cert_id, payload.name, payload, lb, current)
    try:
        lb = lb_of(db, current, ref, change=True)
        cert = LBCertificate(id=cert_id, load_balancer_id=lb.id, **columns)
        db.add(cert)
        db.commit()
    except Exception:
        _let_go(cert_id, columns)
        raise
    return _view(cert, {})


@router.get("")
def list_certificates(ref: str, current: Caller("certificate:list"), db: DB):
    lb = lb_of(db, current, ref)
    users = _users(db, lb)
    rows = db.scalars(select(LBCertificate).where(LBCertificate.load_balancer_id == lb.id).order_by(LBCertificate.created_at, LBCertificate.id))
    return {"certificates": [_view(c, users) for c in rows]}


@router.get("/{cert_id}")
def show_certificate(ref: str, cert_id: str, current: Caller("certificate:show"), db: DB):
    lb = lb_of(db, current, ref)
    return _view(_of(db, lb, cert_id), _users(db, lb))


@router.put("/{cert_id}")
def update_certificate(ref: str, cert_id: str, payload: CertificateUpdate, current: Caller("certificate:update"), db: DB):
    """Another name, or a new certificate in the place of this one: its listeners serve it without a new listener or a lost connection."""
    given = changes(payload, "name", "container_id", "certificate_pem", "private_key_pem")
    lb = lb_of(db, current, ref)
    cert = _of(db, lb, cert_id)
    if given.get("container_id") == cert.container_id:   # it is that one already
        given.pop("container_id", None)
    columns = _get(cert.id, given.get("name", cert.name), payload, lb, current) if set(given) - {"name"} else given
    try:
        lb = lb_of(db, current, ref, change=True)
        cert = _of(db, lb, cert_id, change=True)
        before = {"container_id": cert.container_id, "stored": cert.stored}
        for field, value in columns.items():
            setattr(cert, field, value)
        db.flush()
    except Exception:
        if "container_id" in columns:
            _let_go(cert_id, columns)
        raise
    save(db, lb, current)
    if "container_id" in columns and before["container_id"] not in (None, columns["container_id"]):
        _let_go(cert_id, before)
    return _view(_of(db, lb, cert_id), _users(db, lb))


@router.delete("/{cert_id}", status_code=204)
def delete_certificate(ref: str, cert_id: str, current: Caller("certificate:delete"), db: DB):
    lb = lb_of(db, current, ref, change=True)
    cert = _of(db, lb, cert_id, change=True)
    if _users(db, lb).get(cert.id):
        raise HTTPException(409, "certificate is used by a listener")
    keys.let_go(cert.id, cert.container_id, cert.stored)
    db.delete(cert)
    db.commit()
