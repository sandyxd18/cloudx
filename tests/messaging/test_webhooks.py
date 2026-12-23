"""Subscriptions of URLs: signing, retries, dead letters, limits, and what several senders do."""
import hashlib
import hmac
import json
import time

import pytest

from shared import webhooks


@pytest.fixture
def sub(mq, hook):
    mq.topic()
    s = mq.subscribe(url=hook.url + "/in?x=1")
    s["path"] = f"/topics/news/subscriptions/{s['id']}"
    return s


def deliveries(mq, s):
    return mq.get(s["path"] + "/deliveries").json()["items"]


def test_it_is_posted_and_signed(mq, hook, sub):
    mid = mq.publish({"n": "é"}).json()["ids"][0]
    assert hook.got == []                                                        # publishing does not wait for it
    hook.run()
    (path, headers, raw), = hook.got
    said = json.loads(raw)
    assert path == "/in?x=1" and said["body"] == {"n": "é"} and headers["Content-Type"] == "application/json"
    assert (said["id"], said["topic"], said["subscription_id"]) == (mid, "news", sub["id"]) and said["published_at"].endswith("Z")
    assert headers["X-CloudX-Message-Id"] == mid and abs(int(headers["X-CloudX-Timestamp"]) - time.time()) < 60
    signed = headers["X-CloudX-Timestamp"].encode() + b"." + raw
    assert headers["X-CloudX-Signature"] == "sha256=" + hmac.new(sub["secret"].encode(), signed, hashlib.sha256).hexdigest()
    d, = deliveries(mq, sub)
    assert (d["state"], d["attempts"], d["response_code"], d["error"], d["message_id"]) == ("delivered", 1, 200, None, mid)
    hook.run()
    assert len(hook.got) == 1


def test_the_secret_is_shown_once(mq, hook, sub):
    assert len(sub["secret"]) >= 32
    for r in (mq.get(sub["path"]), mq.get("/topics/news/subscriptions"), mq.patch(sub["path"], json={"ttl": 600})):
        assert r.status_code == 200 and sub["secret"] not in r.text
    mine = "my-own-secret-of-some-length"
    r = mq.patch(sub["path"], json={"secret": mine})
    assert r.status_code == 200 and mine not in r.text
    mq.publish(1)
    hook.run()
    _, h, raw = hook.got[0]
    assert h["X-CloudX-Signature"] == "sha256=" + hmac.new(mine.encode(), h["X-CloudX-Timestamp"].encode() + b"." + raw, hashlib.sha256).hexdigest()
    assert mq.patch(sub["path"], json={"secret": "short"}).status_code == 422
    assert mq.patch(sub["path"], json={"secret": None}).status_code == 422


@pytest.mark.parametrize("url", ["ftp://example.org/", "example.org", "http://", "http://10.0.0.1/", "http://169.254.169.254/latest", "http://localhost:8000/", "https://[::1]/",
                                 "https://example.org/" + "x" * 2048, "http://exa mple.org/", "http://8.8.8.8:99999/"])
def test_urls_that_are_refused(mq, url):
    mq.topic()
    assert mq.post("/topics/news/subscriptions", json={"url": url}).status_code == 422


def test_the_same_url_once_per_topic(mq, hook, sub):
    assert mq.post("/topics/news/subscriptions", json={"url": hook.url + "/in?x=1"}).status_code == 409


def test_a_url_that_became_private_is_not_called(mq, hook, sub, monkeypatch):
    mq.publish(1)
    monkeypatch.setenv("OUTBOUND_ALLOWED_NETWORKS", "")
    hook.run()
    d, = deliveries(mq, sub)
    assert hook.got == [] and d["state"] == "pending" and d["response_code"] is None and "non-public" in d["error"]


def test_a_redirect_is_not_followed(mq, hook, sub):
    hook.status = 302
    mq.publish(1)
    hook.run()
    assert [p for p, _, _ in hook.got] == ["/in?x=1"] and "redirect" in deliveries(mq, sub)[0]["error"]


