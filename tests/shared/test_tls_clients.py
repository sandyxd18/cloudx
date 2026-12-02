"""Over a real TLS socket: with the bundle of the internal CA, httpx and requests verify the server; with another CA they refuse it."""
import http.server
import ssl
import threading

import pytest

pytest.importorskip("cryptography")
httpx = pytest.importorskip("httpx")
requests = pytest.importorskip("requests")

from services.shared import tls_pki  # noqa: E402


class Hello(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *a):
        pass


@pytest.fixture
def server(tmp_path):
    ca = tmp_path / "ca"
    tls_pki.init_ca(ca)
    tls_pki.issue(ca, "localhost", ips=["127.0.0.1"], dns=[])
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(ca / "localhost.crt", ca / "localhost.key")
    httpd = http.server.HTTPServer(("127.0.0.1", 0), Hello)
    httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"https://127.0.0.1:{httpd.server_address[1]}/", ca
    httpd.shutdown()


def bundle_of(ca_dir, out):
    tls_pki.make_bundle(ca_dir / "ca.crt", out, system_bundle=ca_dir / "nonexistent")
    return str(out)


def trust(monkeypatch, bundle):
    monkeypatch.setenv("SSL_CERT_FILE", bundle)
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", bundle)


def test_both_clients_verify_a_server_signed_by_the_internal_ca(server, tmp_path, monkeypatch):
    url, ca = server
    trust(monkeypatch, bundle_of(ca, tmp_path / "bundle.pem"))

    assert httpx.get(url).text == "ok"
    assert requests.get(url).text == "ok"


def test_both_clients_refuse_a_server_from_another_ca(server, tmp_path, monkeypatch):
    url, _ = server
    other = tmp_path / "other"
    tls_pki.init_ca(other)
    trust(monkeypatch, bundle_of(other, tmp_path / "wrong.pem"))

    with pytest.raises(httpx.ConnectError):
        httpx.get(url)
    with pytest.raises(requests.exceptions.SSLError):
        requests.get(url)
