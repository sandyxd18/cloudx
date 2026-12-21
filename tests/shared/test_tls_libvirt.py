"""TLS for live migration: `cloudx-manage tls issue --libvirt` makes a node certificate libvirt accepts on both ends
(server and client, OU=libvirt), and `tls libvirt enable|disable` installs it for libvirtd (TLS listener 16514, only
OU=libvirt certificates of the CloudX CA let in) and for QEMU's migration stream, and takes all of it back."""
import fnmatch
import stat
import subprocess

import pytest

pytest.importorskip("cryptography")

from cryptography import x509  # noqa: E402
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID  # noqa: E402

from services.shared import manage, tls_pki, tls_servers  # noqa: E402


def _libvirt_dn(cert) -> str:
    """The DN libvirtd compares with tls_allowed_dn_list: the subject's fields in the certificate's own order (as
    `virt-pki-query-dn` prints them on libvirt 10.0, Ubuntu 24.04: O=CloudX,OU=libvirt,CN=comp01)."""
    short = {NameOID.ORGANIZATION_NAME: "O", NameOID.ORGANIZATIONAL_UNIT_NAME: "OU", NameOID.COMMON_NAME: "CN"}
    return ",".join(f"{short[a.oid]}={a.value}" for rdn in cert.subject.rdns for a in rdn)


@pytest.fixture
def ca(tmp_path):
    tls_pki.init_ca(tmp_path)
    return tmp_path


def test_a_libvirt_certificate_is_for_server_and_client_and_says_libvirt(ca):
    paths = tls_pki.issue(ca, "comp01", ips=["172.20.0.177"], dns=[], libvirt=True)

    assert [p.name for p in paths] == ["comp01.libvirt.crt", "comp01.libvirt.key"]
    cert = x509.load_pem_x509_certificate(paths[0].read_bytes())
    assert cert.subject.get_attributes_for_oid(NameOID.ORGANIZATIONAL_UNIT_NAME)[0].value == "libvirt"
    assert cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value == "comp01"
    eku = cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
    assert set(eku) == {ExtendedKeyUsageOID.SERVER_AUTH, ExtendedKeyUsageOID.CLIENT_AUTH}
    sans = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert "comp01" in sans.get_values_for_type(x509.DNSName)
    assert [str(a) for a in sans.get_values_for_type(x509.IPAddress)] == ["172.20.0.177"]
    assert stat.S_IMODE(paths[1].stat().st_mode) == 0o600


def test_a_node_certificate_has_no_libvirt_unit_and_no_client_use(ca):
    crt, _key = tls_pki.issue(ca, "ctl01", ips=[], dns=[])
    cert = x509.load_pem_x509_certificate(crt.read_bytes())

    assert not cert.subject.get_attributes_for_oid(NameOID.ORGANIZATIONAL_UNIT_NAME)
    assert list(cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value) == [ExtendedKeyUsageOID.SERVER_AUTH]


def test_libvirtd_lets_in_a_libvirt_certificate_and_refuses_a_node_certificate(ca):
    # libvirtd matches the whole DN against the pattern, with * and ? as wildcards (g_pattern_match_simple)
    good, _ = tls_pki.issue(ca, "comp01", ips=[], dns=[], libvirt=True)
    node, _ = tls_pki.issue(ca, "ctl01", ips=[], dns=[])
    dn = _libvirt_dn(x509.load_pem_x509_certificate(good.read_bytes()))

    assert dn == "O=CloudX,OU=libvirt,CN=comp01"
    assert fnmatch.fnmatchcase(dn, tls_servers.LIBVIRT_ALLOWED_DN)
    assert not fnmatch.fnmatchcase(_libvirt_dn(x509.load_pem_x509_certificate(node.read_bytes())), tls_servers.LIBVIRT_ALLOWED_DN)
    # the wildcard is last: a common name with an escaped comma cannot make up the unit
    assert not fnmatch.fnmatchcase("O=CloudX,CN=x\\,OU=libvirt", tls_servers.LIBVIRT_ALLOWED_DN)