def test_retries_with_longer_and_longer_waits_then_it_failed(mq, hook, sub):
    hook.status = 500
    mq.publish("x")
    waits, t = mq.m.webhooks.WAITS, 0
    assert len(waits) == 4 and list(waits) == sorted(set(waits))
    for i, wait in enumerate(waits, 1):
        hook.run()
        d, = deliveries(mq, sub)
        assert (d["state"], d["attempts"], d["response_code"], d["error"]) == ("pending", i, 500, "HTTP 500") and d["next_try_in"] <= wait
        mq.at(t + wait - 5)
        hook.run()
        assert len(hook.got) == i                                                # not before its time
        t += wait + 5
        mq.at(t)
    hook.run()
    d, = deliveries(mq, sub)
    assert (d["state"], d["attempts"], d["next_try_in"]) == ("failed", 5, None) and len(hook.got) == 5
    mq.at(t + 9999)
    hook.run()
    assert len(hook.got) == 5
    assert len({h["X-CloudX-Message-Id"] for _, h, _ in hook.got}) == 1
    assert mq.get("/usage").json()["bytes"] == 0


def test_a_failed_one_goes_to_the_dead_letter_queue(mq, hook, monkeypatch):
    monkeypatch.setattr(mq.m.webhooks, "WAITS", ())
    mq.topic(), mq.queue("dead", default_ttl=9000)
    s = mq.subscribe(url=hook.url, dead_letter_queue="dead")
    assert s["dead_letter_queue"] == "dead"
    hook.status = 404
    mid = mq.publish({"a": 1}).json()["ids"][0]
    hook.run()
    m, = mq.get("/queues/dead/messages").json()["items"]
    assert m["body"] == {"a": 1} and m["ttl"] > 8000
    o = m["origin"]
    assert (o["topic"], o["topic_message_id"], o["subscription_id"], o["url"], o["attempts"], o["error"]) == ("news", mid, s["id"], hook.url, 1, "HTTP 404")
    assert mq.counters("dead") == (1, 8)
    r = mq.delete("/queues/dead")
    assert r.status_code == 409 and "news" in r.json()["detail"]
    assert mq.patch(f"/topics/news/subscriptions/{s['id']}", json={"dead_letter_queue": None}).json()["dead_letter_queue"] is None
    assert mq.delete("/queues/dead").status_code == 204


def test_a_full_dead_letter_queue_loses_nothing(mq, hook, monkeypatch):
    monkeypatch.setattr(mq.m.webhooks, "WAITS", ())
    monkeypatch.setattr(mq.m.store, "MAX_MESSAGES", 1)
    mq.topic(), mq.queue("dead")
    s = mq.subscribe(url=hook.url, dead_letter_queue="dead")
    s["path"] = f"/topics/news/subscriptions/{s['id']}"
    mq.push("old", q="dead", ttl=86400)
    hook.status = 500
    mq.publish("x")
    hook.run()
    d, = deliveries(mq, s)
    assert d["state"] == "pending" and "dead" in d["error"] and mq.bodies("dead") == ["old"]
    mq.post("/queues/dead/purge")
    mq.at(3600)
    hook.run()
    assert mq.bodies("dead") == ["x"] and deliveries(mq, s)[0]["state"] == "failed"


def test_an_endpoint_that_is_down_does_not_stop_the_topic(mq, hook, monkeypatch):
    monkeypatch.setattr(mq.m.webhooks, "MAX_WAITING", 2)
    mq.topic(), mq.queue("a"), mq.queue("dead")
    mq.subscribe(queue="a")
    s = mq.subscribe(url=hook.url, dead_letter_queue="dead")
    s["path"] = f"/topics/news/subscriptions/{s['id']}"
    assert mq.publish(1, 2, 3).status_code == 201
    assert mq.bodies("a") == [1, 2, 3] and mq.bodies("dead") == [3]
    assert sorted(d["state"] for d in deliveries(mq, s)) == ["failed", "pending", "pending"]
    assert mq.get(s["path"]).json()["waiting"] == 2


def test_one_attempt_at_a_time_and_a_dead_sender_is_replaced(mq, hook, sub):
    mq.publish("x")
    w = mq.m.webhooks
    job, = w.pick(5)
    assert w.pick(5) == []                                                       # held by the first sender
    mq.at(w.LEASE + 1)
    again, = w.pick(5)
    assert again.delivery_id == job.delivery_id
    w.finish(job, 500, "HTTP 500")                                                # the first one was only slow; its result no longer counts
    assert deliveries(mq, sub)[0]["attempts"] == 0
    w.finish(again, 200, None)
    assert deliveries(mq, sub)[0]["state"] == "delivered"
    assert w.LEASE > webhooks.DEADLINE + 10


