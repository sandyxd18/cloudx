"""Image signatures in the format of Glance and Nova (cursive): a signature over the image data, made with the key of an
X.509 certificate held by key-manager; trusted certificates are a list of certificates up to a self-signed root."""
import base64
import hashlib
from datetime import datetime, timedelta, timezone

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import dsa, ec, padding, rsa
from cryptography.x509.oid import NameOID

from shared import image_signature as sig

DATA = b"an image " * 1000
NOW = datetime(2026, 12, 21, tzinfo=timezone.utc)


def _cert(key, name, issuer=None, issuer_key=None, ca=False, days=(-1, 30)):
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    b = (x509.CertificateBuilder().subject_name(subject)
         .issuer_name(issuer.subject if issuer else subject)
         .public_key(key.public_key()).serial_number(x509.random_serial_number())
         .not_valid_before(NOW + timedelta(days=days[0])).not_valid_after(NOW + timedelta(days=days[1])))
    if ca:
        b = (b.add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
             .add_extension(x509.KeyUsage(digital_signature=False, content_commitment=False, key_encipherment=False,
                                          data_encipherment=False, key_agreement=False, key_cert_sign=True, crl_sign=True,
                                          encipher_only=False, decipher_only=False), critical=True))
    return b.sign(issuer_key or key, hashes.SHA256())


def pem(cert) -> str:
    return cert.public_bytes(serialization.Encoding.PEM).decode()


@pytest.fixture(scope="module")
def pki():
    root_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    root = _cert(root_key, "root", ca=True)
    mid_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    mid = _cert(mid_key, "intermediate", issuer=root, issuer_key=root_key, ca=True)
    signer_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    signer = _cert(signer_key, "signer", issuer=mid, issuer_key=mid_key)
    return {"root": root, "mid": mid, "signer": signer, "signer_key": signer_key, "root_key": root_key}


def rsa_pss(key, data, method="SHA-256"):
    h = sig.HASH_METHODS[method]()
    return key.sign(data, padding.PSS(mgf=padding.MGF1(h), salt_length=padding.PSS.MAX_LENGTH), h)


def props(signature: bytes, method="SHA-256", key_type="RSA-PSS", cert_id="cert-1"):
    return {"img_signature": base64.b64encode(signature).decode(), "img_signature_hash_method": method,
            "img_signature_key_type": key_type, "img_signature_certificate_uuid": cert_id}


def digest(method, data=DATA):
    h = sig.new_hash(method)
    h.update(data)
    return h.digest()


# ── reading the properties ────────────────────────────────────────────────────

def test_an_image_without_the_properties_is_not_signed():
    assert sig.signature_of({}) is None
    assert sig.signature_of({"os_distro": "cirros"}) is None


def test_all_four_properties_are_needed():
    p = props(b"x")
    del p["img_signature_key_type"]
    with pytest.raises(sig.SignatureError, match="img_signature_key_type"):
        sig.signature_of(p)


@pytest.mark.parametrize("key, value", [("img_signature_hash_method", "MD5"), ("img_signature_key_type", "RSA"),
                                        ("img_signature", "not base64!")])
def test_unknown_values_are_refused(key, value):
    with pytest.raises(sig.SignatureError):
        sig.signature_of({**props(b"x"), key: value})


def test_the_properties_are_read():
    s = sig.signature_of(props(b"abc", "SHA-512", "ECC_SECP384R1", "c-9"))
    assert (s.signature, s.hash_method, s.key_type, s.certificate_id) == (b"abc", "SHA-512", "ECC_SECP384R1", "c-9")


# ── verifying a signature ─────────────────────────────────────────────────────

@pytest.mark.parametrize("method", ["SHA-224", "SHA-256", "SHA-384", "SHA-512"])
def test_rsa_pss_with_each_hash(pki, method):
    s = sig.signature_of(props(rsa_pss(pki["signer_key"], DATA, method), method))
    cert = sig.verify(s, digest(method), pem(pki["signer"]), now=NOW)
    assert cert.subject == pki["signer"].subject


def test_the_hash_names_match_hashlib():
    for method in sig.HASH_METHODS:
        assert sig.new_hash(method).digest_size == sig.HASH_METHODS[method]().digest_size
    assert sig.new_hash("SHA-256").name == hashlib.sha256().name


@pytest.mark.parametrize("key_type, curve", [("ECC_SECP384R1", ec.SECP384R1()), ("ECC_SECP521R1", ec.SECP521R1())])
def test_ecc(key_type, curve):
    key = ec.generate_private_key(curve)
    cert = _cert(key, "ecc signer")
    s = sig.signature_of(props(key.sign(DATA, ec.ECDSA(hashes.SHA256())), key_type=key_type))
    sig.verify(s, digest("SHA-256"), pem(cert), now=NOW)


