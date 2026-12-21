"""Image signatures in the format of Glance and Nova (the cursive library), so an image signed for OpenStack works as it is.

An image is signed when its properties hold all four of:
- `img_signature`: the signature over the image data, base64;
- `img_signature_hash_method`: SHA-224, SHA-256, SHA-384 or SHA-512;
- `img_signature_key_type`: RSA-PSS, DSA or one of the ECC_* curves below;
- `img_signature_certificate_uuid`: the key-manager secret (type `certificate`) holding the signer's X.509 certificate (PEM).

The signature is checked against a digest of the data (`verify`), so a reader that has hashed the bytes it uses does not
read them again. Trusted certificates (`check_trust`) are a list that holds every certificate from the signer's issuer up
to a self-signed root, as in cursive: an intermediate outside the list is not followed.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
from dataclasses import dataclass
from datetime import datetime, timezone

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import dsa, ec, padding, rsa, utils

PROPERTIES = ("img_signature", "img_signature_hash_method", "img_signature_key_type", "img_signature_certificate_uuid")
MAX_TRUSTED = 50   # as in Nova

HASH_METHODS: dict[str, type[hashes.HashAlgorithm]] = {
    "SHA-224": hashes.SHA224, "SHA-256": hashes.SHA256, "SHA-384": hashes.SHA384, "SHA-512": hashes.SHA512,
}
_CURVES = {
    "ECC_SECP384R1": "secp384r1", "ECC_SECP521R1": "secp521r1",
    "ECC_SECT409K1": "sect409k1", "ECC_SECT409R1": "sect409r1",
    "ECC_SECT571K1": "sect571k1", "ECC_SECT571R1": "sect571r1",
}
KEY_TYPES = ("RSA-PSS", "DSA", *_CURVES)


class SignatureError(ValueError):
    """The image's signature, its certificate or the trust in it does not check out. The message says why."""


@dataclass(frozen=True)
class Signature:
    signature: bytes
    hash_method: str
    key_type: str
    certificate_id: str


def signature_of(properties: dict | None) -> Signature | None:
    """The image's signature, or None when it has none of the four properties. Some but not all, or a value this does not
    know, is an error."""
    props = properties or {}
    given = [k for k in PROPERTIES if props.get(k) not in (None, "")]
    if not given:
        return None
    missing = [k for k in PROPERTIES if k not in given]
    if missing:
        raise SignatureError(f"a signed image needs all four signature properties; missing: {', '.join(missing)}")
    method, key_type = props["img_signature_hash_method"], props["img_signature_key_type"]
    if method not in HASH_METHODS:
        raise SignatureError(f"img_signature_hash_method must be one of {', '.join(HASH_METHODS)}")
    if key_type not in KEY_TYPES:
        raise SignatureError(f"img_signature_key_type must be one of {', '.join(KEY_TYPES)}")
    try:
        raw = base64.b64decode(str(props["img_signature"]), validate=True)
    except (binascii.Error, ValueError):
        raise SignatureError("img_signature is not base64") from None
    return Signature(raw, method, key_type, str(props["img_signature_certificate_uuid"]))


def new_hash(method: str):
    """A hashlib object for `method` (SHA-256 -> sha256), to hash the image data while it is read."""
    return hashlib.new(method.replace("-", "").lower())


def load_certificate(text: str) -> x509.Certificate:
    try:
        return x509.load_pem_x509_certificate(text.encode() if isinstance(text, str) else text)
    except ValueError as exc:
        raise SignatureError(f"the certificate cannot be read: {exc}") from None


def _now(now: datetime | None) -> datetime:
    return now or datetime.now(timezone.utc)


def _check_dates(cert: x509.Certificate, now: datetime | None) -> None:
    at = _now(now)
    if at < cert.not_valid_before_utc:
        raise SignatureError(f"the certificate '{_name(cert)}' is not valid before {cert.not_valid_before_utc:%Y-%m-%d %H:%M} UTC")
    if at > cert.not_valid_after_utc:
        raise SignatureError(f"the certificate '{_name(cert)}' expired on {cert.not_valid_after_utc:%Y-%m-%d %H:%M} UTC")


def _name(cert: x509.Certificate) -> str:
    return cert.subject.rfc4514_string()


def verify(sig: Signature, digest: bytes, certificate_pem: str, now: datetime | None = None) -> x509.Certificate:
    """Check `sig` against `digest` (the image data hashed with `sig.hash_method`) with the key of the certificate, which
    must be valid now and hold a key of `sig.key_type`. Returns the certificate."""
    cert = load_certificate(certificate_pem)
    _check_dates(cert, now)
    key = cert.public_key()
    algorithm = HASH_METHODS[sig.hash_method]()
    prehashed = utils.Prehashed(algorithm)
    try:
        if sig.key_type == "RSA-PSS" and isinstance(key, rsa.RSAPublicKey):
            key.verify(sig.signature, digest, padding.PSS(mgf=padding.MGF1(algorithm), salt_length=padding.PSS.MAX_LENGTH),
                       prehashed)
        elif sig.key_type == "DSA" and isinstance(key, dsa.DSAPublicKey):
            key.verify(sig.signature, digest, prehashed)
        elif sig.key_type in _CURVES and isinstance(key, ec.EllipticCurvePublicKey) and key.curve.name == _CURVES[sig.key_type]:
            key.verify(sig.signature, digest, ec.ECDSA(prehashed))
        else:
            raise SignatureError(f"the certificate's key is not of the key type {sig.key_type}")
    except InvalidSignature:
        raise SignatureError("the signature does not match the image data") from None
    except ValueError as exc:   # e.g. a digest of the wrong length
        raise SignatureError(f"the signature cannot be checked: {exc}") from None
    return cert


def _issued_by(cert: x509.Certificate, issuer: x509.Certificate, now: datetime | None) -> bool:
    """Whether `issuer` is a valid CA certificate whose key signed `cert`."""
    if cert.issuer != issuer.subject:
        return False
    try:
        _check_dates(issuer, now)
        constraints = issuer.extensions.get_extension_for_class(x509.BasicConstraints).value
        if not constraints.ca:
            return False
        try:
            if not issuer.extensions.get_extension_for_class(x509.KeyUsage).value.key_cert_sign:
                return False
        except x509.ExtensionNotFound:
            pass
        cert.verify_directly_issued_by(issuer)
    except (SignatureError, x509.ExtensionNotFound, InvalidSignature, ValueError, TypeError):
        return False
    return True


def check_trust(cert: x509.Certificate, trusted_pems: list[str], now: datetime | None = None) -> None:
    """Accept `cert` only when the chain from it to a self-signed root runs through certificates of the list, each a
    valid CA that signed the one below. `cert` itself need not be listed, unless it is the self-signed root."""
    trusted = [load_certificate(p) for p in trusted_pems]
    current, seen = cert, 0
    while seen <= len(trusted):
        issuer = next((t for t in trusted if _issued_by(current, t, now)), None)
        if issuer is None:
            break
        if issuer.subject == current.subject and issuer.fingerprint(hashes.SHA256()) == current.fingerprint(hashes.SHA256()):
            return   # a self-signed root of the list
        current, seen = issuer, seen + 1
    raise SignatureError(f"the signing certificate '{_name(cert)}' is not trusted: no chain to a self-signed root "
                         "through the trusted certificates")
