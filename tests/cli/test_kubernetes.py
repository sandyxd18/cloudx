import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli"))

from click.testing import CliRunner  # noqa: E402

from cloudx_cli.commands import kubernetes as kc  # noqa: E402
from cloudx_cli.main import cli  # noqa: E402


def test_the_nodes_of_a_cluster(monkeypatch):
    calls = []
    node = {"id": "node-1", "name": "c1-ab-worker-1", "role": "worker", "status": "READY", "ip": "10.0.0.6", "version": "v1.30.2+k3s1", "server_id": "srv-1"}
    monkeypatch.setattr(kc, "_api", lambda method, url, profile="default", **kw: calls.append((method, url.replace(kc.DEFAULT_URLS["k8s-engine"], ""))) or [node])
    res = CliRunner().invoke(cli, ["cluster", "node", "list", "cls-1"])
    assert res.exit_code == 0, res.output
    assert calls == [("get", "/clusters/cls-1/nodes")] and "READY" in res.output and "c1-ab-worker-1" in res.output
