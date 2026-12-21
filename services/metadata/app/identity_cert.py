"""PKCS7 signature of the instance identity document, with a certificate of the CloudX CA.

`metadata_identity_cert` and `metadata_identity_key` name the files (`cloudx-manage tls issue --signing`). Without them, or when they
do not load or do not match, the identity is only HMAC-signed as before: a broken file never turns the answer into an error.
The files are read again when they change, so a renewed certificate needs no restart.
"""
import logging
import os
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.serialization import pkcs7

log = logging.getLogger("metadata-api")

_cache: dict[tuple, tuple | None] = {}
_MISSING = object()


def _load() -> tuple | None:
    """(certificate, private key, certificate PEM) or None; the result is kept until a file or a setting changes."""
    cert_path, key_path = os.getenv("METADATA_IDENTITY_CERT", ""), os.getenv("METADATA_IDENTITY_KEY", "")
    if not cert_path or not key_path:
        return None
    try:
        stamp = (cert_path, key_path, Path(cert_path).stat().st_mtime_ns, Path(key_path).stat().st_mtime_ns)
    except OSError:
        return None
    hit = _cache.get(stamp, _MISSING)   # one lookup: another request may clear the cache between a test and a read
    if hit is not _MISSING:
        return hit
    try:
        pem = Path(cert_path).read_bytes()
        cert = x509.load_pem_x509_certificate(pem)
        key = serialization.load_pem_private_key(Path(key_path).read_bytes(), None)
        public = serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
        if cert.public_key().public_bytes(*public) != key.public_key().public_bytes(*public):
            raise ValueError("the key does not belong to the certificate")
        loaded = (cert, key, pem.decode())
    except Exception as exc:
        log.warning("metadata identity signing is off: %s (%s)", type(exc).__name__, exc)
        loaded = None
    _cache.clear()   # one entry: the files as they are now; the answer is a local, so a request in flight never misses it
    _cache[stamp] = loaded
    return loaded


def certificate() -> str | None:
    loaded = _load()
    return loaded[2] if loaded else None


def sign(data: bytes) -> str:
    """A detached PKCS7 (PEM) over `data`, certificate included; "" when signing is not set up."""
    loaded = _load()
    if not loaded:
        return ""
    cert, key, _ = loaded
    options = [pkcs7.PKCS7Options.DetachedSignature, pkcs7.PKCS7Options.Binary]
    return pkcs7.PKCS7SignatureBuilder().set_data(data).add_signer(cert, key, hashes.SHA256()).sign(
        serialization.Encoding.PEM, options).decode()
