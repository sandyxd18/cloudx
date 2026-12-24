"""Keys: one per signed zone, and those that two name servers share (TSIG). Their secret part is only in key-manager, the database has its id."""
import base64
import logging
import secrets

import dns.dnssec
import dns.rdata
import requests
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import HTTPException
from shared import catalog, key_client
from shared.internal import internal_headers

log = logging.getLogger("dns-api")
OWNER = "service"   # not the zone's project: its members could delete the key, and a zone can go to another project


def keep(name: str, value: str) -> str:
    """The id of a new secret in key-manager."""
    try:
        r = requests.post(f"{catalog.url('key-manager').rstrip('/')}/internal/secrets", headers=internal_headers(), timeout=10,
                          json={"project_id": OWNER, "name": name[:128], "payload": value})
        if r.status_code == 201:
            return r.json()["id"]
        why = f"answered {r.status_code}"
    except (catalog.CatalogError, requests.RequestException) as exc:
        why = f"is not reachable: {type(exc).__name__}"
    raise HTTPException(502, f"key-manager {why}")


def drop(*ids: str | None) -> None:
    """After the commit. A key that stays behind is garbage, not a failure."""
    for i in ids:
        if i and not key_client.delete_key(i):
            log.warning("key %s is left in key-manager", i)


def signing_key(zone: str) -> tuple[str, dict]:
    """(secret part, public part) of a new key: ECDSA P-256, as BIND writes them. One key signs everything in the zone."""
    key = ec.generate_private_key(ec.SECP256R1())
    point = key.public_key().public_numbers()
    public = base64.b64encode(point.x.to_bytes(32, "big") + point.y.to_bytes(32, "big")).decode()
    rdata = dns.rdata.from_text("IN", "DNSKEY", f"257 3 13 {public}")
    return base64.b64encode(key.private_numbers().private_value.to_bytes(32, "big")).decode(), {
        "public_key": public, "tag": dns.dnssec.key_id(rdata), "ds": dns.dnssec.make_ds(f"{zone}.", rdata, "SHA256").to_text()}


def shared_key() -> tuple[str, str]:
    """(name, secret) of a new TSIG key. BIND knows keys by name, for all zones together: so the name is ours."""
    return f"cloudx-{secrets.token_hex(6)}", base64.b64encode(secrets.token_bytes(32)).decode()
