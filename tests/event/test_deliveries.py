"""One tenant's webhook cannot hold up the deliveries of the others, and does not lead into the cloud."""
import contextlib
import http.server
import threading
from types import SimpleNamespace

import pytest
import services.event_worker.app.main as w


@pytest.fixture
def worker(monkeypatch):
    """The worker with event-api and the tenants' endpoints replaced; `posts` is what the endpoints got."""
    w.pending, w.subs, w.posts, w.updates = [], {}, [], {}
    monkeypatch.setattr(w, "_get_pending_deliveries", lambda: list(w.pending))
    monkeypatch.setattr(w, "_get_subscription", w.subs.get)
    monkeypatch.setattr(w, "_update_delivery", lambda did, status, *a: w.updates.__setitem__(did, (status, *a)))

    def send(method, url, headers, json, **kw):
        w.posts.append((url, headers))
        return contextlib.nullcontext(SimpleNamespace(status_code=200, iter_content=lambda n: iter([b"ok"])))
    monkeypatch.setattr(w.outbound, "send", send)
    return w


def add(worker, did, url, secret="s", payload='{"x": 1}', attempts=0):
    worker.subs[did] = {"endpoint_url": url, "secret": secret}
    worker.pending.append({"id": did, "subscription_id": did, "event_type": "volume.create.end", "payload": payload,
                           "attempt_count": attempts})


def test_a_subscription_without_a_secret_gets_its_event_unsigned(worker):
    add(worker, 1, "http://no-secret/", secret=None)

    worker.process_deliveries()

    (url, headers), = worker.posts
    assert url == "http://no-secret/"
    assert "X-CloudX-Signature" not in headers
    assert worker.updates[1][0] == "success"


def test_a_subscription_with_a_secret_gets_a_signed_event(worker):
    add(worker, 1, "http://signed/")

    worker.process_deliveries()

    assert worker.posts[0][1]["X-CloudX-Signature"].startswith("sha256=")


def test_a_delivery_that_cannot_be_made_does_not_stop_the_ones_after_it(worker):
    add(worker, 1, "http://broken/", payload="not json")
    add(worker, 2, "http://fine/")

    worker.process_deliveries()

    assert [url for url, _ in worker.posts] == ["http://fine/"]
    assert worker.updates[2][0] == "success"


def test_a_delivery_that_cannot_be_made_is_tried_again_later(worker):
    add(worker, 1, "http://broken/", payload="not json")

    worker.process_deliveries()

    status, _code, attempts, _error, next_retry_at = worker.updates[1]
    assert (status, attempts) == ("pending", 1)
    assert next_retry_at is not None


def test_a_delivery_that_cannot_be_made_is_given_up_after_the_last_attempt(worker):
    add(worker, 1, "http://broken/", payload="not json", attempts=worker.MAX_RETRY_ATTEMPTS - 1)

    worker.process_deliveries()

    assert worker.updates[1][0] == "failed"


@pytest.fixture
def inside():
    """Two servers on loopback: one inside the cloud, and an endpoint that redirects there. `asked` is what they were asked."""
    asked = []

    class Inside(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            asked.append("inside")
            self.send_response(500)
            self.end_headers()
            self.wfile.write(b"internal answer")

        def log_message(self, *a):
            pass

    class Endpoint(Inside):
        def do_POST(self):
            asked.append("endpoint")
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{servers[0].server_port}/")
            self.end_headers()
    servers = [http.server.ThreadingHTTPServer(("127.0.0.1", 0), h) for h in (Inside, Endpoint)]
    for s in servers:
        threading.Thread(target=s.serve_forever, daemon=True).start()
    yield SimpleNamespace(asked=asked, endpoint=f"http://127.0.0.1:{servers[1].server_port}/hook")
    for s in servers:
        s.shutdown()
        s.server_close()


def test_a_redirect_is_not_followed(inside, monkeypatch):
    monkeypatch.setenv("OUTBOUND_ALLOWED_NETWORKS", "127.0.0.0/8")
    code, text = w._deliver_webhook(inside.endpoint, None, "t", "1", {})
    assert (code, inside.asked) == (302, ["endpoint"])
    assert "redirect" in text


def test_the_address_is_checked_again_at_every_delivery(inside):
    code, text = w._deliver_webhook(inside.endpoint, None, "t", "1", {})
    assert code < 0 and "non-public" in text
    assert inside.asked == []


def test_private_endpoints_work_when_the_operator_turns_the_guard_off(inside, monkeypatch):
    monkeypatch.setattr(w, "ALLOW_PRIVATE", True)
    assert w._deliver_webhook(inside.endpoint, None, "t", "1", {})[0] == 302


@pytest.mark.parametrize("error, code", [(TimeoutError("x"), -1), (ConnectionRefusedError("x"), -2)])
def test_errors_of_a_delivery(monkeypatch, error, code):
    def send(*a, **kw):
        raise error
    monkeypatch.setattr(w.outbound, "send", send)
    assert w._deliver_webhook("http://x.test/", None, "t", "1", {})[0] == code


def test_a_body_that_never_ends_does_not_undo_the_answer(monkeypatch):
    def body(n):
        yield b"ok"
        raise TimeoutError
    monkeypatch.setattr(w.outbound, "send", lambda *a, **kw: contextlib.nullcontext(SimpleNamespace(status_code=200, iter_content=body)))
    assert w._deliver_webhook("http://x.test/", None, "t", "1", {}) == (200, "ok")
