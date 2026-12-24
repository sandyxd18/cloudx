"""cloudx load-balancer: what every command sends, names, `none`, and waiting."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli"))

from click.testing import CliRunner  # noqa: E402

from cloudx_cli.commands import load_balancer as lb  # noqa: E402
from cloudx_cli.main import cli  # noqa: E402

LS, PO = ("11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222")
MEMBERS = [{"id": "m1", "name": "a", "address": "10.0.0.7", "protocol_port": 80, "instance_id": "i1"},
           {"id": "m2", "name": None, "address": "10.0.0.7", "protocol_port": 81, "instance_id": None}]


@pytest.fixture
def run(monkeypatch):
    calls = []
    state = {"lbs": [], "listeners": [{"id": LS}], "pools": [{"id": PO}]}

    def fake(method, url, profile="default", **kw):
        path = url.replace(lb.DEFAULT_URLS["load-balancer"], "")
        if method == "get" and path == "/load-balancers":
            return {"load_balancers": state["lbs"].pop(0) if len(state["lbs"]) > 1 else state["lbs"][0] if state["lbs"] else []}
        if method == "get" and path in ("/listeners", "/pools") and "name" in kw.get("params", {}):
            state["asked"] = kw["params"]
            return {path[1:]: state[path[1:]]}
        if method == "get" and path.endswith("/members"):
            return {"members": MEMBERS}
        calls.append((method, path, kw.get("json")))
        return {"id": "x", "status": "deleting", **{k: [] for k in ("listeners", "pools", "members", "certificates", "l7policies", "rules")}}
    monkeypatch.setattr(lb, "_api", fake)
    monkeypatch.setattr(lb.time, "sleep", lambda s: None)

    def go(*args, code=0):
        calls.clear()
        res = CliRunner().invoke(cli, ["-o", "json", "load-balancer", *args])
        assert res.exit_code == code, res.output
        go.output = res.output
        return calls[0] if calls else None
    go.state = state
    return go


@pytest.mark.parametrize("args, call", [
    (["create", "web", "--network", "n"], ("post", "/load-balancers", {"name": "web", "vip_network_id": "n", "lb_type": "NLB"})),
    (["create", "web", "--network", "n", "--subnet", "s", "--type", "alb", "--floating-network", "ext"],
     ("post", "/load-balancers", {"name": "web", "vip_network_id": "n", "lb_type": "ALB", "vip_subnet_id": "s", "floating_network": "ext"})),
    (["update", "web", "--managed-security-group"], ("put", "/load-balancers/web", {"managed_security_group": True})),
    (["listener", "list"], ("get", "/listeners", None)),
    (["listener", "list", "web"], ("get", "/load-balancers/web/listeners", None)),
    (["listener", "create", "web", "--name", "l", "--port", "80", "--connection-limit", "9", "--insert-header", "X-Forwarded-Proto", "--allow", "10.0.0.0/8", "--allow", "1.1.1.1"],
     ("post", "/load-balancers/web/listeners", {"name": "l", "protocol": "HTTP", "protocol_port": 80, "connection_limit": 9, "insert_headers": ["X-Forwarded-Proto"],
                                                "allowed_cidrs": ["10.0.0.0/8", "1.1.1.1"]})),
    (["listener", "update", "l", "--allow", "none", "--timeout-client", "none", "--timeout-server", "60", "--default-pool", "p"],
     ("put", f"/listeners/{LS}", {"allowed_cidrs": None, "timeout_client": None, "timeout_server": 60, "default_pool_id": PO})),
    (["listener", "update", LS, "--client-authentication", "OPTIONAL", "--clear-crl"], ("put", f"/listeners/{LS}", {"client_authentication": "OPTIONAL", "client_crl_pem": None})),
    (["listener", "delete", "l"], ("delete", f"/listeners/{LS}", None)),
    (["pool", "create", "l", "--name", "p", "--port", "80", "--member", "10.0.0.7", "--member", "10.0.0.8:81", "--member", "fd00::1", "--member", "[fd00::2]:82"],
     ("post", f"/listeners/{LS}/pools", {"name": "p", "protocol_port": 80, "lb_algorithm": "ROUND_ROBIN", "members": [
         {"address": "10.0.0.7"}, {"address": "10.0.0.8", "protocol_port": 81}, {"address": "fd00::1"}, {"address": "fd00::2", "protocol_port": 82}]})),
    (["pool", "update", "p", "--persistence", "cookie", "--cookie-name", "sid", "--proxy-protocol", "v2"],
     ("put", f"/pools/{PO}", {"session_persistence": {"type": "COOKIE", "cookie_name": "sid"}, "proxy_protocol": "V2"})),
    (["pool", "update", "p", "--persistence", "none", "--proxy-protocol", "none"], ("put", f"/pools/{PO}", {"session_persistence": None, "proxy_protocol": None})),
    (["pool", "list", "web"], ("get", "/pools", None)),
    (["pool", "sync", "p"], ("post", f"/pools/{PO}/sync", None)),
    (["member", "add", "p", "10.0.0.9", "--weight", "0", "--backup"], ("post", f"/pools/{PO}/members", {"address": "10.0.0.9", "weight": 0, "backup": True})),
    (["member", "update", "p", "a", "--no-backup", "--monitor-port", "none"], ("put", f"/pools/{PO}/members/m1", {"backup": False, "monitor_port": None})),
    (["member", "remove", "p", "10.0.0.7:81"], ("delete", f"/pools/{PO}/members/m2", None)),
    (["monitor", "create", "p"], ("post", f"/pools/{PO}/health-monitors", {"type": "TCP"})),
    (["monitor", "update", "p", "--expected-codes", "none"], ("put", f"/pools/{PO}/health-monitors", {"expected_codes": None})),
    (["l7policy", "create", "l", "--name", "x", "--redirect-pool", "p"],
     ("post", f"/listeners/{LS}/l7policies", {"name": "x", "action": "REDIRECT_TO_POOL", "position": 1, "admin_state_up": True, "redirect_pool_id": PO})),
    (["l7rule", "list", "x"], ("get", "/l7policies/x/rules", None)),
])
def test_what_is_sent(run, args, call):
    assert run(*args) == call


@pytest.mark.parametrize("args", [["listener", "update", "l"], ["pool", "update", "p"], ["pool", "update", "p", "--cookie-name", "x"], ["member", "update", "p", "a"],
                                  ["monitor", "update", "p"], ["update", "web"], ["monitor", "create", "p", "--type", "PING"], ["pool", "create", "l", "--name", "p"]])
def test_usage(run, args):
    assert run(*args, code=2) is None


def test_names_that_are_not_clear(run):
    run("--lb", "web", "pool", "show", "p")
    assert run.state["asked"] == {"name": "p", "load_balancer": "web"}
    run.state["pools"] = [{"id": "a"}, {"id": "b"}]
    assert run("pool", "show", "p", code=1) is None and "2 pools are named p" in run.output
    run.state["pools"] = []
    assert run("pool", "delete", "p", code=1) is None and "no pool is named p" in run.output
    run.state["pools"] = [{"id": PO}]
    assert run("member", "remove", "p", "10.0.0.7", code=1) is None and "2 members are 10.0.0.7" in run.output


def test_waiting(run):
    row = lambda s, **kw: [{"id": "x", "name": "web", "provisioning_status": s, **kw}]   # noqa: E731
    run.state["lbs"] = [row("PENDING_CREATE"), row("ACTIVE")]
    run("create", "web", "--network", "n", "--wait")
    assert '"ACTIVE"' in run.output
    run.state["lbs"] = [row("PENDING_UPDATE"), row("ERROR", status_reason="node1: line 9")]
    run("wait", "web", code=1)
    assert "node1: line 9" in run.output
    run.state["lbs"] = [row("PENDING_UPDATE")]
    run("wait", "web", "--timeout", "0", code=1)
    assert "still PENDING_UPDATE" in run.output
    run.state["lbs"] = [row("PENDING_DELETE"), row("ERROR"), []]
    run("delete", "web", "--wait")
    assert "✓ Load balancer web deleted" in run.output
    run("delete", "web")
    assert "is being deleted" in run.output
