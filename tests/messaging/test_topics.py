"""Topics: what is published goes to every subscription; subscriptions of queues."""
import pytest


def test_a_message_goes_to_every_queue(mq):
    mq.topic()
    mq.queue("a", default_ttl=600), mq.queue("b", default_delay=30), mq.queue("other")
    mq.subscribe(queue="a"), mq.subscribe(queue="b")
    r = mq.publish({"n": 1}, "two")
    assert r.status_code == 201 and len(r.json()["ids"]) == 2 and r.json()["subscriptions"] == 2
    assert mq.bodies("a") == mq.bodies("b") == [{"n": 1}, "two"] and mq.bodies("other") == []
    m = mq.get("/queues/a/messages").json()["items"][0]
    assert 590 < m["ttl"] <= 600                                                # the settings of each queue apply
    assert mq.get("/queues/b/messages").json()["items"][0]["state"] == "delayed"
    assert (m["origin"]["topic"], m["origin"]["topic_message_id"]) == ("news", r.json()["ids"][0]) and m["origin"]["published_at"]
    assert mq.counters("a") == mq.counters("b") == (2, 13)


def test_without_subscriptions_it_goes_nowhere(mq):
    mq.topic()
    r = mq.publish("a")
    assert r.status_code == 201 and r.json()["subscriptions"] == 0


def test_settings(mq):
    t = mq.topic(description="d", metadata={"team": "x"})
    assert (t["name"], t["description"], t["metadata"], t["subscriptions"], t["project_id"]) == ("news", "d", {"team": "x"}, 0, "p1")
    assert mq.put("/topics/news").status_code == 409
    assert mq.put("/topics/no.dots").status_code == 422
    assert mq.put("/topics/x", json={"nope": 1}).status_code == 422
    assert mq.patch("/topics/news", json={"description": "e"}).json()["metadata"] == {"team": "x"}
    assert mq.patch("/topics/news", json={}).status_code == 422
    assert mq.patch("/topics/news", json={"description": None}).status_code == 422
    assert mq.get("/topics/news").json()["description"] == "e"
    assert [i["name"] for i in mq.get("/topics").json()["items"]] == ["news"]
    assert mq.delete("/topics/news").status_code == 204 and mq.get("/topics/news").status_code == 404


def test_a_topic_and_a_queue_may_have_the_same_name(mq):
    mq.topic("jobs"), mq.queue("jobs")
    mq.subscribe("jobs", queue="jobs")
    mq.publish(1, topic="jobs")
    assert mq.bodies("jobs") == [1]


def test_subscriptions_are_listed_and_deleted(mq):
    mq.topic(), mq.queue("a")
    s = mq.subscribe(queue="a")
    assert (s["type"], s["queue"], s["url"], s["expires_at"], s["topic"]) == ("queue", "a", None, None, "news") and "secret" not in s
    assert mq.get("/topics/news/subscriptions").json()["items"] == [s] and mq.get(f"/topics/news/subscriptions/{s['id']}").json() == s
    assert mq.get("/topics/news").json()["subscriptions"] == 1
    assert mq.post("/topics/news/subscriptions", json={"queue": "a"}).status_code == 409
    assert mq.delete(f"/topics/news/subscriptions/{s['id']}").status_code == 204
    assert mq.delete(f"/topics/news/subscriptions/{s['id']}").status_code == 404
    mq.publish("a")
    assert mq.bodies("a") == []


@pytest.mark.parametrize("fields", [{}, {"queue": "a", "url": "https://example.org/"}, {"queue": "a", "dead_letter_queue": "a"}, {"queue": "a", "secret": "x" * 32},
                                    {"queue": "a", "ttl": 59}, {"queue": None}, {"queue": "a", "nope": 1}])
def test_a_subscription_that_makes_no_sense(mq, fields):
    mq.topic(), mq.queue("a")
    assert mq.post("/topics/news/subscriptions", json=fields).status_code == 422


def test_a_subscription_is_of_the_topic_in_the_path(mq):
    mq.topic("one"), mq.topic("two"), mq.queue("a")
    s = mq.subscribe("one", queue="a")
    for method in ("GET", "DELETE"):
        assert mq.request(method, f"/topics/two/subscriptions/{s['id']}").status_code == 404


