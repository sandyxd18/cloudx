"""RabbitMQ and PostgreSQL over TLS need no CloudX code, only the right URL: these tests pin that the URLs the guide shows work with
the libraries the services use, and that the CA the node exports is the one they verify against."""
import socket
import ssl
import threading

import pytest

pytest.importorskip("cryptography")
pika = pytest.importorskip("pika")
sqlalchemy = pytest.importorskip("sqlalchemy")

from services.shared import db, tls_pki  # noqa: E402


@pytest.fixture
def tls_server(tmp_path):
    """Accepts one TLS handshake at a time on 127.0.0.1 (what RabbitMQ or PostgreSQL would do before their own protocol starts)."""
    ca = tmp_path / "ca"
    tls_pki.init_ca(ca)
    tls_pki.issue(ca, "localhost", ips=["127.0.0.1"], dns=[])
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(ca / "localhost.crt", ca / "localhost.key")
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(5)

    def serve():
        while True:
            try:
                conn, _ = sock.accept()
            except OSError:
                return
            try:
                ctx.wrap_socket(conn, server_side=True).close()
            except (ssl.SSLError, OSError):
                conn.close()

    threading.Thread(target=serve, daemon=True).start()
    yield sock.getsockname()[1], ca
    sock.close()


def handshake(port, url_host="localhost"):
    params = pika.URLParameters(f"amqps://u:p@{url_host}:{port}/%2F")
    with socket.create_connection(("127.0.0.1", port)) as raw:
        params.ssl_options.context.wrap_socket(raw, server_hostname=params.ssl_options.server_hostname or url_host).close()


def test_amqps_verifies_the_broker_against_the_ca_the_node_exports(tls_server, tmp_path, monkeypatch):
    port, ca = tls_server
    bundle = tmp_path / "bundle.pem"
    tls_pki.make_bundle(ca / "ca.crt", bundle, system_bundle=tmp_path / "none")
    monkeypatch.setenv("SSL_CERT_FILE", str(bundle))

    handshake(port)   # pika builds ssl.create_default_context() for amqps://, which reads SSL_CERT_FILE


def test_amqps_refuses_a_broker_the_ca_did_not_sign_and_a_name_that_is_not_in_the_certificate(tls_server, tmp_path, monkeypatch):
    port, ca = tls_server
    other = tmp_path / "other"
    tls_pki.init_ca(other)
    wrong = tmp_path / "wrong.pem"
    tls_pki.make_bundle(other / "ca.crt", wrong, system_bundle=tmp_path / "none")
    monkeypatch.setenv("SSL_CERT_FILE", str(wrong))
    with pytest.raises(ssl.SSLCertVerificationError):
        handshake(port)

    right = tmp_path / "right.pem"
    tls_pki.make_bundle(ca / "ca.crt", right, system_bundle=tmp_path / "none")
    monkeypatch.setenv("SSL_CERT_FILE", str(right))
    with pytest.raises(ssl.SSLCertVerificationError):
        handshake(port, url_host="other-name")   # the certificate has localhost and 127.0.0.1, not this name


def test_the_postgres_url_keeps_its_ssl_settings_through_the_service_helpers(monkeypatch):
    url = "postgresql+psycopg://cloudx:pw@10.0.0.170/cloudx?sslmode=verify-full"
    monkeypatch.setenv("DATABASE_URL", url)

    got = db.get_db_url()

    assert got == url
    assert sqlalchemy.engine.make_url(got).query == {"sslmode": "verify-full"}
