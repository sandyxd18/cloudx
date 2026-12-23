"""Messages that were claimed too often without an ack go to another queue."""
import pytest


@pytest.fixture
def dl(mq):
    mq.queue("dead", default_ttl=86400)
    mq.queue("jobs", dead_letter_queue="dead", max_claims=2)
    return mq


def use_up(mq, at=0, times=2):
    """Claim without an ack, `times` times; the time after the last claim is over."""
    for i in range(times):
        mq.at(at + i * 31)
        mq.take(ttl=30, limit=20)
    mq.at(at + times * 31)
    return at + times * 31


def test_it_moves_at_the_next_claim_and_says_where_it_came_from(dl):
    old = dl.push({"n": 1}).json()["ids"][0]
    use_up(dl)
    assert dl.bodies("dead") == []
    dl.push("new")
    assert [i["body"] for i in dl.take()["items"]] == ["new"]
    m = dl.get("/queues/dead/messages").json()["items"][0]
    assert m["body"] == {"n": 1} and m["deliveries"] == 0 and m["ttl"] > 86000 and m["state"] == "free"
    assert (m["origin"]["queue"], m["origin"]["message_id"], m["origin"]["deliveries"]) == ("jobs", old, 2) and m["origin"]["posted_at"]
    assert dl.counters("dead")[0] == 1 and dl.counters("jobs")[0] == 1
    assert dl.take("dead")["items"][0]["origin"]["queue"] == "jobs"


def test_the_sweeper_moves_it_too_even_when_its_time_is_over(dl):
    dl.push("a", ttl=60)
    use_up(dl)
    dl.m.sweeper.sweep_once()
    assert dl.bodies("dead") == ["a"] and dl.counters("jobs") == (0, 0) and dl.counters("dead") == (1, 3)


def test_the_last_claim_can_still_ack(dl):
    dl.push("a")
    dl.take(ttl=30)
    dl.at(31)
    c = dl.take(ttl=30)
    dl.m.sweeper.sweep_once()
    assert dl.bodies("dead") == []
    assert dl.delete(f"/queues/jobs/messages/{c['items'][0]['id']}?claim_id={c['claim_id']}").status_code == 204


def test_pop_does_not_hand_out_a_used_up_message(dl):
    dl.push("a")
    use_up(dl)
    assert dl.post("/queues/jobs/pop").json()["items"] == [] and dl.bodies("dead") == ["a"]


def test_a_full_dead_letter_queue_keeps_it_in_its_queue(dl, monkeypatch):
    monkeypatch.setattr(dl.m.store, "MAX_MESSAGES", 3)
    dl.push(1, 2, q="dead", ttl=600)
    dl.push("a", "b")
    use_up(dl)
    assert dl.take()["items"] == []                               # neither is handed out again
    assert dl.bodies("dead") == [1, 2, "a"] and dl.bodies("jobs") == ["b"]
    dl.at(601)
    dl.m.sweeper.sweep_once()
    assert dl.bodies("dead") == ["a", "b"]


def test_without_a_dead_letter_queue_it_comes_back_for_ever(mq):
    mq.queue()
    mq.push("a")
    mq.at(use_up(mq, times=5))
    assert mq.take()["items"][0]["deliveries"] == 6


def test_a_dead_letter_queue_is_not_deleted_while_it_is_used(dl):
    r = dl.delete("/queues/dead")
    assert r.status_code == 409 and "jobs" in r.json()["detail"]
    assert dl.patch("/queues/jobs", json={"dead_letter_queue": None}).json()["max_claims"] is None
    assert dl.delete("/queues/dead").status_code == 204


def test_no_chains_no_loops_and_only_the_own_project(dl):
    assert dl.get("/queues/jobs").json()["dead_letter_queue"] == "dead"
    dl.queue("third")
    assert dl.patch("/queues/dead", json={"dead_letter_queue": "third", "max_claims": 1}).status_code == 409    # it is one itself
    assert dl.patch("/queues/third", json={"dead_letter_queue": "jobs", "max_claims": 1}).status_code == 409    # that one has one
    assert dl.patch("/queues/third", json={"dead_letter_queue": "nope", "max_claims": 1}).status_code == 404
    theirs = dl.get("/queues/third").json()["id"]
    dl.who["project_id"] = "p2"
    assert dl.put("/queues/x", json={"dead_letter_queue": theirs, "max_claims": 1}).status_code == 404
    assert dl.get("/queues").json()["items"] == []
    dl.who.update(project_id="p1", role="admin")
    dl.who["project_id"] = "p2"
    dl.queue("mine")
    assert dl.patch("/queues/mine", json={"dead_letter_queue": theirs, "max_claims": 1}).status_code == 404      # also not for an admin


def test_max_claims_can_be_changed_alone(dl):
    assert dl.patch("/queues/jobs", json={"max_claims": 5}).json()["dead_letter_queue"] == "dead"
    assert dl.patch("/queues/jobs", json={"max_claims": None}).status_code == 422
