"""`cloudx-manage tls check`: a real handshake with the internal CA, for an implicit-TLS port (https, amqps) and for PostgreSQL's SSLRequest."""
import socket
import ssl
import threading

import pytest

pytest.importorskip("cryptography")

from services.shared import manage, tls_pki, tls_servers  # noqa: E402


def serve(ctx, postgres=None):
    """One connection, then the thread ends. postgres: None, b"S" (offers TLS) or b"N" (refuses)."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)

    def run():
        conn, _ = srv.accept()
        try:
            if postgres is not None:
                conn.recv(8)
                conn.sendall(postgres)
                if postgres == b"N":
                    return
            if ctx is None:
                conn.sendall(b"plain\n")
                return
            conn.settimeout(5)
            with ctx.wrap_socket(conn, server_side=True) as tls:
                tls.recv(1)
        except (ssl.SSLError, OSError):
            pass
        finally:
            conn.close()
            srv.close()

    threading.Thread(target=run, daemon=True).start()
    return srv.getsockname()[1]


@pytest.fixture
def pki(tmp_path):
    ca = tmp_path / "ca"
    tls_pki.init_ca(ca)
    tls_pki.issue(ca, "node1", ips=["127.0.0.1"], dns=[])
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(ca / "node1.crt", ca / "node1.key")
    return ca, ctx


def test_an_implicit_tls_port_is_reported_with_protocol_name_and_expiry(pki):
    ca, ctx = pki

    line = tls_servers.probe("127.0.0.1", serve(ctx), "amqps", ca=ca / "ca.crt")

    assert "TLSv1.3" in line and "CN=node1" in line and "expires in 36" in line


def test_postgres_is_asked_for_tls_with_the_ssl_request_first(pki):
    ca, ctx = pki

    assert "TLSv1.3" in tls_servers.probe("127.0.0.1", serve(ctx, postgres=b"S"), "postgres", ca=ca / "ca.crt")


def test_a_postgres_that_refuses_tls_is_reported(pki):
    ca, ctx = pki

    with pytest.raises(RuntimeError, match="does not offer TLS"):
        tls_servers.probe("127.0.0.1", serve(ctx, postgres=b"N"), "postgres", ca=ca / "ca.crt")


def test_another_ca_a_wrong_name_and_a_plain_port_all_fail(pki, tmp_path):
    ca, ctx = pki
    other = tmp_path / "other"
    tls_pki.init_ca(other)

    with pytest.raises(RuntimeError, match="verif"):
        tls_servers.probe("127.0.0.1", serve(ctx), "https", ca=other / "ca.crt")
    with pytest.raises(RuntimeError, match="verif"):
        tls_servers.probe("localhost", serve(ctx), "https", ca=ca / "ca.crt")     # the certificate names node1 and 127.0.0.1, not localhost
    with pytest.raises(RuntimeError):
        tls_servers.probe("127.0.0.1", serve(None), "https", ca=ca / "ca.crt")


def test_manage_check_prints_the_line_and_exits_1_on_failure(pki, tmp_path, capsys):
    ca, ctx = pki
    port = serve(ctx)

    assert manage.main(["tls", "check", "--host", "127.0.0.1", "--port", str(port), "--kind", "https", "--ca", str(ca / "ca.crt")]) == 0
    assert "TLSv1.3" in capsys.readouterr().out
    other = tmp_path / "other"
    tls_pki.init_ca(other)
    with pytest.raises(SystemExit) as exit_info:
        manage.main(["tls", "check", "--host", "127.0.0.1", "--port", str(serve(ctx)), "--ca", str(other / "ca.crt")])
    assert "verif" in str(exit_info.value)
