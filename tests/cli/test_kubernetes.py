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


def test_three_masters_an_upgrade_and_a_new_node(monkeypatch):
    calls = []
    monkeypatch.setattr(kc, "_api", lambda method, url, profile="default", **kw: calls.append((method, url.replace(kc.DEFAULT_URLS["k8s-engine"], ""), kw.get("json"))) or {"id": "cls-1"})
    run = lambda *a: CliRunner().invoke(cli, ["cluster", *a])   # noqa: E731
    assert run("create", "c1", "--template", "t", "--network", "n", "--masters", "3", "--floating-network", "ext").exit_code == 0
    assert run("create", "c1", "--template", "t", "--network", "n", "--masters", "2").exit_code == 2
    assert run("upgrade", "cls-1", "--template", "t2").exit_code == 0
    assert run("node", "replace", "cls-1", "c1-ab-master-2", "--delete-local-volumes").exit_code == 0
    assert calls == [
        ("post", "/clusters", {"name": "c1", "template_id": "t", "network_id": "n", "master_count": 3, "worker_count": 2, "floating_network": "ext"}),
        ("post", "/clusters/cls-1/upgrade", {"template_id": "t2", "delete_local_volumes": False}),
        ("post", "/clusters/cls-1/nodes/c1-ab-master-2/replace", {"delete_local_volumes": True})]
