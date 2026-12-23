"""How many queues and how much in messages a project and its domain may have."""
import pytest


@pytest.fixture(autouse=True)
def small(mq, monkeypatch):
    monkeypatch.setattr(mq.m.quota, "MIB", 100)      # a "MiB" of 100 bytes


def test_number_of_queues(mq):
    mq.limits = {"max_queues": 2}
    mq.queue("a"), mq.queue("b")
    r = mq.put("/queues/c")
    assert r.status_code == 413 and "max_queues (2)" in r.json()["detail"]
    assert mq.put("/queues/a").status_code == 409
    mq.who["project_id"] = "p2"
    mq.queue("c")


def test_topics_count_as_queues(mq):
    mq.limits = {"max_queues": 2}
    mq.queue("a"), mq.topic("a")
    assert "max_queues (2)" in mq.put("/topics/b").json()["detail"] and mq.put("/queues/b").status_code == 413


def test_every_copy_of_a_published_message_counts(mq):
    mq.limits = {"max_message_mb": 1}
    mq.topic()
    for q in ("a", "b"):
        mq.queue(q)
        mq.subscribe(queue=q)
    assert mq.publish("x" * 49).status_code == 413
    assert mq.publish("x" * 48).status_code == 201


def test_size_of_all_messages_of_the_project(mq):
    mq.limits = {"max_message_mb": 1}
    mq.queue("a"), mq.queue("b")
    assert mq.push("x" * 58, q="a", ttl=60).status_code == 201            # 60 with the quotes
    r = mq.push("x" * 39, q="b")
    assert r.status_code == 413 and "max_message_mb (1)" in r.json()["detail"]
    assert mq.counters("b") == (0, 0)
    assert mq.push("x" * 38, q="b").status_code == 201
    mq.post("/queues/a/pop")
    assert mq.push("x" * 58, q="b").status_code == 201


def test_domain(mq):
    mq.limits = {"max_queues": 9, "max_message_mb": 9, "domain": {"domain_id": "d", "project_ids": ["p1", "p2"], "caps": {"max_queues": 2, "max_message_mb": 1}}}
    mq.queue("a")
    mq.push("x" * 58, q="a")
    mq.who["project_id"] = "p2"
    mq.queue("a")
    assert "Domain quota" in mq.put("/queues/b").json()["detail"]
    r = mq.push("x" * 58, q="a")
    assert r.status_code == 413 and "Domain quota" in r.json()["detail"]


def test_the_limits_are_those_of_the_project_of_the_queue(mq):
    q = mq.queue()
    mq.who = {"project_id": "p9", "role": "admin"}
    mq.asked.clear()
    mq.push("a", q=q["id"])
    assert mq.asked[0].endswith("/internal/projects/p1/quota")


def test_no_answer_from_auth_means_no_limit(mq, monkeypatch):
    def down(*a, **k):
        raise mq.m.quota.requests.ConnectionError("down")
    monkeypatch.setattr(mq.m.quota.requests, "get", down)
    mq.queue()
    assert mq.push("a").status_code == 201


def test_auth_is_not_asked_for_every_message(mq, monkeypatch):
    monkeypatch.setattr(mq.m.quota, "KEPT", 10)
    mq.queue()
    mq.push("a"), mq.push("b")
    assert len(mq.asked) == 1


def test_usage(mq):
    mq.limits = {"max_queues": 5, "max_message_mb": 2}
    mq.queue()
    mq.push("abc")
    assert mq.get("/usage").json() == {"project_id": "p1", "queues": 1, "topics": 0, "max_queues": 5, "messages": 1, "bytes": 5, "max_bytes": 200}


def test_a_dead_letter_move_needs_no_room(mq):
    mq.limits = {"max_message_mb": 1}
    mq.queue("dead"), mq.queue("jobs", dead_letter_queue="dead", max_claims=1)
    mq.push("x" * 98)
    mq.take(ttl=30)
    mq.at(31)
    mq.take()
    assert mq.counters("dead") == (1, 100)
