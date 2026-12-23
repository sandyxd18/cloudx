"""Expired messages go without anybody posting, and wrong counters get right."""


def test_expired_messages_go(mq):
    mq.queue("a"), mq.queue("b")
    mq.push(*range(8), q="a", ttl=60)
    mq.push("kept", q="a", ttl=600)
    mq.push("gone", q="b", ttl=60)
    mq.at(61)
    mq.m.sweeper.sweep_once()
    assert mq.counters("a") == (1, 6) and mq.counters("b") == (0, 0)


def test_counters_that_an_older_version_left_wrong_are_put_right(mq):
    mq.queue("a"), mq.queue("empty")
    mq.push("abc", q="a")
    m = mq.m
    with m.SessionLocal() as db:
        db.execute(m.update(m.Queue).values(message_count=7, bytes=999))
        db.commit()
    m.sweeper.sweep_once()
    assert mq.counters("a") == (1, 5) and mq.counters("empty") == (0, 0)


def test_one_bad_queue_does_not_stop_the_others(mq, monkeypatch):
    mq.queue("a"), mq.queue("b")
    mq.push(1, q="a", ttl=60), mq.push(1, q="b", ttl=60)
    mq.at(61)
    real, seen = mq.m.store.drop_expired, []

    def once(db, q, *a):
        seen.append(q.name)
        if len(seen) == 1:
            raise RuntimeError("boom")
        return real(db, q, *a)
    monkeypatch.setattr(mq.m.store, "drop_expired", once)
    mq.m.sweeper.sweep_once()
    assert sorted(set(seen)) == ["a", "b"]
    assert sorted(mq.counters(n)[0] for n in "ab") == [0, 1]
