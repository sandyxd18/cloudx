"""Certificates in key-manager, which has the private keys. A certificate of a load balancer is a consumer of a container there: one
that a user made, or one that this service made of an upload (`stored`), which goes when nothing uses it any more.

Rows without a container are from before 2.0 and have their key in this database, until the controller moves it."""
import logging

import requests
from fastapi import HTTPException
from shared import catalog
from shared.internal import internal_headers, on_behalf_headers

from . import pem
from .models import LBCertificate

log = logging.getLogger("load-balancer-api")


def _call(method: str, path: str, caller: dict | None = None, **kw) -> dict:
    """503 when it does not answer. What it refuses to a `caller` is passed on."""
    try:
        headers = on_behalf_headers(caller) if caller is not None else internal_headers()
    except ValueError as exc:
        raise HTTPException(400, "caller identity cannot be sent to a peer service") from exc
    try:
        r = requests.request(method, f"{catalog.url('key-manager').rstrip('/')}/internal/containers{path}", headers=headers, timeout=10, **kw)
        body = r.json() if r.content else {}
    except (requests.RequestException, catalog.CatalogError, ValueError) as exc:
        log.warning("key-manager: %s", exc)
        raise HTTPException(503, "key-manager does not answer; it keeps the keys of certificates") from None
    if r.status_code in (400, 403, 404, 409):
        raise HTTPException(r.status_code, f"key-manager: {body.get('detail', 'refused')}")
    if r.status_code >= 300:
        raise HTTPException(503, f"key-manager answered {r.status_code}")
    return body


def _consumer(cert_id: str) -> dict:
    return {"service": "load-balancer", "resource_type": "certificate", "resource_id": cert_id}


def _read(container: dict, new: bool = True) -> pem.Pair:
    parts = container["payloads"]
    if missing := [n for n in ("certificate", "private_key") if n not in parts]:
        raise HTTPException(400, f"the container has no {' and no '.join(missing)}")
    try:
        return pem.read(parts["certificate"], parts["private_key"], parts.get("intermediates") or "", parts.get("private_key_passphrase"), new=new)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


def _row(container_id: str, stored: bool, pair: pem.Pair) -> dict:
    """The columns of a certificate that is in key-manager."""
    return {"container_id": container_id, "stored": stored, "digest": pem.digest(pair.file), "not_after": pair.not_after, "dns_names": list(pair.dns_names),
            "warned": None, "certificate_pem": None, "private_key_pem": None}


def store(cert_id: str, name: str, project_id: str, creator_id: str | None, pair: pem.Pair) -> dict:
    made = _call("POST", "", json={"project_id": project_id, "creator_id": creator_id, "name": name[:110], "certificate": pair.certificate, "private_key": pair.private_key,
                                   "intermediates": pair.intermediates or None, "consumer": _consumer(cert_id)})
    return _row(made["id"], True, pair)


def use(cert_id: str, container_id: str, caller: dict) -> tuple[str, dict]:
    """(the name of the container, the columns). Only what the caller may read."""
    container = _call("POST", f"/{container_id}/use", caller, json=_consumer(cert_id))
    try:
        return container["name"], _row(container["id"], False, _read(container))
    except HTTPException:
        let_go(cert_id, container["id"], False)
        raise


def let_go(cert_id: str, container_id: str | None, stored: bool) -> None:
    if container_id:
        _call("DELETE", f"/{container_id}/consumers", params={**_consumer(cert_id), "dispose": stored})


def _old(cert: LBCertificate) -> pem.Pair | None:
    """Of a row from before 2.0; None when it is broken, which was accepted then."""
    try:
        return pem.read(cert.certificate_pem or "", cert.private_key_pem or "", new=False)
    except ValueError:
        return None


def file_of(cert: LBCertificate) -> str:
    """What haproxy loads: the certificate, its chain and the key."""
    if cert.container_id:
        return _read(_call("GET", f"/{cert.container_id}"), new=False).file
    pair = _old(cert)
    return pair.file if pair else f"{cert.certificate_pem}\n{cert.private_key_pem}"


def facts(cert: LBCertificate) -> dict:
    """What there is to know of it without its key."""
    if cert.digest:
        return {"digest": cert.digest, "not_after": cert.not_after, "dns_names": cert.dns_names or []}
    pair = _old(cert)
    return {"digest": pem.digest(file_of(cert)), "not_after": pair and pair.not_after, "dns_names": list(pair.dns_names) if pair else []}


def move(cert: LBCertificate, project_id: str) -> dict | None:
    """The new columns of a row from before 2.0, with its key in key-manager. Nobody but admins reads that key: nobody ever did."""
    pair = _old(cert)
    return store(cert.id, cert.name, project_id, None, pair) if pair else None
