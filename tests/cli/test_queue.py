import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli"))

from click.testing import CliRunner  # noqa: E402

from cloudx_cli.commands import queue as qc  # noqa: E402
from cloudx_cli.main import cli  # noqa: E402


@pytest.fixture
def run(monkeypatch):
    calls = []

    def fake(method, url, profile="default", **kw):
        calls.append((method, url.replace(qc.DEFAULT_URLS["messaging"], ""), kw.get("json")))
        return {"items": [], "claim_id": "c1", "next": None, "ttl": 60, "deleted": ["1"], "claimed": ["2"], "not_found": []}
    monkeypatch.setattr(qc, "_api", fake)

    def go(*args, code=0):
        calls.clear()
        res = CliRunner().invoke(cli, ["-o", "json", "queue", *args])
        assert res.exit_code == code, res.output
        go.output = res.output
        return calls[0] if calls else None
    return go


@pytest.mark.parametrize("args, call", [
    (["create", "jobs"], ("put", "/queues/jobs", {})),
    (["create", "jobs", "--ttl", "120", "--delay", "5", "--max-bytes", "100", "--description", "d", "--dead-letter", "dead", "--max-claims", "3", "--metadata", "a=b=c"],
     ("put", "/queues/jobs", {"default_ttl": 120, "default_delay": 5, "max_message_bytes": 100, "description": "d", "dead_letter_queue": "dead", "max_claims": 3,
                              "metadata": {"a": "b=c"}})),
    (["show", "jobs"], ("get", "/queues/jobs", None)),
    (["set", "jobs", "--delay", "0"], ("patch", "/queues/jobs", {"default_delay": 0})),
    (["set", "jobs", "--no-dead-letter"], ("patch", "/queues/jobs", {"dead_letter_queue": None, "max_claims": None})),
    (["usage"], ("get", "/usage", None)),
    (["post", "jobs", '{"a":1}'], ("post", "/queues/jobs/messages", {"messages": [{"body": {"a": 1}}]})),
    (["post", "jobs", "hello", "--ttl", "90", "--delay", "0"], ("post", "/queues/jobs/messages", {"messages": [{"body": "hello", "ttl": 90, "delay": 0}]})),
    (["peek", "jobs"], ("get", "/queues/jobs/messages?limit=10", None)),
    (["peek", "jobs", "--limit", "5", "--marker", "7"], ("get", "/queues/jobs/messages?limit=5&marker=7", None)),
    (["message", "jobs", "7"], ("get", "/queues/jobs/messages/7", None)),
    (["claim", "jobs"], ("post", "/queues/jobs/claims?ttl=300&limit=10", None)),
    (["claim-show", "jobs", "c1"], ("get", "/queues/jobs/claims/c1", None)),
    (["claim-renew", "jobs", "c1", "--ttl", "90"], ("patch", "/queues/jobs/claims/c1?ttl=90", None)),
    (["claim-release", "jobs", "c1"], ("delete", "/queues/jobs/claims/c1", None)),
    (["ack", "jobs", "7", "--claim", "c1"], ("delete", "/queues/jobs/messages/7?claim_id=c1", None)),
    (["pop", "jobs"], ("post", "/queues/jobs/pop?limit=1", None)),
    (["purge", "jobs", "--yes"], ("post", "/queues/jobs/purge", None)),
])
def test_calls(run, args, call):
    assert run(*args) == call


def test_ack_of_several_says_which_are_left(run):
    assert run("ack", "jobs", "1", "2", "--claim", "c1", code=1) == ("delete", "/queues/jobs/messages?ids=1,2&claim_id=c1", None)
    assert "2" in run.output


def test_set_needs_something_and_purge_asks(run):
    assert run("set", "jobs", code=2) is None
    assert run("set", "jobs", "--dead-letter", "x", "--no-dead-letter", code=2) is None
    assert run("create", "jobs", "--metadata", "nothing", code=2) is None
    assert run("purge", "jobs", code=1) is None
