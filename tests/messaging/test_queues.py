"""Queues and their settings, messages, claims."""
import json

import pytest


def test_flow_claim_ack_and_redelivery(mq):
    assert mq.put("/queues/jobs").status_code == 201
    assert mq.put("/queues/jobs").status_code == 409
    ids = mq.push({"n": 1}, "two", 3).json()["ids"]
    assert (mq.stats()["total"], mq.stats()["free"], mq.stats()["claimed"]) == (3, 3, 0)
    assert mq.bodies() == [{"n": 1}, "two", 3]                                 # peek does not claim
    r = mq.take(limit=2)
    assert [i["body"] for i in r["items"]] == [{"n": 1}, "two"]               # FIFO
    assert mq.take(limit=5)["items"][0]["body"] == 3                          # claimed ones are skipped
    mid = r["items"][0]["id"]
    assert mq.delete(f"/queues/jobs/messages/{mid}").status_code == 409        # needs the claim_id
    assert mq.delete(f"/queues/jobs/messages/{mid}?claim_id=wrong").status_code == 409
    assert mq.delete(f"/queues/jobs/messages/{mid}?claim_id={r['claim_id']}").status_code == 204
    assert mq.delete(f"/queues/jobs/claims/{r['claim_id']}").status_code == 204   # releases the other one
    again = mq.take()["items"]
    assert [i["body"] for i in again] == ["two"] and again[0]["deliveries"] == 2
    assert ids[0] == mid
    assert mq.counters()[0] == 2


def test_an_expired_claim_comes_back_and_an_expired_message_does_not(mq):
    mq.queue()
    mq.push("a", ttl=1000)
    mq.push("b", ttl=100)
    first = mq.take(limit=1, ttl=60)
    mq.at(101)
    got = mq.take()["items"]
    assert [g["body"] for g in got] == ["a"] and got[0]["deliveries"] == 2
    assert mq.delete(f"/queues/jobs/messages/{got[0]['id']}?claim_id={first['claim_id']}").status_code == 409   # it is somebody else's now
    assert mq.stats()["total"] == 1


def test_a_message_stays_while_it_is_claimed_even_when_its_time_is_over(mq):
    mq.queue()
    mq.push("a", ttl=60)
    c = mq.take(ttl=300)
    mq.at(200)
    mq.m.sweeper.sweep_once()
    assert mq.stats()["claimed"] == 1 and mq.bodies() == ["a"]
    assert mq.get(f"/queues/jobs/claims/{c['claim_id']}").json()["items"][0]["ttl"] == 0
    assert mq.delete(f"/queues/jobs/messages/{c['items'][0]['id']}?claim_id={c['claim_id']}").status_code == 204
    mq.push("b", ttl=60)
    mq.take(ttl=100)
    mq.at(200 + 101)
    assert mq.take()["items"] == [] and mq.stats()["total"] == 0


def test_validation(mq):
    assert mq.put("/queues/bad name").status_code == 422
    assert mq.put("/queues/x%0A").status_code == 422
    mq.queue()
    assert mq.push("x", ttl=5).status_code == 422
    assert mq.push(*range(11)).status_code == 422
    assert mq.push("x" * 70000).status_code == 413
    assert mq.post("/queues/jobs/claims?ttl=1").status_code == 422
    assert mq.push("x", q="nope").status_code == 404
    assert mq.get("/queues/jobs/messages/99999999999999999999").status_code in (404, 422)
    assert mq.get("/queues/jobs/messages?marker=99999999999999999999").status_code in (200, 422)


@pytest.mark.parametrize("body", ['NaN', '[1, Infinity]', '"\\ud800"', '{"\\udfff": 1}', "[" * 400 + "]" * 400])
def test_a_body_that_could_not_be_stored_or_read_again_is_refused(mq, body):
    mq.queue()
    r = mq.post("/queues/jobs/messages", content='{"messages": [{"body": %s}]}' % body, headers={"Content-Type": "application/json"})
    assert r.status_code == 422, r.text
    assert mq.counters() == (0, 0)


