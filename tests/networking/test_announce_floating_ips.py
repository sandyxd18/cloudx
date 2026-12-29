"""A router tells its external network which floating IPs it has, so nobody there keeps sending to the router that had one before."""
import pytest

from tests.networking.test_ovn_object_names import ONE, as_, network, ok, ovn_api, port, router
from tests.networking.test_router_gateway_address import external, gateway

MAC = "02:aa:bb:cc:dd:ee"


@pytest.fixture
def api(networking, monkeypatch):
    api, api.said = ovn_api(networking, monkeypatch), {}

    def ovn(*args, **kwargs):
        words = [a for a in args if not a.startswith("--")]
        if words[:2] == ["get", "logical_router_port"] and words[3] == "mac":
            return f'"{MAC}"'
        if words[:2] == ["set", "logical_switch_port"] and words[3].startswith("options:nat-addresses="):
            api.said[words[2]] = words[3].split("=", 1)[1].strip('"')
        if words[:2] == ["remove", "logical_switch_port"] and words[3:] == ["options", "nat-addresses"] or words[0] == "lsp-set-options":
            api.said.pop(words[2] if words[0] == "remove" else words[1], None)
        return api.ovn(*args, **kwargs)
    monkeypatch.setattr(networking.ovn_cli, "ovn", ovn)
    return api


@pytest.fixture
def routed(api):
    """(a router with a gateway, two ports behind it, the external network, the name of its switch port there)"""
    ext, net, rtr = external(api), network(api, ONE), router(api, ONE)
    ok(api.client.post(f"/routers/{rtr['id']}/interfaces", json={"subnet": net["subnets"][0]}))
    gateway(api, ONE, rtr, ext)
    return rtr, [port(api, ONE, net, n) for n in ("a", "b")], ext, f"lsp-{rtr['ovn_name']}-external"


def fip(api, ext, to=None):
    f = ok(api.client.post("/floating-ips", json={"external_network": ext["id"]}))
    if to:
        ok(api.client.post(f"/floating-ips/{f['id']}/associate", json={"port": to["id"]}))
    return f["id"], f["floating_ip_address"]


def test_it_says_what_it_has(api, routed):
    rtr, (a, b), ext, lsp = routed
    assert api.said == {}
    one, two = fip(api, ext, a), fip(api, ext, b)
    assert api.said == {lsp: f"{MAC} {one[1]} {two[1]}"}
    ok(api.client.post(f"/floating-ips/{one[0]}/disassociate"))
    assert api.said == {lsp: f"{MAC} {two[1]}"}
    gateway(api, ONE, rtr, ext)   # writes the options of the port again
    assert api.said == {lsp: f"{MAC} {two[1]}"}
    ok(api.client.delete(f"/floating-ips/{two[0]}"))
    assert api.said == {}


def test_a_port_that_goes_takes_its_address_away(api, routed):
    _, (a, _), ext, _ = routed
    fip(api, ext, a)
    ok(api.client.delete(f"/ports/{a['id']}"))
    assert api.said == {}


def test_routers_of_before_say_it_after_an_upgrade(api, routed):
    _, (a, _), ext, lsp = routed
    _, address = fip(api, ext, a)
    api.said.clear()
    api.bootstrap_announcements()
    assert api.said == {lsp: f"{MAC} {address}"}
    as_(api, ONE)
