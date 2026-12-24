"""The list of events, the bus, and who an event says it belongs to."""
import ast
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from shared import events, rpc

SERVICES = Path(__file__).resolve().parents[2] / "services"
SENDERS = {"publish_event", "_publish_net_event", "_publish_server_event", "_publish_volume_event"}


def test_every_event_that_the_code_sends_is_in_the_list():
    sent = set()
    for f in SERVICES.rglob("*.py"):
        if "node_modules" in f.parts:
            continue
        tree = ast.parse(f.read_text())
        for n in ast.walk(tree):
            if isinstance(n, ast.Call) and getattr(n.func, "attr", getattr(n.func, "id", "")) in SENDERS and n.args:
                if isinstance(n.args[0], ast.Constant):
                    sent.add(n.args[0].value)
            if isinstance(n, ast.Call) and getattr(n.func, "attr", "") == "add_task" and getattr(n.args[0], "attr", "") in SENDERS:
                sent.add(n.args[1].value)
            if f.parent.parent.name == "conductor" and isinstance(n, ast.Assign) and getattr(n.targets[0], "id", "") == "ev" and isinstance(n.value, ast.Constant):
                sent.add(n.value.value)   # _lifecycle_server
    assert sent - {None} == set(events.TYPES)


def test_the_owner_is_not_the_one_who_acts():
    assert events.about("p1", {"sub": "root", "project_id": "adm"}) == {"project_id": "p1", "user_id": "root", "actor_project_id": "adm"}
    assert events.about("p1", {"sub": "internal", "project_id": "admin"}) == {"project_id": "p1"}
    assert events.about(None, None) == {}


class Channel:
    def __init__(self, messages=()):
        self.messages, self.calls = list(messages), []

    def __getattr__(self, name):
        return lambda *a, **kw: self.calls.append((name, a, kw)) or SimpleNamespace(method=SimpleNamespace(queue="own"))


def listen(monkeypatch, messages, on_event, **kw):
    """Give a consumer these messages, once each; returns what it did with the channel."""
    channel = Channel()
    consumer = rpc.EventConsumer(on_event, "amqp://x", **kw)
    consumer.RETRY = 0

    def deliver(time_limit):
        handler = next(c[1][1] for c in channel.calls if c[0] == "basic_consume")
        for i, body in enumerate(messages):
            handler(channel, SimpleNamespace(delivery_tag=i), None, body)
        consumer._stop.set()
    connection = SimpleNamespace(channel=lambda: channel, process_data_events=deliver, close=lambda: None)
    monkeypatch.setattr(rpc.pika, "BlockingConnection", lambda params: connection)
    consumer._consume()
    return channel.calls


def test_the_shared_queue_keeps_an_event_until_it_is_handled(monkeypatch):
    seen = []

    def on_event(msg, body):
        seen.append((msg, body))
        if msg == 2:
            raise OSError("database is away")
    calls = listen(monkeypatch, [b"1", b"2", b"not json"], on_event, queue=rpc.EVENT_STORE_QUEUE)
    assert ("queue_declare", ("cloudx.event-store",), {"durable": True, "arguments": {"x-max-length": 100000}}) in calls
    assert ("queue_bind", ("cloudx.event-store", "cloudx.events", ""), {}) in calls
    assert seen == [(1, b"1"), (2, b"2")]
    assert [c for c in calls if c[0] in ("basic_ack", "basic_nack")] == [
        ("basic_ack", (0,), {}), ("basic_nack", (1,), {"requeue": True}), ("basic_ack", (2,), {})]


def test_a_dashboard_has_a_queue_of_its_own(monkeypatch):
    seen = []
    calls = listen(monkeypatch, [b"1"], seen.append)
    assert ("queue_declare", ("",), {"exclusive": True, "auto_delete": True}) in calls
    assert seen == [1]


def test_every_message_has_an_id_and_outlives_the_broker(monkeypatch):
    client = rpc.RPCClient("amqp://x")
    client._connection, client._channel = SimpleNamespace(is_open=True), Channel()
    client.publish_event("volume.update", {"volume_id": "v1"})
    client.publish_event("volume.update", {"volume_id": "v1"})
    sent = [kw for _, _, kw in client._channel.calls]
    assert len({json.loads(kw["body"])["id"] for kw in sent}) == 2
    assert all(kw["properties"].delivery_mode == 2 for kw in sent)


@pytest.mark.parametrize("payload,rid", [({"thing_id": 5}, "5"), ({"id": "x" * 80}, "x" * 64), ({}, None)])
def test_the_resource_of_an_event_that_is_not_in_the_list(payload, rid):
    assert events.resource("thing.done", payload) == ("thing", rid)


def test_the_documentation_lists_every_event():
    text = (SERVICES.parent / "docs" / "telemetry-billing-events.md").read_text()
    assert [n for n in events.TYPES if f"| `{n}` |" not in text] == []
