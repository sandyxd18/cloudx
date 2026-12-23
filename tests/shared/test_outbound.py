"""Requests to addresses that users give: only public ones (and those the operator allows), checked when the request is made."""
import http.server
import socket
import ssl
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from shared import outbound


@pytest.fixture
def server():
    """Starts HTTP servers on loopback; `server(answer)` returns the port. `answer(handler)` writes the answer to any request."""
    running = []

    def start(answer, tls=None):
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                answer(self)

            def do_POST(self):
                self.body = self.rfile.read(int(self.headers.get("content-length", 0)))
                answer(self)

            def log_message(self, *a):
                pass
        s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        s.daemon_threads = True
        if tls:
            s.socket = tls.wrap_socket(s.socket, server_side=True)
        threading.Thread(target=s.serve_forever, daemon=True).start()
        running.append(s)
        return s.server_port
    yield start
    for s in running:
        s.shutdown()
        s.server_close()


def says(status, body=b"", **headers):
    def answer(h):
        h.send_response(status)
        for k, v in {"Content-Length": str(len(body)), **{k.replace("_", "-"): v for k, v in headers.items()}}.items():
            h.send_header(k, v)
        h.end_headers()
        h.wfile.write(body)
    return answer


@pytest.fixture
def names(monkeypatch):
    """A DNS of our own: `names[host] = [address, ...]`; a list of lists gives another answer to every question."""
    table, real = {}, socket.getaddrinfo

    def getaddrinfo(host, port, *a, **kw):
        if host not in table:
            return real(host, port, *a, **kw)
        have = table[host]
        now = have.pop(0) if isinstance(have[0], list) else have
        return [(socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port)) for ip in now]
    monkeypatch.setattr(outbound.socket, "getaddrinfo", getaddrinfo)
    return table


@pytest.fixture
def loopback_allowed(monkeypatch):
    monkeypatch.setenv("OUTBOUND_ALLOWED_NETWORKS", "127.0.0.0/8")


@pytest.mark.parametrize("ip", [
    "127.0.0.1", "10.1.2.3", "172.20.0.170", "192.168.1.1", "169.254.169.254", "100.64.0.1", "0.0.0.0", "224.0.0.1", "240.0.0.1",
    "255.255.255.255", "198.18.0.1", "::1", "::", "fe80::1", "fd00::1", "fec0::1", "ff02::1",
    "::ffff:10.0.0.1", "64:ff9b::a00:1", "2002:7f00:1::", "::127.0.0.1"])
def test_addresses_that_are_not_public_are_refused(ip):
    assert not outbound.allowed(ip)


@pytest.mark.parametrize("ip", ["8.8.8.8", "1.1.1.1", "2606:4700:4700::1111", "::ffff:8.8.8.8", "64:ff9b::808:808"])
def test_public_addresses_are_allowed(ip):
    assert outbound.allowed(ip)


def test_the_operator_can_allow_networks(monkeypatch):
    monkeypatch.setenv("OUTBOUND_ALLOWED_NETWORKS", "172.20.0.0/24, fd00:1::/64 nonsense")
    assert outbound.allowed("172.20.0.9") and outbound.allowed("fd00:1::5") and outbound.allowed("::ffff:172.20.0.9")
    assert not outbound.allowed("172.20.1.9") and not outbound.allowed("127.0.0.1")


def test_a_private_address_is_not_contacted(server):
    asked = []
    port = server(lambda h: asked.append(h.path) or says(200)(h))
    with pytest.raises(outbound.Refused):
        outbound.send("GET", f"http://127.0.0.1:{port}/")
    assert asked == []


def test_one_private_address_among_the_public_ones_is_enough_to_refuse(names):
    names["mixed.test"] = ["8.8.8.8", "10.0.0.1"]
    with pytest.raises(outbound.Refused):
        outbound.addresses("mixed.test", 80)


def test_a_name_that_does_not_resolve_is_refused(monkeypatch):
    def fails(*a, **kw):
        raise socket.gaierror
    monkeypatch.setattr(outbound.socket, "getaddrinfo", fails)
    with pytest.raises(outbound.Refused, match="cannot be resolved"):
        outbound.addresses("nowhere.test", 80)


def test_the_connection_goes_to_the_address_that_was_checked(names, monkeypatch):
    """The name is asked for once: a DNS that answers something else the second time changes nothing."""
    names["rebind.test"] = [["8.8.8.8"], ["127.0.0.1"]]
    to = []

    def connect(address, *a, **kw):
        to.append(address)
        raise ConnectionRefusedError
    monkeypatch.setattr(outbound.socket, "create_connection", connect)
    with pytest.raises(OSError):
        outbound.send("GET", "http://rebind.test/")
    assert to == [("8.8.8.8", 80)]


def test_an_answer_is_read_whole_and_the_host_keeps_its_name(server, names, loopback_allowed):
    seen = {}

    def answer(h):
        seen.update(path=h.path, host=h.headers["Host"], body=h.body, type=h.headers["Content-Type"])
        says(201, b"x" * 5000)(h)
    port = server(answer)
    names["hook.test"] = ["127.0.0.1"]
    with outbound.send("POST", f"http://hook.test:{port}/a b?c=d", json={"n": 1}, headers={"X-A": "1"}) as r:
        assert (r.status_code, b"".join(r.iter_content(1000))) == (201, b"x" * 5000)
    assert seen == {"path": "/a%20b?c=d", "host": f"hook.test:{port}", "body": b'{"n": 1}', "type": "application/json"}


