"""A message for the conductor that comes while PostgreSQL changes its primary: it waits, instead of being thrown away. A lab lost the
new place of a volume that way, after the worker had deleted the old copy."""
import json

import pytest
from sqlalchemy.exc import InternalError, OperationalError, ProgrammingError

from services.conductor.app import main as conductor
from shared import rpc
from shared.db import database_away


class Orig(Exception):
    def __init__(self, sqlstate=None):
        self.sqlstate = sqlstate


AWAY = OperationalError("select 1", {}, Orig())


class Channel:
    def __init__(self):
        self.acked, self.sent, self.slept, self.connection = [], [], [], self

    def sleep(self, seconds): self.slept.append(seconds)
    def basic_ack(self, tag): self.acked.append(tag)
    def basic_publish(self, **k): self.sent.append(json.loads(k["body"]))


def deliver(handler, reply_to=None, again=database_away):
    got = {}

    class Declaring(Channel):
        def __getattr__(self, name):
            return lambda *a, **k: None

        def basic_consume(self, queue, fn): got["fn"] = fn
    ch = Declaring()
    mp = pytest.MonkeyPatch()
    mp.setattr(rpc, "_connection_params", lambda *a, **k: None)
    mp.setattr(rpc.pika, "BlockingConnection", lambda params: type("C", (), {"channel": lambda self: ch})())
    rpc.RPCConsumer("conductor", {"m": handler}, rabbitmq_url="amqp://x", again=again)._consume_loop()
    mp.undo()
    props = type("P", (), {"reply_to": reply_to, "correlation_id": "c"})
    got["fn"](ch, type("F", (), {"delivery_tag": 7}), props, json.dumps({"method": "m", "args": {"n": [1]}}).encode())
    return ch


def failing(*errors, seen=None):
    todo = list(errors)

    def handler(args):
        if seen is not None:
            seen.append(json.dumps(args))
        args["n"].append(2)
        if todo:
            raise todo.pop(0)
        return {"ok": True}
    return handler


def test_it_waits_until_the_database_is_back():
    seen = []
    ch = deliver(failing(AWAY, AWAY, seen=seen))
    assert seen == ['{"n": [1]}'] * 3 and len(ch.slept) == 2 and ch.acked == [7]


def test_one_who_waits_for_an_answer_gets_the_error_at_once():
    ch = deliver(failing(AWAY), reply_to="q")
    assert not ch.slept and "error" in ch.sent[0] and ch.acked == [7]


def test_another_error_is_not_tried_again():
    seen = []
    ch = deliver(failing(ProgrammingError("x", {}, Orig("42703")), seen=seen))
    assert len(seen) == 1 and not ch.slept and ch.acked == [7]


def test_it_does_not_wait_for_ever():
    ch = deliver(failing(*[AWAY] * 5000))
    assert 300 <= sum(ch.slept) <= 1200 and ch.acked == [7]


def test_what_counts_as_away():
    assert database_away(AWAY) and database_away(InternalError("x", {}, Orig("25006")))   # a primary that became a standby
    assert not database_away(InternalError("x", {}, Orig("25P02"))) and not database_away(ValueError())


def test_the_conductor_asks_for_it(monkeypatch):
    made = {}
    monkeypatch.setattr(conductor, "RPCConsumer", lambda **k: made.update(k) or type("C", (), {"run": lambda self: None})())
    monkeypatch.setattr(conductor.rpc_client, "_ensure_connection", lambda: None)
    conductor.main()
    assert made["again"] is database_away
