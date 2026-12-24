"""The tables name the fields that the API sends."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli"))

import pytest  # noqa: E402
from click.testing import CliRunner  # noqa: E402

from cloudx_cli.commands import stack  # noqa: E402
from cloudx_cli.main import cli  # noqa: E402


@pytest.mark.parametrize("args,answer", [
    (["list"], {"stacks": [{"id": "i1", "stack_name": "web", "stack_status": "CREATE_COMPLETE", "stack_status_reason": "why", "creation_time": "t1"}]}),
    (["resources", "web"], {"resources": [{"resource_name": "vm", "resource_type": "OS::Nova::Server", "physical_resource_id": "i1", "resource_status": "CREATE_COMPLETE"}]}),
    (["events", "web"], {"events": [{"event_time": "t1", "resource_name": "vm", "resource_status": "CREATE_FAILED", "resource_status_reason": "why"}]}),
])
def test_every_field_is_in_the_table(monkeypatch, args, answer):
    monkeypatch.setattr(stack, "_api", lambda *a, **k: answer)
    res = CliRunner().invoke(cli, ["-o", "table", "stack", *args])
    assert res.exit_code == 0, res.output
    [[row]] = answer.values()
    text = "".join(res.output.split())
    assert all(v in text for v in row.values()), res.output


def test_cancel(monkeypatch):
    sent = []
    monkeypatch.setattr(stack, "_api", lambda method, url, profile, json=None: sent.append((method, url.rsplit("/stacks", 1)[1], json)))
    assert CliRunner().invoke(cli, ["stack", "cancel", "web"]).exit_code == 0
    assert sent == [("post", "/web/actions", {"cancel": None})]
