"""The check a node makes before it uses an image's bytes: the signature against the digest of what it read, the trusted
certificates a server asks for, and `require_signed_images`."""
import base64
import hashlib
from datetime import datetime, timedelta, timezone

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.x509.oid import NameOID

from shared import image_trust, key_client

DATA = b"image bytes" * 50


def _cert(key, name, issuer=None, issuer_key=None, ca=False):
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = datetime.now(timezone.utc)
    b = (x509.CertificateBuilder().subject_name(subject).issuer_name(issuer.subject if issuer else subject)
         .public_key(key.public_key()).serial_number(x509.random_serial_number())
         .not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=30)))
    if ca:
        b = b.add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
    return b.sign(issuer_key or key, hashes.SHA256())


def _pem(c):
    return c.public_bytes(serialization.Encoding.PEM).decode()


ROOT_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
ROOT = _cert(ROOT_KEY, "root", ca=True)
SIGNER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
SIGNER = _cert(SIGNER_KEY, "signer", issuer=ROOT, issuer_key=ROOT_KEY)
OTHER_ROOT = _cert(rsa.generate_private_key(public_exponent=65537, key_size=2048), "other", ca=True)
CERTS = {"signer": _pem(SIGNER), "root": _pem(ROOT), "other": _pem(OTHER_ROOT)}


def signed(data=DATA, method="SHA-256"):
    h = getattr(hashes, method.replace("-", ""))()
    s = SIGNER_KEY.sign(data, padding.PSS(mgf=padding.MGF1(h), salt_length=padding.PSS.MAX_LENGTH), h)
    return {"id": "img-1", "checksum": hashlib.sha256(data).hexdigest(),
            "properties": {"img_signature": base64.b64encode(s).decode(), "img_signature_hash_method": method,
                           "img_signature_key_type": "RSA-PSS", "img_signature_certificate_uuid": "signer"}}


@pytest.fixture(autouse=True)
def km(monkeypatch):
    read = []

    def read_certificate(cert_id):
        read.append(cert_id)
        if cert_id not in CERTS:
            raise key_client.CertificateError(f"certificate {cert_id} not found")
        return {"id": cert_id, "pem": CERTS[cert_id], "project_id": "p"}

    monkeypatch.setattr(key_client, "read_certificate", read_certificate)
    return read


def digest_of(data=DATA):
    def compute(method):
        h = hashlib.new(method.replace("-", "").lower())
        h.update(data)
        return h.digest()
    return compute


def test_an_unsigned_image_passes_by_default(km):
    image_trust.check({"id": "i", "properties": {}}, digest_of(), [], require_signed=False)
    assert km == []


def test_an_unsigned_image_is_refused_when_signed_images_are_required():
    with pytest.raises(image_trust.ImageTrustError, match="not signed.*requires signed images"):
        image_trust.check({"id": "i"}, digest_of(), [], require_signed=True)


def test_an_unsigned_image_is_refused_when_trusted_certificates_are_asked_for():
    with pytest.raises(image_trust.ImageTrustError, match="not signed.*trusted certificates"):
        image_trust.check({"id": "i"}, digest_of(), ["root"], require_signed=False)


@pytest.mark.parametrize("method", ["SHA-256", "SHA-384"])
def test_a_signed_image_is_checked_against_what_was_read(method):
    image_trust.check(signed(method=method), digest_of(), [], require_signed=False)


def test_other_bytes_are_refused():
    with pytest.raises(image_trust.ImageTrustError, match="signature verification failed.*does not match"):
        image_trust.check(signed(), digest_of(DATA + b"!"), [], require_signed=False)


def test_a_missing_certificate_is_refused():
    image = signed()
    image["properties"]["img_signature_certificate_uuid"] = "gone"
    with pytest.raises(image_trust.ImageTrustError, match="gone not found"):
        image_trust.check(image, digest_of(), [], require_signed=False)


def test_a_trusted_root_lets_the_image_through(km):
    image_trust.check(signed(), digest_of(), ["root"], require_signed=False)
    assert km == ["signer", "root"]


def test_another_root_refuses_it():
    with pytest.raises(image_trust.ImageTrustError, match="not trusted"):
        image_trust.check(signed(), digest_of(), ["other"], require_signed=False)


def test_the_digest_is_asked_for_once_with_the_signatures_method():
    asked = []
    compute = digest_of()
    image_trust.check(signed(method="SHA-384"), lambda m: asked.append(m) or compute(m), [], require_signed=False)
    assert asked == ["SHA-384"]


def test_the_setting_is_read_from_the_environment(monkeypatch):
    monkeypatch.delenv("REQUIRE_SIGNED_IMAGES", raising=False)
    assert image_trust.require_signed_images() is False
    monkeypatch.setenv("REQUIRE_SIGNED_IMAGES", "true")
    assert image_trust.require_signed_images() is True
