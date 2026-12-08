"""One tenant's webhook cannot hold up the deliveries of the others."""
import pytest
import services.event_worker.app.main as w


class Answer:
    status_code = 200
    text = "ok"


@pytest.fixture
def worker(monkeypatch):
    """The worker with event-api and the tenants' endpoints replaced; `posts` is what the endpoints got."""
    w.pending, w.subs, w.posts, w.updates = [], {}, [], {}
    monkeypatch.setattr(w, "_get_pending_deliveries", lambda: list(w.pending))
    monkeypatch.setattr(w, "_get_subscription", w.subs.get)
    monkeypatch.setattr(w, "_update_delivery", lambda did, status, *a: w.updates.__setitem__(did, (status, *a)))

    def post(url, headers, json, timeout):
        w.posts.append((url, headers))
        return Answer()
    monkeypatch.setattr(w.requests, "post", post)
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
