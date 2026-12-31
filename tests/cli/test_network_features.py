"""CLI for the Networking features that were API-only: QoS policies and rules, a policy on a port, subnet pools, address
scopes, segments and RBAC policies. Each command maps to one request."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli"))

from click.testing import CliRunner  # noqa: E402

from cloudx_cli.commands import network  # noqa: E402
from cloudx_cli.main import cli  # noqa: E402

NET = "http://net.test:8001"


@pytest.fixture
def calls(monkeypatch):
    seen = []
    monkeypatch.setattr(network, "_api", lambda method, url, profile="default", **kw: seen.append((method, url, kw.get("json"))) or {})
    monkeypatch.setattr(network, "DEFAULT_URLS", {"network": NET, "compute": "http://compute.test"})
    return seen


def _run(*args):
    res = CliRunner().invoke(cli, list(args))
    assert res.exit_code == 0, res.output
    return res


@pytest.mark.parametrize("args, expected", [
    (["network", "create", "n1", "--dns-domain", "example.com"],
     ("post", f"{NET}/networks", {"name": "n1", "external": False, "shared": False, "dns_domain": "example.com"})),
    (["network", "create", "n1"], ("post", f"{NET}/networks", {"name": "n1", "external": False, "shared": False})),
    (["network", "set-dns-domain", "n1", "example.com"], ("patch", f"{NET}/networks/n1", {"dns_domain": "example.com"})),
    (["network", "clear-dns-domain", "n1"], ("patch", f"{NET}/networks/n1", {"dns_domain": None})),
    (["port", "set-dns-name", "p1", "web"], ("patch", f"{NET}/ports/p1", {"dns_name": "web"})),
    (["port", "clear-dns-name", "p1"], ("patch", f"{NET}/ports/p1", {"dns_name": None})),
    (["qos-policy", "create", "gold", "--shared", "--description", "fast"],
     ("post", f"{NET}/qos/policies", {"name": "gold", "shared": True, "description": "fast"})),
    (["qos-policy", "create", "plain"], ("post", f"{NET}/qos/policies", {"name": "plain", "shared": False})),
    (["qos-policy", "list"], ("get", f"{NET}/qos/policies", None)),
    (["qos-policy", "show", "gold"], ("get", f"{NET}/qos/policies/gold", None)),
    (["qos-policy", "delete", "p1"], ("delete", f"{NET}/qos/policies/p1", None)),
    (["qos-policy", "bandwidth-rule-add", "p1", "--max-kbps", "1000", "--burst-kbps", "100", "--direction", "ingress"],
     ("post", f"{NET}/qos/policies/p1/bandwidth_limit_rules", {"max_kbps": 1000, "max_burst_kbps": 100, "direction": "ingress"})),
    (["qos-policy", "bandwidth-rule-add", "p1", "--max-kbps", "500"],
     ("post", f"{NET}/qos/policies/p1/bandwidth_limit_rules", {"max_kbps": 500, "max_burst_kbps": 0, "direction": "egress"})),
    (["qos-policy", "bandwidth-rule-delete", "p1", "r1"], ("delete", f"{NET}/qos/policies/p1/bandwidth_limit_rules/r1", None)),
    (["qos-policy", "dscp-rule-add", "p1", "--dscp-mark", "46"], ("post", f"{NET}/qos/policies/p1/dscp_marking_rules", {"dscp_mark": 46})),
    (["qos-policy", "dscp-rule-delete", "p1", "r2"], ("delete", f"{NET}/qos/policies/p1/dscp_marking_rules/r2", None)),
    (["port", "set-qos-policy", "port1", "gold"], ("patch", f"{NET}/ports/port1", {"qos_policy_id": "gold"})),
    (["port", "clear-qos-policy", "port1"], ("patch", f"{NET}/ports/port1", {"qos_policy_id": None})),
    (["network", "set-qos-policy", "net1", "gold"], ("patch", f"{NET}/networks/net1", {"qos_policy_id": "gold"})),
    (["network", "clear-qos-policy", "net1"], ("patch", f"{NET}/networks/net1", {"qos_policy_id": None})),
    (["router", "clear-gateway", "r1"], ("delete", f"{NET}/routers/r1/gateway", None)),
    (["router", "set-qos-policy", "r1", "gold"], ("patch", f"{NET}/routers/r1", {"qos_policy_id": "gold"})),
    (["router", "clear-qos-policy", "r1"], ("patch", f"{NET}/routers/r1", {"qos_policy_id": None})),
    (["floating-ip", "set-qos-policy", "203.0.113.10", "gold"],
     ("patch", f"{NET}/floating-ips/203.0.113.10", {"qos_policy_id": "gold"})),
    (["floating-ip", "clear-qos-policy", "203.0.113.10"], ("patch", f"{NET}/floating-ips/203.0.113.10", {"qos_policy_id": None})),
])
def test_qos_commands(calls, args, expected):
    _run(*args)
    assert calls == [expected]


@pytest.mark.parametrize("args, expected", [
    (["address-scope", "create", "scope-a", "--ip-version", "6", "--shared"],
     ("post", f"{NET}/address-scopes", {"name": "scope-a", "ip_version": 6, "shared": True})),
    (["address-scope", "list"], ("get", f"{NET}/address-scopes", None)),
    (["address-scope", "show", "scope-a"], ("get", f"{NET}/address-scopes/scope-a", None)),
    (["address-scope", "delete", "scope-a"], ("delete", f"{NET}/address-scopes/scope-a", None)),
    (["subnet-pool", "create", "pool", "--prefix", "10.0.0.0/8", "--prefix", "172.16.0.0/12", "--default-prefixlen", "24", "--address-scope", "scope-a"],
     ("post", f"{NET}/subnetpools", {"name": "pool", "prefixes": ["10.0.0.0/8", "172.16.0.0/12"], "default_prefixlen": 24,
                                      "shared": False, "address_scope_id": "scope-a"})),
    (["subnet-pool", "list"], ("get", f"{NET}/subnetpools", None)),
    (["subnet-pool", "delete", "pool-id"], ("delete", f"{NET}/subnetpools/pool-id", None)),
    (["subnet-pool", "set-address-scope", "pool-id", "scope-a"], ("patch", f"{NET}/subnetpools/pool-id", {"address_scope_id": "scope-a"})),
    (["subnet-pool", "unset-address-scope", "pool-id"], ("patch", f"{NET}/subnetpools/pool-id", {"address_scope_id": None})),
])
def test_scope_and_pool_commands(calls, args, expected):
    _run(*args)
    assert calls == [expected]


@pytest.mark.parametrize("args, expected", [
    (["network-segment", "create", "--network", "net1", "--type", "vlan", "--physical-network", "physnet1", "--segmentation-id", "100", "--name", "s1"],
     ("post", f"{NET}/segments", {"network": "net1", "network_type": "vlan", "physical_network": "physnet1", "segmentation_id": 100, "name": "s1"})),
    (["network-segment", "create", "--network", "net1", "--type", "flat", "--physical-network", "physnet1"],
     ("post", f"{NET}/segments", {"network": "net1", "network_type": "flat", "physical_network": "physnet1"})),
    (["network-segment", "list"], ("get", f"{NET}/segments", None)),
    (["network-segment", "list", "--network", "net1"], ("get", f"{NET}/segments?network=net1", None)),
    (["network-segment", "delete", "seg1"], ("delete", f"{NET}/segments/seg1", None)),
    (["rbac", "create", "--network", "net1", "--action", "access_as_shared", "--target-project", "*"],
     ("post", f"{NET}/rbac-policies", {"object_type": "network", "object_id": "net1", "action": "access_as_shared", "target_project": "*"})),
    (["rbac", "create", "--qos-policy", "gold", "--target-project", "p1"],
     ("post", f"{NET}/rbac-policies", {"object_type": "qos_policy", "object_id": "gold", "action": "access_as_shared", "target_project": "p1"})),
    (["rbac", "create", "--subnet-pool", "pool1", "--target-project", "*"],
     ("post", f"{NET}/rbac-policies", {"object_type": "subnetpool", "object_id": "pool1", "action": "access_as_shared", "target_project": "*"})),
    (["rbac", "create", "--address-scope", "scope1", "--target-project", "p1"],
     ("post", f"{NET}/rbac-policies", {"object_type": "address_scope", "object_id": "scope1", "action": "access_as_shared", "target_project": "p1"})),
    (["rbac", "create", "--security-group", "web", "--target-project", "p1"],
     ("post", f"{NET}/rbac-policies", {"object_type": "security_group", "object_id": "web", "action": "access_as_shared", "target_project": "p1"})),
    (["rbac", "list"], ("get", f"{NET}/rbac-policies", None)),
    (["rbac", "delete", "rb1"], ("delete", f"{NET}/rbac-policies/rb1", None)),
])
def test_segment_and_rbac_commands(calls, args, expected):
    _run(*args)
    assert calls == [expected]


def test_bad_choices_are_rejected_before_any_request(calls):
    for args in (["network-segment", "create", "--network", "n", "--type", "gre"],
                 ["rbac", "create", "--network", "n", "--action", "access_as_owner", "--target-project", "p"],
                 ["address-scope", "create", "x", "--ip-version", "5"],
                 ["rbac", "create", "--target-project", "p"],                                              # no object
                 ["rbac", "create", "--network", "n", "--qos-policy", "q", "--target-project", "p"],        # two objects
                 ["rbac", "create", "--qos-policy", "q", "--action", "access_as_external", "--target-project", "p"]):
        assert CliRunner().invoke(cli, args).exit_code != 0
    assert calls == []


@pytest.mark.parametrize("args, body", [
    (["--address", "10.0.0.5"], {"internal_ip_address": "10.0.0.5"}),
    (["--port", "p1"], {"internal_port_id": "p1"}),
    (["--server", "web"], {"internal_port_id": "port-of-web"}),
])
def test_port_forwarding(monkeypatch, args, body):
    seen = []

    def api(method, url, profile="default", **kw):
        if url == "http://compute.test/servers/web":
            return {"port_id": "port-of-web"}
        seen.append((method, url, kw.get("json")))
        return {"port_forwardings": []}
    monkeypatch.setattr(network, "_api", api)
    monkeypatch.setattr(network, "DEFAULT_URLS", {"network": NET, "compute": "http://compute.test"})
    at = f"{NET}/floatingips/203.0.113.10/port_forwardings"
    _run("floating-ip", "port-forwarding", "create", "203.0.113.10", "--external-port", "8022", "--internal-port", "22", *args)
    _run("floating-ip", "port-forwarding", "list", "203.0.113.10")
    _run("floating-ip", "port-forwarding", "delete", "203.0.113.10", "pf1")
    assert seen == [("post", at, {"protocol": "tcp", "external_port": 8022, "internal_port": 22, **body}), ("get", at, None), ("delete", f"{at}/pf1", None)]


def test_port_forwarding_leads_to_one_place(calls):
    res = CliRunner().invoke(cli, ["floating-ip", "port-forwarding", "create", "203.0.113.10", "--external-port", "1", "--internal-port", "1"])
    assert res.exit_code == 2 and "one of" in res.output and calls == []
