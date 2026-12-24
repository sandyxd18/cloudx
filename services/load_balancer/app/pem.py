"""A certificate with its key, checked for what haproxy does not load: one bad file keeps every other change of a load balancer out."""
import hashlib
from dataclasses import dataclass
from datetime import datetime, timezone

from cryptography import x509
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa

PEM = serialization.Encoding.PEM
WEAK = (hashes.MD5, hashes.SHA1)


@dataclass(frozen=True)
class Pair:
    certificate: str
    intermediates: str
    private_key: str
    not_after: datetime          # UTC, naive, as the database keeps it
    dns_names: tuple[str, ...]

    @property
    def file(self) -> str:
        return self.certificate + self.intermediates + self.private_key


def digest(file: str) -> str:
    return hashlib.sha256(file.encode()).hexdigest()


def _names(certificate: x509.Certificate) -> tuple[str, ...]:
    try:
        san = certificate.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        names = [*san.get_values_for_type(x509.DNSName), *map(str, san.get_values_for_type(x509.IPAddress))]
    except (x509.ExtensionNotFound, ValueError):
        names = []
    return tuple(names or [str(a.value) for a in certificate.subject.get_attributes_for_oid(x509.NameOID.COMMON_NAME)])


def _weak(certificate: x509.Certificate) -> str | None:
    """Why OpenSSL refuses it at the security level of the nodes (2)."""
    key = certificate.public_key()
    if isinstance(key, rsa.RSAPublicKey) and key.key_size < 2048:
        return f"an RSA key of {key.key_size} bits is too short (2048 or more)"
    if isinstance(key, ec.EllipticCurvePublicKey) and key.key_size < 224:
        return f"an EC key of {key.key_size} bits is too short (224 or more)"
    if isinstance(certificate.signature_hash_algorithm, WEAK) and certificate.issuer != certificate.subject:
        return f"it is signed with {certificate.signature_hash_algorithm.name.upper()}, which is not accepted any more"
    return None


def read(certificate: str, private_key: str, intermediates: str = "", passphrase: str | None = None, new: bool = True) -> Pair:
    """ValueError says what is wrong with it. `certificate` may have its chain after it. `new`: refuse also what is served already
    when it comes from an older version."""
    try:
        chain = x509.load_pem_x509_certificates(certificate.encode())
    except ValueError:
        raise ValueError("the certificate is not PEM") from None
    if intermediates.strip():
        try:
            chain += x509.load_pem_x509_certificates(intermediates.encode())
        except ValueError:
            raise ValueError("the intermediates are not PEM certificates") from None
    try:
        key = serialization.load_pem_private_key(private_key.encode(), password=passphrase.encode() if passphrase else None)
    except (ValueError, TypeError, UnsupportedAlgorithm):
        raise ValueError("the private key is not PEM, or its passphrase is missing or wrong") from None
    try:
        if key.public_key() != chain[0].public_key():
            raise ValueError("the private key does not belong to the (first) certificate")
        reason = next(filter(None, map(_weak, chain)), None) if new else None
    except UnsupportedAlgorithm:
        raise ValueError("the certificate has a key of an unknown kind") from None
    ends = chain[0].not_valid_after_utc
    if new and ends <= datetime.now(timezone.utc):
        reason = f"it has expired ({ends:%Y-%m-%d})"
    if reason:
        raise ValueError(f"the certificate cannot be used: {reason}")
    own, *above = (c.public_bytes(PEM).decode() for c in chain)
    return Pair(own, "".join(above), key.private_bytes(PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode(),
                ends.replace(tzinfo=None), _names(chain[0]))