def test_manage_issues_one_with_the_flag(ca):
    assert manage.main(["tls", "issue", "--dir", str(ca), "--name", "comp02", "--ip", "10.0.0.5", "--libvirt"]) == 0
    assert (ca / "comp02.libvirt.crt").exists() and not (ca / "comp02.crt").exists()


# ── tls libvirt enable | disable ──

class FakeRun:
    def __init__(self, listening=True):
        self.calls, self.listening = [], listening

    def __call__(self, cmd, **kw):
        self.calls.append(list(cmd))
        if cmd[0] == "ss":
            return subprocess.CompletedProcess(cmd, 0, "LISTEN 0 4096 *:16514 *:*\n" if self.listening else "", "")
        return subprocess.CompletedProcess(cmd, 0, "", "")


@pytest.fixture
def node(tmp_path):
    tls, pki, etc = tmp_path / "tls", tmp_path / "pki", tmp_path / "libvirt"
    for d in (tls, pki, etc):
        d.mkdir()
    for name, body in (("ca.crt", "CA"), ("libvirt.crt", "CERT"), ("libvirt.key", "KEY")):
        (tls / name).write_text(body)
    (etc / "qemu.conf").write_text('#user = "root"\nsecurity_driver = "apparmor"\n')
    (etc / "libvirtd.conf").write_text('#listen_tls = 0\nlog_level = 3\n')
    return tls, pki, etc


def _enable(node, run=None):
    tls, pki, etc = node
    owners = []
    lines = tls_servers.libvirt_enable(tls_dir=tls, pki_root=pki, libvirt_dir=etc, run=run or FakeRun(),
                                       chown=lambda p, user, group: owners.append((str(p.relative_to(pki)), user, group)))
    return lines, owners


def _disable(node, run=None):
    tls, pki, etc = node
    return tls_servers.libvirt_disable(pki_root=pki, libvirt_dir=etc, run=run or FakeRun())


INSTALLED = {
    "CA/cacert.pem": "CA",
    "libvirt/servercert.pem": "CERT", "libvirt/clientcert.pem": "CERT",
    "libvirt/private/serverkey.pem": "KEY", "libvirt/private/clientkey.pem": "KEY",
    "qemu/ca-cert.pem": "CA", "qemu/server-cert.pem": "CERT", "qemu/client-cert.pem": "CERT",
    "qemu/server-key.pem": "KEY", "qemu/client-key.pem": "KEY",
}


def test_enable_puts_the_certificate_where_libvirt_and_qemu_read_it(node):
    _tls, pki, _etc = node

    lines, owners = _enable(node)

    assert lines
    for rel, body in INSTALLED.items():
        assert (pki / rel).read_text() == body, rel
    for rel in ("libvirt/private/serverkey.pem", "libvirt/private/clientkey.pem"):
        assert stat.S_IMODE((pki / rel).stat().st_mode) == 0o600
    for rel in ("qemu/server-key.pem", "qemu/client-key.pem"):   # QEMU runs as libvirt-qemu:kvm
        assert stat.S_IMODE((pki / rel).stat().st_mode) == 0o640
        assert (rel, "root", "kvm") in owners


def test_enable_lets_in_only_libvirt_certificates_and_verifies_the_migration_stream(node):
    _tls, _pki, etc = node

    _enable(node)

    libvirtd = (etc / "libvirtd.conf").read_text()
    assert 'tls_allowed_dn_list = ["O=CloudX,OU=libvirt,CN=*"]' in libvirtd
    assert "log_level = 3" in libvirtd   # the rest of the file is kept
    qemu = (etc / "qemu.conf").read_text()
    assert "migrate_tls_x509_verify = 1" in qemu and 'security_driver = "apparmor"' in qemu


def test_enable_starts_the_tls_socket_and_checks_it_listens(node):
    run = FakeRun()

    _enable(node, run)

    assert run.calls == [
        ["systemctl", "enable", "libvirtd-tls.socket"],
        ["systemctl", "stop", "libvirtd.service"],
        ["systemctl", "start", "libvirtd-tls.socket"],
        ["systemctl", "start", "libvirtd.service"],
        ["ss", "-Hltn", "sport = :16514"],
    ]


def test_enable_twice_changes_nothing_the_second_time(node):
    _enable(node)
    run = FakeRun()

    lines, _ = _enable(node, run)

    assert lines == [] and run.calls == []


