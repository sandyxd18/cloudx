"""cloudx topic: which calls the commands make."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli"))

from click.testing import CliRunner  # noqa: E402

from cloudx_cli.commands import queue as qc  # noqa: E402
from cloudx_cli.main import cli  # noqa: E402

SUBS = "/topics/news/subscriptions"


@pytest.fixture
def run(monkeypatch):
    calls = []

    def fake(method, url, profile="default", **kw):
        calls.append((method, url.replace(qc.DEFAULT_URLS["messaging"], ""), kw.get("json")))
        return {"items": [], "next": "7", "id": "s1", "secret": "shown-once"}
    monkeypatch.setattr(qc, "_api", fake)

    def go(*args, code=0):
        calls.clear()
        res = CliRunner().invoke(cli, ["-o", "json", "topic", *args])
        assert res.exit_code == code, res.output
        go.output = res.output
        return calls[0] if calls else None
    return go


@pytest.mark.parametrize("args, call", [
    (["list"], ("get", "/topics", None)),
    (["create", "news"], ("put", "/topics/news", {})),
    (["create", "news", "--description", "d", "--metadata", "a=b=c"], ("put", "/topics/news", {"description": "d", "metadata": {"a": "b=c"}})),
    (["show", "news"], ("get", "/topics/news", None)),
    (["set", "news", "--description", ""], ("patch", "/topics/news", {"description": ""})),
    (["delete", "news"], ("delete", "/topics/news", None)),
    (["publish", "news", '{"a":1}'], ("post", "/topics/news/messages", {"messages": [{"body": {"a": 1}}]})),
    (["publish", "news", "hello"], ("post", "/topics/news/messages", {"messages": [{"body": "hello"}]})),
    (["subscribe", "news", "--queue", "jobs", "--ttl", "600"], ("post", SUBS, {"queue": "jobs", "ttl": 600})),
    (["subscribe", "news", "--url", "https://example.org/x", "--secret", "s" * 16, "--dead-letter", "dead"],
     ("post", SUBS, {"url": "https://example.org/x", "secret": "s" * 16, "dead_letter_queue": "dead"})),
    (["subscriptions", "news"], ("get", SUBS, None)),
    (["subscription", "news", "s1"], ("get", SUBS + "/s1", None)),
    (["subscription-set", "news", "s1", "--ttl", "90"], ("patch", SUBS + "/s1", {"ttl": 90})),
    (["subscription-set", "news", "s1", "--no-ttl", "--no-dead-letter"], ("patch", SUBS + "/s1", {"ttl": None, "dead_letter_queue": None})),
    (["unsubscribe", "news", "s1"], ("delete", SUBS + "/s1", None)),
    (["deliveries", "news", "s1"], ("get", SUBS + "/s1/deliveries?limit=20", None)),
    (["deliveries", "news", "s1", "--state", "failed", "--limit", "5", "--marker", "9"], ("get", SUBS + "/s1/deliveries?limit=5&state=failed&marker=9", None)),
])
def test_calls(run, args, call):
    assert run(*args) == call


def test_the_secret_is_shown_with_a_hint(run):
    run("subscribe", "news", "--url", "https://example.org/")
    assert "shown-once" in run.output and "not be shown again" in run.output


@pytest.mark.parametrize("args", [["set", "news"], ["subscribe", "news"], ["subscribe", "news", "--queue", "a", "--url", "https://example.org/"],
                                  ["subscription-set", "news", "s1"], ["subscription-set", "news", "s1", "--ttl", "90", "--no-ttl"],
                                  ["subscription-set", "news", "s1", "--dead-letter", "d", "--no-dead-letter"], ["create", "news", "--metadata", "x"]])
def test_wrong_options(run, args):
    assert run(*args, code=2) is None
