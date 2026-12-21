"""The instance identity document, signed with a certificate of the CloudX CA: PKCS7 (CMS), detached, over the canonical JSON
of the document, so that someone with ca.crt can verify it (`openssl smime -verify`). The HMAC stays as it was."""
import json
import shutil
import subprocess

import pytest

pytest.importorskip("cryptography")

from cryptography import x509  # noqa: E402
from cryptography.hazmat.primitives.serialization import pkcs7  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import services.metadata.app.main as m  # noqa: E402
from services.metadata.app import identity_cert, metadata_service  # noqa: E402
from services.shared import tls_pki  # noqa: E402

INSTANCE = {"uuid": "i-1", "name": "web", "project_id": "p1", "instance_type": "small", "created_at": "2026-12-21T00:00:00"}
openssl = pytest.mark.skipif(not shutil.which("openssl"), reason="needs the openssl command")


@pytest.fixture
def ca(tmp_path):
    tls_pki.init_ca(tmp_path / "ca")
    return tmp_path / "ca"


@pytest.fixture
def client(monkeypatch, tmp_path):
    for key in ("METADATA_IDENTITY_CERT", "METADATA_IDENTITY_KEY"):
        monkeypatch.setenv(key, str(tmp_path / "none"))
    monkeypatch.setattr(metadata_service, "METADATA_HMAC_KEY", b"")
    monkeypatch.setattr(m, "lookup_metadata", lambda *a, **k: INSTANCE)
    identity_cert._cache.clear()
    return TestClient(m.app)


def install(ca, tmp_path, monkeypatch, name="metadata"):
    crt, key = tls_pki.issue(ca, name, ips=[], dns=[], signing=True)
    monkeypatch.setenv("METADATA_IDENTITY_CERT", str(crt))
    monkeypatch.setenv("METADATA_IDENTITY_KEY", str(key))
    identity_cert._cache.clear()
    return crt, key


def verify(ca, tmp_path, body, content=None):
    (tmp_path / "sig.pem").write_text(body["pkcs7"])
    (tmp_path / "doc.json").write_bytes(content if content is not None else metadata_service.canonical_identity(body["document"]))
    return subprocess.run(["openssl", "smime", "-verify", "-inform", "PEM", "-in", str(tmp_path / "sig.pem"), "-content",
                           str(tmp_path / "doc.json"), "-binary", "-CAfile", str(ca / "ca.crt"), "-out", "/dev/null"],
                          capture_output=True, text=True)


def test_a_signing_certificate_may_sign_mail_and_nothing_else(ca):
    crt, key = tls_pki.issue(ca, "metadata", ips=[], dns=[], signing=True)

    assert [p.name for p in (crt, key)] == ["metadata.signing.crt", "metadata.signing.key"]
    cert = x509.load_pem_x509_certificate(crt.read_bytes())
    eku = set(cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value)
    assert eku == {x509.oid.ExtendedKeyUsageOID.EMAIL_PROTECTION}
    assert cert.extensions.get_extension_for_class(x509.KeyUsage).value.digital_signature
    assert not cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca


def test_without_a_certificate_the_answer_is_as_before(client):
    body = client.get("/openstack/latest/identity").json()
    assert body["pkcs7"] == "" and body["document"]["uuid"] == "i-1" and body["signature"] == ""
    assert client.get("/openstack/latest/identity/certificate").status_code == 404


@openssl
def test_the_signature_verifies_with_the_ca_and_not_after_a_change(client, ca, tmp_path, monkeypatch):
    install(ca, tmp_path, monkeypatch)
    body = client.get("/openstack/latest/identity").json()

    assert body["pkcs7"].startswith("-----BEGIN PKCS7-----")
    assert verify(ca, tmp_path, body).returncode == 0
    forged = {**body["document"], "project_id": "p2"}
    assert verify(ca, tmp_path, body, metadata_service.canonical_identity(forged)).returncode != 0


@openssl
def test_a_certificate_of_another_ca_does_not_verify(client, ca, tmp_path, monkeypatch):
    install(ca, tmp_path, monkeypatch)
    other = tmp_path / "other"
    tls_pki.init_ca(other)
    assert verify(other, tmp_path, client.get("/openstack/latest/identity").json()).returncode != 0


def test_the_signature_holds_the_certificate_and_the_endpoint_gives_it_too(client, ca, tmp_path, monkeypatch):
    crt, _ = install(ca, tmp_path, monkeypatch)
    body = client.get("/openstack/latest/identity").json()

    embedded = pkcs7.load_pem_pkcs7_certificates(body["pkcs7"].encode())
    assert [c.subject for c in embedded] == [x509.load_pem_x509_certificate(crt.read_bytes()).subject]
    assert client.get("/openstack/latest/identity/certificate").text == crt.read_text()


def test_a_broken_key_gives_an_unsigned_answer_not_an_error(client, ca, tmp_path, monkeypatch):
    crt, key = install(ca, tmp_path, monkeypatch)
    key.write_text("not a key")
    r = client.get("/openstack/latest/identity")
    assert r.status_code == 200 and r.json()["pkcs7"] == ""


def test_a_key_that_does_not_fit_the_certificate_is_not_used(client, ca, tmp_path, monkeypatch):
    crt, _ = install(ca, tmp_path, monkeypatch)
    _, other_key = tls_pki.issue(ca, "other", ips=[], dns=[], signing=True)
    monkeypatch.setenv("METADATA_IDENTITY_KEY", str(other_key))
    identity_cert._cache.clear()
    assert client.get("/openstack/latest/identity").json()["pkcs7"] == ""


def test_the_new_files_are_read_without_a_restart(client, ca, tmp_path, monkeypatch):
    assert client.get("/openstack/latest/identity").json()["pkcs7"] == ""
    install(ca, tmp_path, monkeypatch)
    assert client.get("/openstack/latest/identity").json()["pkcs7"] != ""


def test_the_hmac_is_unchanged_and_independent(client, ca, tmp_path, monkeypatch):
    monkeypatch.setattr(metadata_service, "METADATA_HMAC_KEY", b"k")
    plain = client.get("/openstack/latest/identity").json()
    install(ca, tmp_path, monkeypatch)
    signed = client.get("/openstack/latest/identity").json()
    assert plain["signature"] and plain["pkcs7"] == "" and signed["pkcs7"] != ""
    assert len(signed["signature"]) == 64 and client.get("/openstack/latest/identity/signature").text != ""


def test_the_canonical_form_is_sorted_json(client):
    assert metadata_service.canonical_identity({"b": 1, "a": 2}) == json.dumps({"a": 2, "b": 1}, sort_keys=True).encode()


def test_a_certificate_replaced_while_requests_run_never_fails_one(client, ca, tmp_path, monkeypatch):
    crt, key = install(ca, tmp_path, monkeypatch)
    assert identity_cert.sign(b"x")
    other_crt, other_key = tls_pki.issue(ca, "metadata2", ips=[], dns=[], signing=True)
    import threading
    errors = []

    def swap():
        for n in range(40):
            monkeypatch.setenv("METADATA_IDENTITY_CERT", str([crt, other_crt][n % 2]))
            monkeypatch.setenv("METADATA_IDENTITY_KEY", str([key, other_key][n % 2]))

    def ask():
        for _ in range(200):
            try:
                identity_cert.sign(b"x"), identity_cert.certificate()
            except Exception as exc:                # a request must get an answer, signed or not
                errors.append(repr(exc))

    threads = [threading.Thread(target=ask) for _ in range(4)] + [threading.Thread(target=swap)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert errors == []
