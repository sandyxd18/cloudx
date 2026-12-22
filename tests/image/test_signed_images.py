"""Signed images (Glance's img_signature* properties): image-api checks the signature at upload and whenever the
signature properties change, against the digest of the bytes it stored; the certificate is a key-manager secret of the
image's project. A signed image is never converted: its bytes, and so the signature, would change."""
import base64
import hashlib
import importlib
import io
import json
from datetime import datetime, timedelta, timezone

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.x509.oid import NameOID
from fastapi.testclient import TestClient

DATA = b"QFI\xfb".ljust(100, b"\0") + b" signed image bytes " * 100   # a header that names no other file
OWNER = {"project_id": "p1", "role": "member", "sub": "u-owner"}
INTERNAL = {"sub": "internal", "username": "admin", "project_id": "admin", "project_name": "admin", "role": "admin",
            "roles": ["admin"], "scope_type": "system", "jti": "internal"}


def _signer(days=(-1, 30)):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "signer")])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(7).not_valid_before(now + timedelta(days=days[0])).not_valid_after(now + timedelta(days=days[1]))
            .sign(key, hashes.SHA256()))
    return key, cert.public_bytes(serialization.Encoding.PEM).decode()


KEY, PEM = _signer()
OTHER_KEY, _ = _signer()
_, EXPIRED_PEM = _signer((-30, -1))


def sign(data=DATA, method="SHA-256", key=KEY):
    h = {"SHA-224": hashes.SHA224, "SHA-256": hashes.SHA256, "SHA-384": hashes.SHA384, "SHA-512": hashes.SHA512}[method]()
    return base64.b64encode(key.sign(data, padding.PSS(mgf=padding.MGF1(h), salt_length=padding.PSS.MAX_LENGTH), h)).decode()


def sig_props(method="SHA-256", cert="cert-1", key=KEY, data=DATA):
    return {"img_signature": sign(data, method, key), "img_signature_hash_method": method,
            "img_signature_key_type": "RSA-PSS", "img_signature_certificate_uuid": cert}


@pytest.fixture
def img(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'i.sqlite'}")
    monkeypatch.setenv("IMAGE_STORE_PATH", str(tmp_path / "store"))
    monkeypatch.setenv("INTERNAL_TOKEN", "internal-test-token")
    import services.image.app.main as m

    m = importlib.reload(m)
    m.Base.metadata.create_all(bind=m.engine)
    from shared.auth_middleware import require_auth, require_user_or_internal

    who: dict = dict(OWNER)
    for dep in (require_auth, require_user_or_internal):
        m.app.dependency_overrides[dep] = lambda: who
    m.as_ = lambda identity: (who.clear(), who.update(identity))
    m.client = TestClient(m.app)

    class Result:
        returncode, stdout, stderr = 0, json.dumps({"format": "qcow2", "virtual-size": 1048576}), ""

    monkeypatch.setattr(m.proc, "run", lambda cmd, **kw: Result())
    m.casts = []
    monkeypatch.setattr(m, "_get_rpc", lambda: type("R", (), {"cast": lambda self, *a: m.casts.append(a)})())
    certs = {"cert-1": {"id": "cert-1", "pem": PEM, "project_id": "p1"},
             "cert-p2": {"id": "cert-p2", "pem": PEM, "project_id": "p2"},
             "cert-old": {"id": "cert-old", "pem": EXPIRED_PEM, "project_id": "p1"}}

    def read_certificate(cert_id):
        if cert_id not in certs:
            raise m.key_client.CertificateError(f"certificate {cert_id} not found")
        return certs[cert_id]

    monkeypatch.setattr(m.key_client, "read_certificate", read_certificate)
    return m


def upload(m, properties=None, data=DATA, name="i1", **extra):
    form = {"name": name, "disk_format": "qcow2", **extra}
    if properties is not None:
        form["properties"] = properties if isinstance(properties, str) else json.dumps(properties)
    return m.client.post("/images", data=form, files={"file": ("f.qcow2", io.BytesIO(data))})


def stored(m):
    return sorted(p.name for p in (m.IMAGE_STORE_PATH).iterdir()) if m.IMAGE_STORE_PATH.exists() else []


def count(m):
    with m.SessionLocal() as db:
        return len(db.query(m.Image).all())


# ── upload ────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("method", ["SHA-224", "SHA-256", "SHA-384", "SHA-512"])
def test_a_signed_upload_is_checked_and_kept(img, method):
    r = upload(img, sig_props(method))

    assert r.status_code == 201, r.text
    assert r.json()["status"] == "ACTIVE"
    assert r.json()["properties"]["img_signature_hash_method"] == method


def test_other_properties_are_kept_at_upload(img):
    r = upload(img, {"os_distro": "cirros", "hw_disk_bus": "virtio"})

    assert r.status_code == 201, r.text
    assert r.json()["properties"] == {"os_distro": "cirros", "hw_disk_bus": "virtio"}


