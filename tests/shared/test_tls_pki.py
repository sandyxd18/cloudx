"""The internal CA and node certificates of `cloudx-manage tls`."""
import datetime as dt
import os
import stat

import pytest

pytest.importorskip("cryptography")

from cryptography import x509  # noqa: E402
from cryptography.hazmat.primitives import serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import ec  # noqa: E402

from services.shared import manage, tls_pki  # noqa: E402


def load(path):
    return x509.load_pem_x509_certificate(path.read_bytes())


def mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


def san(cert):
    ext = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    return {str(n.value) for n in ext}


@pytest.fixture
def ca(tmp_path):
    tls_pki.init_ca(tmp_path)
    return tmp_path


def test_the_ca_key_is_private_and_the_certificate_is_a_ca(ca):
    assert mode(ca / "ca.key") == 0o600
    cert = load(ca / "ca.crt")
    assert cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca is True
    assert isinstance(cert.public_key(), ec.EllipticCurvePublicKey)


def test_a_node_certificate_verifies_against_the_ca_and_carries_exactly_the_given_names(ca):
    tls_pki.issue(ca, "ctl01", ips=["172.20.0.170"], dns=["auth-api"])

    leaf, root = load(ca / "ctl01.crt"), load(ca / "ca.crt")
    leaf.verify_directly_issued_by(root)
    assert san(leaf) == {"ctl01", "auth-api", "172.20.0.170"}
    assert mode(ca / "ctl01.key") == 0o600
    key = serialization.load_pem_private_key((ca / "ctl01.key").read_bytes(), None)
    assert key.public_key().public_numbers() == leaf.public_key().public_numbers()


def test_a_certificate_lasts_the_days_asked_for(ca):
    tls_pki.issue(ca, "n", ips=[], dns=[], days=10)

    leaf = load(ca / "n.crt")
    assert (leaf.not_valid_after_utc - leaf.not_valid_before_utc).days == 10


def test_nothing_is_overwritten_without_force(ca):
    tls_pki.issue(ca, "n", ips=[], dns=[])
    with pytest.raises(FileExistsError):
        tls_pki.init_ca(ca)
    with pytest.raises(FileExistsError):
        tls_pki.issue(ca, "n", ips=[], dns=[])

    tls_pki.issue(ca, "n", ips=[], dns=[], force=True)
    tls_pki.init_ca(ca, force=True)


def test_a_bad_ip_and_a_missing_ca_are_refused(tmp_path, ca):
    with pytest.raises(ValueError):
        tls_pki.issue(ca, "n", ips=["not-an-ip"], dns=[])
    with pytest.raises(FileNotFoundError):
        tls_pki.issue(tmp_path / "empty", "n", ips=[], dns=[])


def test_the_haproxy_file_holds_the_certificate_the_ca_and_the_key(ca):
    paths = tls_pki.issue(ca, "ctl01", ips=[], dns=[], haproxy_pem=True)

    pem = (ca / "ctl01.pem").read_text()
    assert pem.count("BEGIN CERTIFICATE") == 2 and "PRIVATE KEY" in pem
    assert ca / "ctl01.pem" in paths and mode(ca / "ctl01.pem") == 0o600


def test_the_bundle_keeps_the_system_cas_and_adds_the_internal_one(ca, tmp_path):
    system = tmp_path / "system.pem"
    system.write_text("-----BEGIN CERTIFICATE-----\nSYSTEMCA\n-----END CERTIFICATE-----\n")
    out = tmp_path / "ca-bundle.pem"

    tls_pki.make_bundle(ca / "ca.crt", out, system_bundle=system)

    text = out.read_text()
    assert "SYSTEMCA" in text and (ca / "ca.crt").read_text().strip() in text


def put_on_node(ca, node):
    node.mkdir()
    tls_pki.issue(ca, "node", ips=["10.0.0.1"], dns=[])
    for name in ("ca.crt", "node.crt", "node.key"):
        (node / name).write_bytes((ca / name).read_bytes())


def test_status_is_fine_for_a_fresh_pair(ca, tmp_path):
    node = tmp_path / "node"
    put_on_node(ca, node)

    lines, code = tls_pki.status(node)

    assert code == 0
    assert any("node.crt" in line and "key matches" in line and "10.0.0.1" in line for line in lines)
    assert any("enabled: no" in line for line in lines)


def test_status_fails_close_to_expiry_and_when_the_key_is_someone_elses(ca, tmp_path):
    node = tmp_path / "node"
    put_on_node(ca, node)
    later = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=340)

    lines, code = tls_pki.status(node, now=later)
    assert code == 1 and any("expires in" in line for line in lines)

    tls_pki.issue(ca, "other", ips=[], dns=[])
    (node / "node.key").write_bytes((ca / "other.key").read_bytes())
    lines, code = tls_pki.status(node)
    assert code == 1 and any("KEY DOES NOT MATCH" in line for line in lines)


def test_manage_makes_a_ca_issues_and_reports(tmp_path):
    d = str(tmp_path)

    assert manage.main(["tls", "init-ca", "--dir", d]) == 0
    assert manage.main(["tls", "issue", "--dir", d, "--name", "ctl01", "--ip", "10.0.0.2", "--dns", "x"]) == 0
    for name in ("ca.crt", "node.crt", "node.key"):
        (tmp_path / name).write_bytes((tmp_path / ("ctl01.crt" if name == "node.crt" else "ctl01.key" if name == "node.key" else name)).read_bytes())
    assert manage.main(["tls", "status", "--dir", d]) == 0