def test_dsa():
    key = dsa.generate_private_key(key_size=2048)
    cert = _cert(key, "dsa signer")
    s = sig.signature_of(props(key.sign(DATA, hashes.SHA256()), key_type="DSA"))
    sig.verify(s, digest("SHA-256"), pem(cert), now=NOW)


def test_other_data_is_refused(pki):
    s = sig.signature_of(props(rsa_pss(pki["signer_key"], DATA)))
    with pytest.raises(sig.SignatureError, match="does not match"):
        sig.verify(s, digest("SHA-256", DATA + b"!"), pem(pki["signer"]), now=NOW)


def test_another_key_is_refused(pki):
    s = sig.signature_of(props(rsa_pss(pki["root_key"], DATA)))
    with pytest.raises(sig.SignatureError, match="does not match"):
        sig.verify(s, digest("SHA-256"), pem(pki["signer"]), now=NOW)


def test_the_key_type_must_be_the_certificates(pki):
    s = sig.signature_of(props(rsa_pss(pki["signer_key"], DATA), key_type="ECC_SECP384R1"))
    with pytest.raises(sig.SignatureError, match="key type"):
        sig.verify(s, digest("SHA-256"), pem(pki["signer"]), now=NOW)


def test_the_curve_must_be_the_certificates():
    key = ec.generate_private_key(ec.SECP384R1())
    s = sig.signature_of(props(key.sign(DATA, ec.ECDSA(hashes.SHA256())), key_type="ECC_SECP521R1"))
    with pytest.raises(sig.SignatureError, match="key type"):
        sig.verify(s, digest("SHA-256"), pem(_cert(key, "x")), now=NOW)


@pytest.mark.parametrize("days, word", [((-30, -1), "expired"), ((1, 30), "not valid before")])
def test_the_certificate_must_be_valid_now(pki, days, word):
    cert = _cert(pki["signer_key"], "signer", days=days)
    s = sig.signature_of(props(rsa_pss(pki["signer_key"], DATA)))
    with pytest.raises(sig.SignatureError, match=word):
        sig.verify(s, digest("SHA-256"), pem(cert), now=NOW)


def test_a_broken_certificate_is_refused():
    s = sig.signature_of(props(b"x"))
    with pytest.raises(sig.SignatureError, match="certificate"):
        sig.verify(s, digest("SHA-256"), "-----BEGIN CERTIFICATE-----\nnope\n-----END CERTIFICATE-----\n", now=NOW)


# ── trusted certificates ──────────────────────────────────────────────────────

def test_a_chain_up_to_a_listed_root_is_trusted(pki):
    sig.check_trust(pki["signer"], [pem(pki["mid"]), pem(pki["root"])], now=NOW)


def test_an_intermediate_outside_the_list_is_refused(pki):
    with pytest.raises(sig.SignatureError, match="not trusted"):
        sig.check_trust(pki["signer"], [pem(pki["root"])], now=NOW)


def test_a_chain_without_its_root_is_refused(pki):
    with pytest.raises(sig.SignatureError, match="not trusted"):
        sig.check_trust(pki["signer"], [pem(pki["mid"])], now=NOW)


def test_a_listed_self_signed_signer_is_trusted():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    cert = _cert(key, "self", ca=True)
    sig.check_trust(cert, [pem(cert)], now=NOW)


def test_an_unlisted_self_signed_signer_is_refused(pki):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    with pytest.raises(sig.SignatureError, match="not trusted"):
        sig.check_trust(_cert(key, "self", ca=True), [pem(pki["root"])], now=NOW)


def test_a_look_alike_issuer_is_refused(pki):
    """Same name as the real intermediate, another key: its signature does not check out."""
    fake_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    fake_mid = _cert(fake_key, "intermediate", issuer=pki["root"], issuer_key=pki["root_key"], ca=True)
    with pytest.raises(sig.SignatureError, match="not trusted"):
        sig.check_trust(pki["signer"], [pem(fake_mid), pem(pki["root"])], now=NOW)


def test_an_issuer_that_is_no_ca_is_refused(pki):
    leaf_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    not_ca = _cert(leaf_key, "not a ca", issuer=pki["root"], issuer_key=pki["root_key"])
    below = _cert(rsa.generate_private_key(public_exponent=65537, key_size=2048), "below", issuer=not_ca, issuer_key=leaf_key)
    with pytest.raises(sig.SignatureError, match="not trusted"):
        sig.check_trust(below, [pem(not_ca), pem(pki["root"])], now=NOW)


def test_an_expired_trusted_certificate_is_refused(pki):
    old_root = _cert(pki["root_key"], "root", ca=True, days=(-60, -1))
    with pytest.raises(sig.SignatureError, match="not trusted"):
        sig.check_trust(pki["mid"], [pem(old_root)], now=NOW)
