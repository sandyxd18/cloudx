"""Zones that one worker makes for all name servers: signs them (DNSSEC), or copies them from a server elsewhere.

dns-api says what is to do, and only to one worker at a time. The text goes back to it, and every worker gives the same one to its
name servers.
"""
from __future__ import annotations

import base64
import logging
import os
import tempfile
import time
from pathlib import Path

import dns.exception
import dns.message
import dns.name
import dns.query
import dns.rdataclass
import dns.rdatatype
import dns.tsig
import dns.xfr
import dns.zone
from shared import key_client
from shared.dns_render import hostmaster_from_email, render_zone
from shared.proc import run

log = logging.getLogger("dns-worker")
PORT = 53
TIMEOUT = 10            # one answer of another server
COPY_SECONDS = 60       # a whole copy
MAX_RECORDS = 100_000
MAX_TEXT = 16_000_000
SPACE = "/dev/shm" if os.path.isdir("/dev/shm") else None


class Failed(Exception):
    """Why a zone could not be made, for its owner."""


def sign(job: dict, name_servers: list[str]) -> dict:
    """The zone with its signatures. One key signs everything; NSEC3, so that the names in the zone cannot be listed."""
    key, name = job["key"], job["name"]
    records = [*job["recordsets"], {"name": "@", "type": "DNSKEY", "ttl": None, "records": [f"257 3 13 {key['public_key']}"]}]
    try:
        secret = key_client.fetch_passphrase(key["secret_id"])
    except RuntimeError as exc:
        raise Failed(f"the zone could not be signed: {exc}") from None
    with tempfile.TemporaryDirectory(prefix="cloudx-dns-", dir=SPACE) as tmp:   # in memory, and only root can look into it
        d, k = Path(tmp), f"K{name}.+013+{key['tag']:05d}"
        (d / f"{k}.key").write_text(f"{name}. IN DNSKEY 257 3 13 {key['public_key']}\n")
        (d / f"{k}.private").write_text(f"Private-key-format: v1.3\nAlgorithm: 13 (ECDSAP256SHA256)\nPrivateKey: {secret}\n")
        (d / "zone").write_text(render_zone({**job, "ttl": job["ttl"]}, records, name_servers, hostmaster_from_email(job["email"])))
        r = run(["dnssec-signzone", "-q", "-z", "-3", "-", "-H", "0", "-N", "keep", "-e", f"+{int(job['valid'])}", "-K", str(d), "-d", str(d), "-o", name,
                 "-f", str(d / "signed"), str(d / "zone"), str(d / k)], check=False, timeout=300)
        if r.returncode:
            raise Failed(f"the zone could not be signed: {(r.stderr or r.stdout or '').replace(str(d), '').strip()[-300:] or 'dnssec-signzone failed'}")
        return {"serial": job["serial"], "of": job["of"], "content": (d / "signed").read_text()}


def _query(name: str, rtype: str, key) -> dns.message.Message:
    q = dns.message.make_query(name, rtype)
    if key:
        q.use_tsig(key)
    return q


def _tsig(key: dict | None):
    if not key:
        return None
    try:
        return dns.tsig.Key(key["name"], base64.b64decode(key_client.fetch_passphrase(key["secret_id"])), key["algorithm"])
    except RuntimeError as exc:
        raise Failed(f"the zone's key could not be read: {exc}") from None


def _why(exc: Exception) -> str:
    if isinstance(exc, dns.exception.Timeout):
        return "does not answer"
    if isinstance(exc, dns.tsig.PeerBadKey):
        return "does not know the key"
    if isinstance(exc, (dns.tsig.PeerBadSignature, dns.tsig.BadSignature)):
        return "has another secret for the key"
    if isinstance(exc, (dns.tsig.PeerBadTime, dns.tsig.BadTime)):
        return "has another time"
    if isinstance(exc, dns.xfr.TransferError):
        return f"refuses to give the zone ({exc.rcode.name if hasattr(exc.rcode, 'name') else exc.rcode})"
    if isinstance(exc, OSError):
        return f"cannot be reached ({exc.strerror or type(exc).__name__})"
    return str(exc)[:150] or type(exc).__name__


def _soa(name: str, address: str, key):
    """The SOA record of the zone on a server."""
    r = dns.query.tcp(_query(name, "SOA", key), address, port=PORT, timeout=TIMEOUT)
    if r.rcode():
        raise Failed(f"refuses to answer for the zone ({r.rcode().name})")
    found = [rd for rrset in r.answer if rrset.rdtype == dns.rdatatype.SOA and rrset.name == dns.name.from_text(name) for rd in rrset]
    if not found:
        raise Failed("does not have the zone")
    return found[0]


def _copy(name: str, address: str, key) -> dns.zone.Zone:
    z = dns.zone.Zone(name, relativize=False)
    origin, count, done = z.origin, 0, time.monotonic() + COPY_SECONDS
    for m in dns.query.xfr(address, name, port=PORT, relativize=False, timeout=TIMEOUT, lifetime=COPY_SECONDS, **({"keyring": key, "keyalgorithm": key.algorithm} if key else {})):
        for rrset in m.answer:
            if not rrset.name.is_subdomain(origin) or rrset.rdclass != dns.rdataclass.IN:
                continue
            count += len(rrset)
            if count > MAX_RECORDS:
                raise Failed(f"has more than {MAX_RECORDS} records in the zone")
            z.find_rdataset(rrset.name, rrset.rdtype, rrset.covers, create=True).update(rrset)
        if time.monotonic() > done:
            raise Failed("is too slow")
    z.check_origin()
    return z


def copy(job: dict) -> dict:
    """The zone of the first server that gives it. No content when it has the version that is there already."""
    key, said = _tsig(job.get("key")), []
    for address in job["masters"]:
        try:
            soa = _soa(job["name"], address, key)
            out = {"serial": soa.serial, "refresh": soa.refresh, "expire": soa.expire}
            if soa.serial == job.get("have"):
                return out
            z = _copy(job["name"], address, key)
            text = z.to_text(relativize=False, want_origin=True)
            if len(text) > MAX_TEXT:
                raise Failed("has a zone that is too big")
            return {**out, "serial": z.get_soa().serial, "content": text}
        except Exception as exc:   # whatever a server elsewhere sends, it must not stop the others
            said.append(f"{address} {exc if isinstance(exc, Failed) else _why(exc)}")
    raise Failed("the zone could not be copied: " + "; ".join(said))


def make(job: dict, name_servers: list[str]) -> dict:
    try:
        return copy(job) if job["type"] == "secondary" else sign(job, name_servers)
    except Failed as exc:
        log.warning("zone %s: %s", job["name"], exc)
        return {"error": str(exc)[:500]}
