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
    ([*RULE, "--action", "alarm=scale-out:g1:50%", "--action", "ok=scale-in:g1:2"], {"metric_type": "cpu_percent", "comparison": ">", "threshold": 80, "actions": [
        {"on": "alarm", "type": "scaling_group", "group_id": "g1", "change": "add", "amount": 50, "unit": "percent"},
        {"on": "ok", "type": "scaling_group", "group_id": "g1", "change": "remove", "amount": 2, "unit": "servers"}]}),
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
    for wrong in ("scale-out:g1:", "scale-out:g1:two", "scale-in:g1:0", "scale-out::2"):
        run("alarm", "create", "x", *RULE, "--action", f"alarm={wrong}", ok=False)
    assert len(run.calls) == 4
