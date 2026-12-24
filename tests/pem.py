"""Certificates for tests."""
import datetime as dt

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.x509.oid import NameOID

PEM = serialization.Encoding.PEM


def make(name="www", days=90.0, issuer=None, names=(), key=None, digest=None, ca=False):
    """(certificate, key). `issuer`: such a pair; none: it signs itself."""
    key = key or ec.generate_private_key(ec.SECP256R1())
    who, t = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)]), dt.datetime.now(dt.timezone.utc)
    end = t + dt.timedelta(days=days)
    b = (x509.CertificateBuilder().subject_name(who).issuer_name(issuer[0].subject if issuer else who).public_key(key.public_key())
         .serial_number(x509.random_serial_number()).not_valid_before(min(t, end) - dt.timedelta(days=1)).not_valid_after(end))
    if names:
        b = b.add_extension(x509.SubjectAlternativeName([x509.DNSName(n) for n in names]), critical=False)
    if ca:
        b = b.add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
    return b.sign(issuer[1] if issuer else key, digest or hashes.SHA256()), key


def cert_pem(certificate) -> str:
    return certificate.public_bytes(PEM).decode()


def key_pem(key, password: str | None = None) -> str:
    how = serialization.BestAvailableEncryption(password.encode()) if password else serialization.NoEncryption()
    return key.private_bytes(PEM, serialization.PrivateFormat.PKCS8, how).decode()


def pair(name="www", **kw) -> dict:
    """As the API takes it."""
    certificate, key = make(name, **kw)
    return {"certificate_pem": cert_pem(certificate), "private_key_pem": key_pem(key)}


def weak_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=1024)
