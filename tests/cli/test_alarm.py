import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli"))

from click.testing import CliRunner  # noqa: E402

from cloudx_cli.commands import alarm as mod, orchestration as orch  # noqa: E402
from cloudx_cli.main import cli  # noqa: E402

URL = f"{mod.DEFAULT_URLS['telemetry']}/telemetry/alarms"
RULE = ["--metric", "cpu_percent", "--comparison", ">", "--threshold", "80"]


@pytest.fixture
def run(monkeypatch):
    calls = []
    answer = {"id": "a1", "name": "hot", "state": "ok", "actions": [{"id": "x", "type": "webhook", "url": "https://h/", "secret": "s3cret"}]}
    for m in (mod, orch):
        monkeypatch.setattr(m, "_api", lambda method, url, profile="default", **kw: calls.append((method, url, kw.get("json"))) or dict(answer))

    def go(*args, ok=True):
        r = CliRunner().invoke(cli, list(args))
        assert (r.exit_code == 0) == ok, r.output
        return r.output
    go.calls = calls
    return go


@pytest.mark.parametrize("args, body", [
    (RULE, {"metric_type": "cpu_percent", "comparison": ">", "threshold": 80}),
    ([*RULE, "--target", "each", "--period", "60", "--evaluation-periods", "3", "--statistic", "max"],
     {"metric_type": "cpu_percent", "comparison": ">", "threshold": 80, "target": "each", "period": 60, "evaluation_periods": 3, "statistic": "max"}),
    ([*RULE, "--instance", "s1"], {"metric_type": "cpu_percent", "comparison": ">", "threshold": 80, "resource_id": "s1"}),
    ([*RULE, "--group", "g1"], {"metric_type": "cpu_percent", "comparison": ">", "threshold": 80, "group_id": "g1"}),
    (["--combine", "and", "--alarm", "a", "--alarm", "b"], {"combine": "and", "alarms": ["a", "b"]}),
    ([*RULE, "--action", "alarm=webhook:https://h/x?a=1", "--action", "ok=topic:news", "--action", "alarm=scale-out:g1", "--action", "ok=scale-in:g1"],
     {"metric_type": "cpu_percent", "comparison": ">", "threshold": 80, "actions": [
         {"on": "alarm", "type": "webhook", "url": "https://h/x?a=1"}, {"on": "ok", "type": "topic", "topic": "news"},
         {"on": "alarm", "type": "scaling_group", "group_id": "g1", "change": "add"}, {"on": "ok", "type": "scaling_group", "group_id": "g1", "change": "remove"}]}),
])
def test_create(run, args, body):
    out = run("alarm", "create", "hot", *args)
    assert run.calls == [("post", URL, {"name": "hot", **body})] and "s3cret" in out


def test_update(run):
    run("alarm", "update", "a1", "--threshold", "90", "--name", "warm")
    run("alarm", "update", "a1", "--no-actions")
    run("alarm", "disable", "a1")
    run("alarm", "enable", "a1")
    assert run.calls == [("patch", f"{URL}/a1", b) for b in ({"threshold": 90, "name": "warm"}, {"actions": []}, {"enabled": False}, {"enabled": True})]
    run("alarm", "update", "a1", ok=False)
    run("alarm", "create", "x", *RULE, "--action", "alarm=mail:me", ok=False)
    assert len(run.calls) == 4


def test_a_group_without_a_cpu_target(run):
    run("scaling-group", "create", "g", "--image", "i", "--flavor", "f", "--network", "n", "--no-target-cpu")
    run("scaling-group", "update", "g1", "--no-target-cpu")
    run("scaling-group", "update", "g1", "--scale-in-cooldown", "60")
    assert run.calls[0][2]["target_cpu_percent"] is None and [c[2] for c in run.calls[1:]] == [{"target_cpu_percent": None}, {"scale_in_cooldown_seconds": 60}]


def test_deleting_a_group_says_how_many_servers_go(run, monkeypatch):
    sent = []

    def api(method, url, profile="default", **kw):
        sent.append((method, url.split("/scaling-groups/")[1], kw.get("params")))
        return [{"server_id": "a"}, {"server_id": "b"}] if url.endswith("/instances") else {}
    monkeypatch.setattr(orch, "_api", api)
    r = CliRunner().invoke(cli, ["scaling-group", "delete", "g1"], input="n\n")
    assert r.exit_code != 0 and "2 servers" in r.output and [s[0] for s in sent] == ["get"]
    assert CliRunner().invoke(cli, ["scaling-group", "delete", "g1"], input="y\n").exit_code == 0 and sent[-1] == ("delete", "g1", None)
    sent.clear()
    run("scaling-group", "delete", "g1", "--yes")
    run("scaling-group", "delete", "g1", "--keep-servers")
    assert sent == [("delete", "g1", None), ("delete", "g1", {"keep_servers": "true"})]