def test_a_subscription_can_end(mq):
    mq.topic(), mq.queue("a")
    s = mq.subscribe(queue="a", ttl=60)
    assert s["expires_at"].endswith("Z")
    mq.publish("in time")
    mq.at(61)
    assert mq.publish("late").json()["subscriptions"] == 0
    assert mq.bodies("a") == ["in time"]
    r = mq.patch(f"/topics/news/subscriptions/{s['id']}", json={"ttl": None})      # it was not removed yet
    assert r.status_code == 200 and r.json()["expires_at"] is None
    assert mq.publish("again").json()["subscriptions"] == 1
    mq.patch(f"/topics/news/subscriptions/{s['id']}", json={"ttl": 60})
    mq.at(200)
    mq.m.sweeper.sweep_once()
    assert mq.get("/topics/news/subscriptions").json()["items"] == []


def test_a_subscribed_queue_is_not_deleted(mq):
    mq.topic(), mq.queue("a")
    s = mq.subscribe(queue="a")
    r = mq.delete("/queues/a")
    assert r.status_code == 409 and "news" in r.json()["detail"]
    mq.delete(f"/topics/news/subscriptions/{s['id']}")
    assert mq.delete("/queues/a").status_code == 204


def test_an_ended_subscription_does_not_hold_its_queue(mq):
    mq.topic(), mq.queue("a")
    mq.subscribe(queue="a", ttl=60)
    mq.at(61)
    assert mq.delete("/queues/a").status_code == 204 and mq.get("/topics/news/subscriptions").json()["items"] == []


def test_deleting_a_topic_leaves_the_messages_in_the_queues(mq):
    mq.topic(), mq.queue("a")
    mq.subscribe(queue="a")
    mq.publish("a")
    assert mq.delete("/topics/news").status_code == 204
    assert mq.bodies("a") == ["a"] and mq.delete("/queues/a").status_code == 204


def test_all_queues_get_it_or_none(mq, monkeypatch):
    monkeypatch.setattr(mq.m.store, "MAX_MESSAGES", 2)
    mq.topic(), mq.queue("a"), mq.queue("full"), mq.queue("z")
    for q in ("a", "full", "z"):
        mq.subscribe(queue=q)
    mq.push(1, 2, q="full", ttl=60)
    r = mq.publish("x")
    assert r.status_code == 429 and "full" in r.json()["detail"]
    assert mq.bodies("a") == mq.bodies("z") == [] and mq.counters("a") == (0, 0)
    mq.at(61)                                                                    # what is expired makes room
    assert mq.publish("x").status_code == 201 and mq.bodies("full") == ["x"]


def test_a_message_too_large_for_a_queue_is_refused(mq):
    mq.topic(), mq.queue("small", max_message_bytes=5), mq.queue("a")
    mq.subscribe(queue="a"), mq.subscribe(queue="small")
    r = mq.publish("1234")
    assert r.status_code == 413 and "small" in r.json()["detail"] and mq.bodies("a") == []
    assert mq.publish("123").status_code == 201


@pytest.mark.parametrize("raw, status", [('{"messages":[]}', 422), ('{"messages":[{"body":NaN}]}', 422), ('{"messages":[{"body":1,"ttl":60}]}', 422),
                                         ('{"messages":[{"body":"' + "x" * 65536 + '"}]}', 413), ('{"messages":[' + ",".join(['{"body":1}'] * 11) + "]}", 422)])
def test_messages_that_are_refused(mq, raw, status):
    mq.topic()
    assert mq.post("/topics/news/messages", content=raw, headers={"Content-Type": "application/json"}).status_code == status


def test_a_topic_has_a_largest_number_of_subscriptions(mq, monkeypatch):
    monkeypatch.setattr(mq.m.topics, "MAX_SUBSCRIPTIONS", 2)
    mq.topic()
    for q in ("a", "b", "c"):
        mq.queue(q)
    mq.subscribe(queue="a", ttl=60), mq.subscribe(queue="b")
    assert mq.post("/topics/news/subscriptions", json={"queue": "c"}).status_code == 413
    mq.at(61)
    mq.subscribe(queue="c")                                                       # an ended one does not count


def test_a_dead_letter_move_keeps_the_topic(mq):
    mq.topic(), mq.queue("dead"), mq.queue("a", dead_letter_queue="dead", max_claims=1)
    mq.subscribe(queue="a")
    mq.publish("x")
    mq.take("a", ttl=30)
    mq.at(31)
    mq.take("a")
    o = mq.get("/queues/dead/messages").json()["items"][0]["origin"]
    assert (o["topic"], o["queue"]) == ("news", "a") and o["topic_message_id"]