@pytest.mark.parametrize("properties, word", [
    (sig_props(data=DATA + b"x"), "does not match"),
    (sig_props(key=OTHER_KEY), "does not match"),
    (sig_props(cert="nope"), "not found"),
    (sig_props(cert="cert-p2"), "another project"),
    (sig_props(cert="cert-old"), "expired"),
    ({k: v for k, v in sig_props().items() if k != "img_signature"}, "missing"),
    ({**sig_props(), "img_signature_hash_method": "MD5"}, "hash_method"),
    ("not json", "properties"),
    ("[1, 2]", "properties"),
])
def test_a_bad_signature_refuses_the_upload_and_keeps_nothing(img, properties, word):
    r = upload(img, properties)

    assert r.status_code == 400, r.text
    assert word in r.json()["detail"]
    assert count(img) == 0 and stored(img) == []


def test_a_user_may_not_set_the_key_of_an_encrypted_image_at_upload(img):
    r = upload(img, {"cinder_encryption_key_id": "someone-elses-key"})

    assert r.status_code == 403


def test_a_signed_upload_cannot_be_converted(img):
    r = upload(img, sig_props(), convert_to="raw")

    assert r.status_code == 400 and "signed" in r.json()["detail"]
    assert count(img) == 0


def test_a_service_upload_for_a_project_uses_that_projects_certificate(img):
    img.as_(INTERNAL)
    r = upload(img, sig_props(cert="cert-p2"), project_id="p2")

    assert r.status_code == 201, r.text


# ── changing the signature later ──────────────────────────────────────────────

def patch(m, properties):
    return m.client.patch("/images/i1", json={"properties": properties})


@pytest.mark.parametrize("method", ["SHA-224", "SHA-256", "SHA-384", "SHA-512"])
def test_signing_an_image_later_is_checked_against_its_bytes(img, method):
    assert upload(img).status_code == 201

    r = patch(img, sig_props(method))

    assert r.status_code == 200, r.text
    assert r.json()["properties"]["img_signature_hash_method"] == method


def test_a_wrong_signature_later_changes_nothing(img):
    assert upload(img, {"os_distro": "cirros"}).status_code == 201

    r = patch(img, {**sig_props(data=b"other"), "os_distro": "ubuntu"})

    assert r.status_code == 400 and "does not match" in r.json()["detail"]
    assert img.client.get("/images/i1").json()["properties"] == {"os_distro": "cirros"}


def test_changing_one_signature_property_checks_all_four(img):
    assert upload(img, sig_props()).status_code == 201

    r = patch(img, {"img_signature_certificate_uuid": "cert-p2"})

    assert r.status_code == 400 and "another project" in r.json()["detail"]


def test_removing_the_whole_signature_is_allowed(img):
    assert upload(img, sig_props()).status_code == 201

    r = patch(img, {k: None for k in sig_props()})

    assert r.status_code == 200 and r.json()["properties"] == {}


def test_removing_part_of_the_signature_is_refused(img):
    assert upload(img, sig_props()).status_code == 201

    r = patch(img, {"img_signature": None})

    assert r.status_code == 400 and "missing" in r.json()["detail"]


def test_other_properties_change_without_a_check(img, monkeypatch):
    assert upload(img, sig_props()).status_code == 201
    monkeypatch.setattr(img.key_client, "read_certificate", lambda cert_id: pytest.fail("no check wanted"))

    r = patch(img, {"os_distro": "cirros"})

    assert r.status_code == 200


def test_the_store_is_read_when_the_hash_was_not_kept(img, monkeypatch):
    """SHA-224 and SHA-384 are not kept at upload: the bytes are read back, so a changed file is noticed."""
    assert upload(img).status_code == 201
    (path,) = list(img.IMAGE_STORE_PATH.iterdir())
    path.write_bytes(b"swapped")

    r = patch(img, sig_props("SHA-384"))

    assert r.status_code == 400 and "does not match" in r.json()["detail"]


def test_a_converting_image_cannot_be_signed(img):
    assert upload(img).status_code == 201
    with img.SessionLocal() as db:
        img.get_image(db, "i1").status = "converting"
        db.commit()

    assert patch(img, sig_props()).status_code == 409


# ── conversion ────────────────────────────────────────────────────────────────

def test_a_signed_image_is_not_converted(img):
    assert upload(img, sig_props()).status_code == 201

    r = img.client.post("/images/i1/convert", json={"disk_format": "raw"})

    assert r.status_code == 400 and "signed" in r.json()["detail"]
    assert img.casts == []


def test_the_digests_used_are_the_stored_ones(img):
    body = upload(img).json()
    assert body["checksum"] == hashlib.sha256(DATA).hexdigest()
    assert body["os_hash_value"] == hashlib.sha512(DATA).hexdigest()