def test_senders_are_shared_between_subscriptions_and_projects(mq, hook):
    w = mq.m.webhooks
    for project in ("p1", "p2"):
        mq.who["project_id"] = project
        mq.topic()
        for i in range(w.PER_PROJECT):
            mq.subscribe(url=f"{hook.url}/{i}")
        mq.publish(*range(5))
    jobs = []
    while more := w.pick(100):
        jobs += more
    by_project = {p: [j for j in jobs if j.project_id == p] for p in ("p1", "p2")}
    assert [len(v) for v in by_project.values()] == [w.PER_PROJECT] * 2
    assert max([j.subscription_id for j in jobs].count(s) for s in {j.subscription_id for j in jobs}) <= w.PER_SUBSCRIPTION
    assert w.PER_SUBSCRIPTION < w.PER_PROJECT


def test_one_job_that_breaks_does_not_stop_the_others(mq, hook, sub, monkeypatch):
    from shared import outbound
    real = outbound.send

    def once(method, url, **kw):
        if json.loads(kw["data"])["body"] == "bad":
            raise RuntimeError("boom")
        return real(method, url, **kw)
    monkeypatch.setattr(outbound, "send", once)
    mq.publish("bad", "good")
    hook.run()
    assert hook.bodies() == ["good"]
    assert {d["state"]: d["attempts"] for d in deliveries(mq, sub)} == {"pending": 1, "delivered": 1}


def test_waiting_messages_count_for_the_quota(mq, hook, sub, monkeypatch):
    monkeypatch.setattr(mq.m.quota, "MIB", 100)
    mq.limits = {"max_message_mb": 1}
    assert mq.publish("x" * 58).status_code == 201
    u = mq.get("/usage").json()
    assert (u["bytes"], u["messages"], u["topics"]) == (60, 1, 1)
    assert mq.publish("x" * 58).status_code == 413
    hook.run()
    assert mq.get("/usage").json()["bytes"] == 0 and mq.publish("x" * 58).status_code == 201


def test_deleting_the_subscription_stops_it(mq, hook, sub):
    mq.publish(1, 2)
    job, = mq.m.webhooks.pick(5)
    assert mq.delete(sub["path"]).status_code == 204
    mq.m.webhooks.finish(job, 200, None)
    hook.run()
    assert hook.got == [] and mq.get("/usage").json()["bytes"] == 0


def test_what_waits_is_sent_after_the_subscription_ended(mq, hook):
    mq.topic()
    mq.subscribe(url=hook.url, ttl=60)
    mq.publish("in time")
    mq.at(61)
    mq.m.sweeper.sweep_once()
    assert len(mq.get("/topics/news/subscriptions").json()["items"]) == 1
    hook.run()
    mq.m.sweeper.sweep_once()
    assert hook.bodies() == ["in time"] and mq.get("/topics/news/subscriptions").json()["items"] == []


def test_finished_deliveries_go_after_a_while(mq, hook, sub, monkeypatch):
    monkeypatch.setattr(mq.m.webhooks, "KEEP", {"delivered": 2, "failed": 5})
    monkeypatch.setattr(mq.m.webhooks, "WAITS", ())
    mq.publish(*range(4))
    hook.run()
    hook.status = 500
    mq.publish("bad")
    hook.run()
    mq.m.sweeper.sweep_once()
    assert [d["state"] for d in deliveries(mq, sub)] == ["failed", "delivered", "delivered"]     # the newest first
    mq.at(7 * 86400 + 60)
    mq.m.sweeper.sweep_once()
    assert deliveries(mq, sub) == []


def test_deliveries_in_pages_and_by_state(mq, hook, sub):
    mq.publish(*range(3))
    hook.run()
    mq.publish("new")
    page = mq.get(sub["path"] + "/deliveries?limit=2").json()
    assert len(page["items"]) == 2 and page["next"] == page["items"][1]["id"]
    rest = mq.get(sub["path"] + f"/deliveries?limit=2&marker={page['next']}").json()
    assert len(rest["items"]) == 2 and rest["next"] is None
    assert len(mq.get(sub["path"] + "/deliveries?state=pending").json()["items"]) == 1
    assert mq.get(sub["path"] + "/deliveries?state=nope").status_code == 422


def test_the_thread_sends_without_being_asked(mq, hook, sub):
    """The real loop: publishing wakes it up."""
    stop = mq.m.webhooks.start()
    try:
        mq.publish(*range(10))
        until = time.monotonic() + 10
        while len(hook.got) < 10 and time.monotonic() < until:
            time.sleep(0.02)
        assert sorted(hook.bodies()) == list(range(10))
    finally:
        stop()