def test_other_odd_bodies_come_back_as_they_were(mq):
    mq.queue()
    odd = ["\x00", "é😀", None, 0, "", [], {"a": {"b": [1.5, True]}}, json.loads("[" * 90 + "]" * 90)]
    assert mq.push(*odd).status_code == 201
    assert mq.bodies() == odd and [i["body"] for i in mq.take()["items"]] == odd


def test_a_full_queue(mq, monkeypatch):
    mq.queue()
    monkeypatch.setattr(mq.m.store, "MAX_MESSAGES", 2)
    assert mq.push(1, 2, ttl=60).status_code == 201
    assert mq.push(3).status_code == 429
    mq.at(61)                                # what expired makes room before the sweeper comes
    assert mq.push(3).status_code == 201 and mq.counters()[0] == 1


def test_settings(mq):
    q = mq.queue()
    assert (q["default_ttl"], q["default_delay"], q["max_message_bytes"], q["max_claims"], q["dead_letter_queue"], q["metadata"], q["description"]) == (
        3600, 0, 65536, None, None, {}, "")
    r = mq.patch("/queues/jobs", json={"description": "work", "metadata": {"team": "a"}, "default_ttl": 120, "default_delay": 30, "max_message_bytes": 1024})
    assert r.status_code == 200, r.text
    assert mq.get("/queues/jobs").json() == r.json() and r.json()["metadata"] == {"team": "a"}
    mq.push("a")
    m = mq.get("/queues/jobs/messages").json()["items"][0]
    assert 110 < m["ttl"] <= 120 and m["state"] == "delayed" and 20 < m["delay"] <= 30
    assert mq.push("x" * 1023).status_code == 413      # with the two quotes
    assert mq.patch("/queues/jobs", json={"description": None}).status_code == 422
    assert mq.patch("/queues/jobs", json={}).status_code == 422
    assert mq.patch("/queues/jobs", json={"colour": "red"}).status_code == 422
    listed = mq.get("/queues").json()["items"]
    assert [(i["name"], i["messages"], i["bytes"]) for i in listed] == [("jobs", 1, 3)]


@pytest.mark.parametrize("bad", [{"default_ttl": 59}, {"default_ttl": 14 * 86400 + 1}, {"default_delay": 901}, {"default_delay": -1}, {"max_message_bytes": 0},
                                 {"max_message_bytes": 65537}, {"default_ttl": 60, "default_delay": 60}, {"description": "a\x00"}, {"description": "x" * 256},
                                 {"metadata": {"k": "v\x00"}}, {"metadata": {"": "v"}}, {"metadata": {str(i): "v" for i in range(51)}}, {"max_claims": 3},
                                 {"dead_letter_queue": "dead"}, {"dead_letter_queue": "jobs", "max_claims": 3}, {"dead_letter_queue": "dead", "max_claims": 0}])
def test_bad_settings(mq, bad):
    mq.queue("dead")
    assert mq.put("/queues/jobs", json=bad).status_code in (404, 422)
    mq.queue()
    assert mq.patch("/queues/jobs", json=bad).status_code == 422
    assert mq.get("/queues/jobs").json()["default_ttl"] == 3600


def test_a_delayed_message_comes_later(mq):
    mq.queue(default_delay=10)
    mq.push("later", delay=60)
    mq.push("soon")
    mq.push("now", delay=0)
    assert mq.stats()["delayed"] == 2
    assert [i["body"] for i in mq.take()["items"]] == ["now"]
    mq.at(11)
    assert [i["body"] for i in mq.take()["items"]] == ["soon"]
    mq.at(61)
    assert [i["body"] for i in mq.take()["items"]] == ["later"]
    assert mq.push("x", delay=901).status_code == 422
    assert mq.push("x", delay=60, ttl=60).status_code == 422       # it would be gone before anybody could have it


