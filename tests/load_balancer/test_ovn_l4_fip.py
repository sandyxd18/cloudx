from services.load_balancer.app.drivers import ovn_l4


def test_floating_ip_is_also_a_vip(monkeypatch):
    calls = []
    monkeypatch.setattr(ovn_l4, "_nb", lambda *a, **k: calls.append(a) or "")
    lb = {"id": "L", "vip_address": "10.0.0.5", "vip_floating_ip": "172.17.0.9"}
    ls = {"id": "S", "protocol": "TCP", "protocol_port": 80, "default_pool_id": "P",
          "pools": [{"id": "P", "lb_algorithm": "ROUND_ROBIN", "members": [{"address": "10.0.0.2", "protocol_port": 80, "weight": 1}]}]}
    ovn_l4.OVNL4Driver({}).apply(lb, [ls])
    assert ("set", "load_balancer", "cloudx-ls-S", 'vips:"172.17.0.9:80"="10.0.0.2:80"') in calls


def test_reconcile_attachments_covers_newly_joined_switch(monkeypatch):
    calls = []

    def fake_nb(*args, check=True):
        calls.append(args)
        cmd = args[0]
        if cmd == "ls-list":
            return "sw-vip\nsw-new"
        if cmd == "lsp-list":
            return "lsp-vip-router" if args[1] == "sw-vip" else "lsp-new-router"
        if cmd == "lr-list":
            return "r1"
        if cmd == "lrp-list":
            return "lrp-vip\nlrp-new"
        if cmd == "get" and args[1] == "logical_switch_port":
            return '"lrp-vip"' if args[2] == "lsp-vip-router" else '"lrp-new"'
        if cmd == "get" and args[1] == "logical_router_port":
            return "[]"
        return ""

    monkeypatch.setattr(ovn_l4, "_nb", fake_nb)
    lb = {"id": "L", "vip_address": "10.0.0.5", "vip_switch": "sw-vip"}
    ls = {"id": "S", "protocol": "TCP", "protocol_port": 80}
    ovn_l4.OVNL4Driver({}).reconcile_attachments(lb, [ls])
    assert ("--may-exist", "ls-lb-add", "sw-new", "cloudx-ls-S") in calls

def test_a_router_does_not_take_an_address_of_its_external_network(monkeypatch):
    """It answers there for the load balancers that it has: a private network with the same range would take the address from its owner."""
    calls, networks = [], {"lrp-vip": '["10.0.0.1/24"]', "lrp-ext": '["203.0.113.9/24", "2001:db8::9/64"]'}

    def fake_nb(*args, check=True):
        calls.append(args)
        if args[0] in ("ls-list", "lr-list", "lrp-list"):
            return {"ls-list": "u1 (sw-vip)\nu2 (sw-ext)", "lr-list": "u3 (r1)", "lrp-list": "u4 (lrp-vip)\nu5 (lrp-ext)"}[args[0]]
        if args[0] == "lsp-list":
            return "u6 (to-vip)" if args[1] == "sw-vip" else "u7 (to-ext)"
        if args[:2] == ("get", "logical_switch_port"):
            return {"to-vip": '"lrp-vip"', "to-ext": '"lrp-ext"'}[args[2]]
        if args[:2] == ("get", "logical_router_port"):
            return networks[args[2]] if args[3] == "networks" else "[gw]" if (args[2], args[3]) == ("lrp-ext", "gateway_chassis") else "[]"
        return ""

    monkeypatch.setattr(ovn_l4, "_nb", fake_nb)
    lb, put, drop = {"id": "L", "vip_address": "10.0.0.5", "vip_switch": "sw-vip"}, ("--may-exist", "lr-lb-add", "r1", "cloudx-ls-S"), ("--if-exists", "lr-lb-del", "r1", "cloudx-ls-S")
    ovn_l4.OVNL4Driver({}).reconcile_attachments(lb, [{"id": "S"}])
    assert put in calls and drop not in calls
    calls.clear()
    networks["lrp-ext"] = '["10.0.0.9/24"]'
    monkeypatch.setattr(ovn_l4, "_balancers", lambda: {"cloudx-ls-S": {"ip_port_mappings": {}}})
    ovn_l4.OVNL4Driver({}).repair_health_checks(lb, [{"id": "S", "default_pool_id": None, "pools": []}])   # at the start: those that were made before
    assert drop in calls and put not in calls
    monkeypatch.setattr(ovn_l4.OVNL4Driver, "_attach", lambda *a: ovn_l4._nb("false"))
    monkeypatch.setattr(ovn_l4, "_nb", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no such switch")))
    ovn_l4.OVNL4Driver({}).repair_health_checks(lb, [{"id": "S", "default_pool_id": None, "pools": []}])   # the others get their turn
