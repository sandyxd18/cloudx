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


def test_services_and_the_autoscaler(monkeypatch):
    calls = []
    web = {"namespace": "shop", "name": "web", "status": "ACTIVE", "address": "10.0.0.50", "ports": [{"protocol": "TCP", "port": 80, "node_port": 30080}, {"protocol": "UDP", "port": 53, "node_port": 30053}],
           "load_balancer_id": "lb-1", "reason": None}
    monkeypatch.setattr(kc, "_api", lambda method, url, profile="default", **kw: calls.append((method, url.replace(kc.DEFAULT_URLS["k8s-engine"], ""), kw.get("json"))) or ([web] if url.endswith("/services") else {"id": "cls-1"}))
    run = lambda *a: CliRunner().invoke(cli, ["cluster", *a])   # noqa: E731
    out = run("service", "list", "cls-1")
    assert out.exit_code == 0 and "TCP/80, UDP/53" in out.output and "10.0.0.50" in out.output
    assert run("autoscaler", "set", "cls-1", "--min", "1", "--max", "5").exit_code == 0
    assert run("autoscaler", "set", "cls-1").exit_code == 2
    assert run("autoscaler", "unset", "cls-1").exit_code == 0
    assert run("create", "c1", "--template", "t", "--network", "n", "--max-workers", "4").exit_code == 0
    assert calls == [
        ("get", "/clusters/cls-1/services", None), ("put", "/clusters/cls-1/autoscaler", {"min_workers": 1, "max_workers": 5}), ("delete", "/clusters/cls-1/autoscaler", None),
        ("post", "/clusters", {"name": "c1", "template_id": "t", "network_id": "n", "master_count": 1, "worker_count": 2, "max_workers": 4})]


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


def test_the_volumes_of_a_cluster(monkeypatch):
    calls = []
    row = {"id": "vol-1", "name": "pvc-1", "claim": "shop/data", "size_gb": 5, "created_at": None}
    monkeypatch.setattr(kc, "_api", lambda method, url, profile="default", **kw: calls.append((method, url.replace(kc.DEFAULT_URLS["k8s-engine"], ""), kw.get("params"))) or [row])

    def run(*args):
        res = CliRunner().invoke(cli, ["cluster", *args])
        assert res.exit_code == 0, res.output
        return res.output
    out = run("volume", "list", "cls-1")
    assert "shop/data" in out and "vol-1" in out
    assert "stay" in run("delete", "cls-1") and "stay" not in run("delete", "cls-1", "--volumes")
    assert calls == [("get", "/clusters/cls-1/volumes", None), ("delete", "/clusters/cls-1", None), ("delete", "/clusters/cls-1", {"volumes": True})]