def test_a_listener_that_does_not_come_up_is_taken_back(node):
    _tls, pki, etc = node
    before = {f: (etc / f).read_text() for f in ("qemu.conf", "libvirtd.conf")}

    with pytest.raises(RuntimeError, match="16514"):
        _enable(node, FakeRun(listening=False))

    assert {f: (etc / f).read_text() for f in before} == before
    assert not (pki / "qemu" / "server-key.pem").exists()


def test_disable_takes_everything_back_and_restores_files_that_were_there(node):
    _tls, pki, etc = node
    (pki / "CA").mkdir()
    (pki / "CA" / "cacert.pem").write_text("SOMEONE ELSE'S CA")
    before = {f: (etc / f).read_text() for f in ("qemu.conf", "libvirtd.conf")}
    _enable(node)
    run = FakeRun()

    lines = _disable(node, run)

    assert lines
    assert (pki / "CA" / "cacert.pem").read_text() == "SOMEONE ELSE'S CA"
    assert not (pki / "qemu" / "server-key.pem").exists() and not (pki / "libvirt" / "servercert.pem").exists()
    assert {f: (etc / f).read_text() for f in before} == before
    assert ["systemctl", "disable", "--now", "libvirtd-tls.socket"] in run.calls
    assert run.calls[-1] == ["systemctl", "restart", "libvirtd.service"]


def test_disable_removes_the_folders_enable_made_and_keeps_the_others(node):
    _tls, pki, etc = node
    (pki / "CA").mkdir()   # there before, and empty after the CA file goes: it stays
    _enable(node)

    _disable(node)

    assert sorted(p.name for p in pki.iterdir()) == ["CA"]
    assert not (pki / "libvirt").exists() and not (pki / "qemu").exists()


def test_disable_keeps_a_folder_enable_made_when_something_else_is_in_it(node):
    _tls, pki, _etc = node
    _enable(node)
    (pki / "qemu" / "other.pem").write_text("NOT OURS")

    _disable(node)

    assert (pki / "qemu" / "other.pem").read_text() == "NOT OURS"
    assert not (pki / "libvirt").exists()


def test_disable_when_nothing_was_enabled_does_nothing(node):
    run = FakeRun()

    assert _disable(node, run) == [] and run.calls == []


def test_enable_needs_this_nodes_libvirt_certificate(node):
    tls, _pki, _etc = node
    (tls / "libvirt.key").unlink()

    with pytest.raises(FileNotFoundError, match="libvirt.key"):
        _enable(node)


def test_manage_has_the_libvirt_switch(monkeypatch):
    seen = []
    monkeypatch.setattr(tls_servers, "libvirt_enable", lambda: seen.append("enable") or ["done"])
    monkeypatch.setattr(tls_servers, "libvirt_disable", lambda: seen.append("disable") or [])

    assert manage.main(["tls", "libvirt", "enable"]) == 0
    assert manage.main(["tls", "libvirt", "disable"]) == 0
    assert seen == ["enable", "disable"]


def test_check_libvirt_shows_this_nodes_client_certificate(monkeypatch, tmp_path):
    used = {}

    class Ctx:
        def load_cert_chain(self, cert, key):
            used["chain"] = (cert, key)

        def wrap_socket(self, sock, server_hostname=None):
            raise OSError("stop here")

    def context(cafile=None):
        used["ca"] = cafile
        return Ctx()

    monkeypatch.setattr(tls_servers.ssl, "create_default_context", context)
    monkeypatch.setattr(tls_servers.socket, "create_connection", lambda addr, timeout=None: type(
        "S", (), {"__enter__": lambda s: s, "__exit__": lambda s, *a: None})())
    monkeypatch.setattr(tls_servers, "PKI_ROOT", tmp_path)

    with pytest.raises(RuntimeError, match="stop here"):
        tls_servers.probe("comp02", 16514, "libvirt")

    assert used["chain"] == (str(tmp_path / "libvirt" / "clientcert.pem"), str(tmp_path / "libvirt" / "private" / "clientkey.pem"))
    assert used["ca"] == str(tmp_path / "CA" / "cacert.pem")