def test_a_redirect_is_an_answer_unless_it_is_asked_for(server, loopback_allowed):
    port = server(says(302, Location="/other"))
    with outbound.send("POST", f"http://127.0.0.1:{port}/", json={}) as r:
        assert r.status_code == 302


def test_redirects_are_followed_and_every_address_is_checked(server, names, loopback_allowed):
    target = server(says(200, b"the image"))
    names["inside.test"] = ["10.0.0.1"]
    good, bad = server(says(302, Location=f"http://127.0.0.1:{target}/x")), server(says(302, Location="http://inside.test/x"))
    with outbound.send("GET", f"http://127.0.0.1:{good}/", redirects=5) as r:
        assert b"".join(r.iter_content(10)) == b"the image"
    with pytest.raises(outbound.Refused):
        outbound.send("GET", f"http://127.0.0.1:{bad}/", redirects=5)


def test_redirects_end(server, loopback_allowed):
    port = server(says(302, Location="/again"))
    with pytest.raises(outbound.Refused, match="too many redirects"):
        outbound.send("GET", f"http://127.0.0.1:{port}/", redirects=3)


@pytest.mark.parametrize("url", ["file:///etc/passwd", "ftp://example.com/x", "gopher://example.com/", "http://", "nothing", "http://[::1", "http://a:99999/"])
def test_only_http_urls(url):
    with pytest.raises(outbound.Refused):
        outbound.send("GET", url)


def test_a_login_in_the_url_is_not_sent_to_another_host(server, names, loopback_allowed):
    seen = []

    def end(h):
        seen.append(h.headers.get("Authorization"))
        says(200)(h)
    target = server(end)
    names["other.test"] = ["127.0.0.1"]

    def first(h):
        seen.append(h.headers.get("Authorization"))
        says(302, Location=f"http://other.test:{target}/")(h)
    outbound.send("GET", f"http://me:pw@127.0.0.1:{server(first)}/", redirects=1).close()
    assert seen == ["Basic bWU6cHc=", None]


def test_an_answer_that_ends_early_is_an_error(server, loopback_allowed):
    def cut(h):
        h.send_response(200)
        h.send_header("Content-Length", "100")
        h.end_headers()
        h.wfile.write(b"only this")
    with outbound.send("GET", f"http://127.0.0.1:{server(cut)}/") as r, pytest.raises(OSError):
        b"".join(r.iter_content(10))


@pytest.mark.parametrize("part", ["headers", "body"])
def test_the_whole_request_has_a_deadline(server, loopback_allowed, part):
    """A server that sends a byte now and then never runs into the timeout of one read."""
    def drip(h):
        try:
            if part == "body":
                h.send_response(200)
                h.end_headers()
            for _ in range(100):
                h.wfile.write(b"X")
                h.wfile.flush()
                time.sleep(0.05)
        except OSError:
            pass
    start = time.monotonic()
    with pytest.raises(TimeoutError):
        with outbound.send("GET", f"http://127.0.0.1:{server(drip)}/", timeout=2, deadline=0.4) as r:
            b"".join(r.iter_content(10))
    assert time.monotonic() - start < 2


def test_tls_checks_the_certificate_against_the_name(server, names, loopback_allowed, monkeypatch, tmp_path):
    cert, key = _certificate(tmp_path, "hook.test")
    names["hook.test"], names["other.test"] = ["127.0.0.1"], ["127.0.0.1"]
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)
    port = server(says(200, b"ok"), ctx)
    with pytest.raises(ssl.SSLCertVerificationError):   # nobody vouches for it
        outbound.send("GET", f"https://hook.test:{port}/")
    monkeypatch.setenv("SSL_CERT_FILE", str(cert))
    with outbound.send("GET", f"https://hook.test:{port}/", deadline=5) as r:
        assert b"".join(r.iter_content(10)) == b"ok"
    with pytest.raises(ssl.SSLCertVerificationError):
        outbound.send("GET", f"https://other.test:{port}/")


def _certificate(tmp_path, name):
    key = ec.generate_private_key(ec.SECP256R1())
    who = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(who).issuer_name(who).public_key(key.public_key()).serial_number(1)
            .not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(name)]), critical=False)
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True).sign(key, hashes.SHA256()))
    files = tmp_path / "cert.pem", tmp_path / "key.pem"
    files[0].write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    files[1].write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    return files


def test_a_proxy_from_the_environment_is_not_used(server, loopback_allowed, monkeypatch):
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")
    with outbound.send("GET", f"http://127.0.0.1:{server(says(200))}/") as r:
        assert r.status_code == 200


def test_a_body_of_bytes_is_sent_as_it_is(server, loopback_allowed):
    got = []

    def answer(h):
        got.append((h.body, h.headers["Content-Type"], h.headers["Content-Length"]))
        says(204)(h)
    body = b'{ "a":1}'
    with outbound.send("POST", f"http://127.0.0.1:{server(answer)}/", data=body, headers={"Content-Type": "application/json"}) as r:
        assert r.status_code == 204
    assert got == [(body, "application/json", "8")]