def test_a_claim_can_be_seen_and_renewed(mq):
    mq.queue()
    mq.push("a", "b")
    c = mq.take(ttl=60)
    url = f"/queues/jobs/claims/{c['claim_id']}"
    r = mq.get(url).json()
    assert [i["body"] for i in r["items"]] == ["a", "b"] and 50 < r["ttl"] <= 60 and r["claim_id"] == c["claim_id"]
    mq.at(50)
    assert mq.patch(f"{url}?ttl=100").json()["ttl"] > 90
    assert mq.patch(f"{url}?ttl=5").status_code == 422
    mq.at(140)
    assert mq.take()["items"] == [] and mq.get(url).status_code == 200
    mq.at(151)
    assert mq.get(url).status_code == 404 and mq.patch(url).status_code == 404 and mq.delete(url).status_code == 404   # too late
    assert len(mq.take()["items"]) == 2


def test_messages_are_listed_in_pages(mq):
    mq.queue()
    mq.push(*range(10))
    mq.push(10, 11)
    seen, marker, pages = [], None, 0
    while True:
        r = mq.get("/queues/jobs/messages", params={"limit": 5, **({"marker": marker} if marker else {})}).json()
        seen, pages = seen + [i["body"] for i in r["items"]], pages + 1
        marker = r["next"]
        if not marker:
            break
    assert seen == list(range(12)) and pages == 3
    one = mq.get(f"/queues/jobs/messages/{r['items'][0]['id']}").json()
    assert one["body"] == 10 and one["state"] == "free" and one["claim_id"] is None
    assert mq.get("/queues/jobs/messages/999").status_code == 404


def test_several_are_acked_at_once(mq):
    mq.queue()
    ids = mq.push("a", "b", "c", "d").json()["ids"]
    mine = mq.take(limit=2)
    other = mq.take(limit=1)
    r = mq.delete("/queues/jobs/messages", params={"ids": ",".join([*ids, "999"]), "claim_id": mine["claim_id"]})
    assert r.status_code == 200 and r.json() == {"deleted": [ids[0], ids[1], ids[3]], "claimed": [ids[2]], "not_found": ["999"]}
    assert mq.bodies() == ["c"] and mq.counters()[0] == 1 and other["items"][0]["id"] == ids[2]
    assert mq.delete("/queues/jobs/messages").status_code == 422            # never all by accident
    for bad in ("", "a", ",", "1,,2", ",".join(map(str, range(21)))):
        assert mq.delete("/queues/jobs/messages", params={"ids": bad}).status_code == 422, bad


def test_pop_takes_and_deletes(mq):
    mq.queue()
    mq.push("a", "b", "c")
    mq.take(limit=1)
    assert [i["body"] for i in mq.post("/queues/jobs/pop").json()["items"]] == ["b"]
    assert [i["body"] for i in mq.post("/queues/jobs/pop?limit=9").json()["items"]] == ["c"]
    assert mq.post("/queues/jobs/pop").json() == {"items": []} and mq.counters()[0] == 1


def test_purge_empties_a_queue_and_keeps_it(mq):
    mq.queue(description="work")
    mq.push("a", "b", delay=60)
    mq.push("c")
    c = mq.take()
    assert mq.post("/queues/jobs/purge").json() == {"deleted": 3}
    assert mq.counters() == (0, 0) and mq.get("/queues/jobs").json()["description"] == "work"
    assert mq.delete(f"/queues/jobs/claims/{c['claim_id']}").status_code == 404


def test_stats(mq):
    mq.queue()
    mq.push("a", "b")
    mq.push("c", delay=60)
    mq.take(limit=1)
    mq.at(30)
    s = mq.stats()
    assert 29 <= s.pop("oldest_age") <= 31
    assert s == {"total": 3, "free": 1, "claimed": 1, "delayed": 1, "bytes": 9}
    mq.post("/queues/jobs/purge")
    assert mq.stats()["oldest_age"] is None
