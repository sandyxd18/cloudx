"""Network load balancers: what OVN has after every change, and after OVN or networking-api were away."""
import pytest
from tests.networking_peer import net_ports


def server(lbs, address, network="net-p2", project="p2", name=None):
    """The port of a server, as networking has it."""
    m = lbs.net.models
    with lbs.net.db.SessionLocal() as db:
        port = m.Port(name=name or f"vm-{network}-{address}", network_id=network, subnet_id=f"sub-{network}", project_id=project, fixed_ip=address,
                      mac_address=f"02:00:00:00:00:{int(address.split('.')[-1]):02x}", logical_port_name=f"lsp-{network}-{address}")
        db.add(port)
        db.commit()
        return port.logical_port_name


def pool(lbs, lb, members=("10.3.0.21",), port=80, protocol="TCP", **kw):
    ls = lbs.ok("POST", f"/load-balancers/{lb['id']}/listeners", 201, name=f"l{port}", protocol=protocol, protocol_port=port)
    return ls, lbs.ok("POST", f"/listeners/{ls['id']}/pools", 201, name=f"p{port}", protocol_port=8080, members=[{"address": a} for a in members], **kw)


def status(lbs, lb):
    row = lbs.ok("GET", f"/load-balancers/{lb['id']}")
    return row["provisioning_status"], row["status_reason"]


def test_a_new_nlb_is_there_when_the_request_answers(lbs):
    lb = lbs.nlb()
    assert (lb["provisioning_status"], lb["operating_status"], lb["status_reason"], lb["managed_security_group"]) == ("ACTIVE", "ONLINE", None, None)
    ls, _ = pool(lbs, lb, ["10.3.0.21", "10.3.0.22"])
    row = lbs.ovn.lb(ls["id"])
    vip = lb["vip_address"]
    assert row["vips"] == {f"{vip}:80": "10.3.0.21:8080,10.3.0.22:8080"} and row["protocol"] == "tcp"
    assert row["options"] == {"reject": "true"} and row["external_ids"] == {"cloudx_lb": lb["id"]}
    assert lbs.ovn.on(ls["id"]) == ({"p2-net"}, 0)
    assert status(lbs, lb) == ("ACTIVE", None)
    assert [k for k, _ in lbs.events] == ["load_balancer.create", "load_balancer.update", "load_balancer.update"]
    assert lbs.events[0][1] == {"id": lb["id"], "name": "web", "lb_type": "NLB", "project_id": "p2", "user_id": "u-other", "actor_project_id": "p2"}


def test_the_address_becomes_the_leg_of_a_router(lbs):
    """Its own subnet reaches it that way."""
    lb = lbs.nlb()
    assert len(lbs.legs) == 1 and f"lb-{lb['vip_port_id']}" in lbs.legs[0]
    with lbs.net.db.SessionLocal() as db:
        assert db.get(lbs.net.models.Port, lb["vip_port_id"]).device_owner == "cloudx:loadbalancer:l4"


def test_a_change_touches_only_its_own_listener_and_nothing_twice(lbs):
    lb = lbs.nlb()
    one, _ = pool(lbs, lb, port=80)
    two, p2 = pool(lbs, lb, port=81)
    before, uuid = dict(lbs.ovn.lb(one["id"])), lbs.ovn.lb(two["id"])["_uuid"]
    lbs.ovn.calls.clear()
    lbs.ok("POST", f"/pools/{p2['id']}/members", 201, address="10.3.0.30")
    assert len(lbs.ovn.calls) == 1 and "vips=" in " ".join(lbs.ovn.calls[0]) and "protocol" not in " ".join(lbs.ovn.calls[0])
    assert lbs.ovn.lb(one["id"]) == before and lbs.ovn.lb(two["id"])["_uuid"] == uuid   # changed in place: connections stay
    lbs.ok("PUT", f"/load-balancers/{lb['id']}", name="other")
    assert len(lbs.ovn.calls) == 1


def test_a_floating_ip_is_a_vip_too(lbs):
    lb = lbs.nlb(floating_network="net-ext")
    ls, p = pool(lbs, lb)
    assert set(lbs.ovn.lb(ls["id"])["vips"]) == {f"{lb['vip_address']}:80", f"{lb['vip_floating_ip']}:80"}
    assert lbs.names[f"load_balancer:{lb['id']}"][1] == [lb["vip_floating_ip"]]
    server(lbs, "10.3.0.21")
    lbs.ok("POST", f"/pools/{p['id']}/health-monitors", 201, type="TCP")
    assert set(lbs.ovn.checks(ls["id"])) == set(lbs.ovn.lb(ls["id"])["vips"])


def test_options_of_a_pool_in_ovn(lbs):
    ls, p = pool(lbs, lbs.nlb(), ["10.3.0.21", "10.3.0.22"], protocol="UDP", port=53, lb_algorithm="SOURCE_IP")
    assert (lbs.ovn.lb(ls["id"])["protocol"], lbs.ovn.lb(ls["id"])["selection_fields"]) == ("udp", ["ip_src"])
    lbs.ok("PUT", f"/pools/{p['id']}", lb_algorithm="ROUND_ROBIN")
    assert lbs.ovn.lb(ls["id"])["selection_fields"] == []
    lbs.ok("PUT", f"/pools/{p['id']}/members/{p['members'][0]['id']}", weight=0)   # no new connections
    assert list(lbs.ovn.lb(ls["id"])["vips"].values()) == ["10.3.0.22:8080"]
    lbs.ok("DELETE", f"/pools/{p['id']}/members/{p['members'][1]['id']}", 204)
    assert list(lbs.ovn.lb(ls["id"])["vips"].values()) == [""]   # refused, not left waiting


def test_a_server_that_has_the_address_twice_in_a_pool_is_one_backend(lbs):
    ls, p = pool(lbs, lbs.nlb())
    lbs.ok("POST", f"/pools/{p['id']}/members", 409, address="10.3.0.21")
    lbs.ok("POST", f"/pools/{p['id']}/members", 201, address="10.3.0.21", protocol_port=9090)
    assert list(lbs.ovn.lb(ls["id"])["vips"].values()) == ["10.3.0.21:8080,10.3.0.21:9090"]


# ── Health checks ─────────────────────────────────────────────────────────────

def sources(lbs):
    return {p.fixed_ip: p for p in net_ports(lbs.net).values() if p.name.startswith("lb-check-")}


def test_members_are_checked_from_an_address_of_their_own_subnet(lbs):
    """Not from the VIP: OVN answers for the address that checks, so a member could not be a client of that VIP."""
    lb = lbs.nlb()
    a = server(lbs, "10.3.0.21")
    ls, p = pool(lbs, lb, ["10.3.0.21", "10.3.0.99"])   # nobody has the second address: it is not checked
    lbs.ok("POST", f"/pools/{p['id']}/health-monitors", 201, type="TCP", delay=7, timeout=3, max_retries=2)
    (source,) = sources(lbs).values()
    assert source.fixed_ip != lb["vip_address"] and (source.project_id, source.device_owner) == ("p2", "cloudx:loadbalancer")
    assert lbs.ovn.lb(ls["id"])["ip_port_mappings"] == {"10.3.0.21": f"{a}:{source.fixed_ip}"}
    assert lbs.ovn.checks(ls["id"]) == {f"{lb['vip_address']}:80": {"interval": "7", "timeout": "3", "failure_count": "2", "success_count": "1"}}
    lbs.ok("PUT", f"/pools/{p['id']}/health-monitors", delay=9)
    assert lbs.ovn.checks(ls["id"])[f"{lb['vip_address']}:80"]["interval"] == "9" and list(sources(lbs)) == [source.fixed_ip]
    lbs.ok("DELETE", f"/pools/{p['id']}/health-monitors", 204)
    assert sources(lbs) == {} and lbs.ovn.lb(ls["id"])["ip_port_mappings"] == {} and lbs.ovn.checks(ls["id"]) == {}


def test_members_on_two_subnets_and_a_service_that_stopped_half_way(lbs):
    server(lbs, "10.3.0.21")
    server(lbs, "10.1.0.21", "net-shared")
    lb = lbs.nlb()
    ls, p = pool(lbs, lb, ["10.3.0.21", "10.1.0.21"])
    lbs.ok("POST", f"/pools/{p['id']}/health-monitors", 201, type="TCP")
    assert sorted(a[:5] for a in sources(lbs)) == ["10.1.", "10.3."]
    before = lbs.ovn.lb(ls["id"])["ip_port_mappings"]
    with lbs.m.SessionLocal() as db:
        db.query(lbs.m.CheckPort).delete()
        db.commit()
    lbs.ok("PUT", f"/pools/{p['id']}/health-monitors", delay=9)
    assert status(lbs, lb) == ("ACTIVE", None) and len(sources(lbs)) == 2 and lbs.ovn.lb(ls["id"])["ip_port_mappings"] == before


@pytest.mark.parametrize("ports, want", [
    ([("net-p2", "p2"), ("net-p1", "p1")], "net-p2"),       # the same address in two projects
    ([("net-p1", "p1")], None),                             # only another project has it
    ([("net-shared", "p2"), ("net-p1", "p1")], "net-shared"),   # behind a router
    ([("net-shared", "p2"), ("net-ext", "p2")], None),      # cannot be told apart: no check is better than a wrong one
])
def test_the_server_of_a_member_is_looked_up_in_the_reach_of_its_load_balancer(lbs, ports, want):
    for network, project in ports:
        server(lbs, "10.3.0.21", network, project)
    ls, p = pool(lbs, lbs.nlb())
    lbs.ok("POST", f"/pools/{p['id']}/health-monitors", 201, type="TCP")
    got = lbs.ovn.lb(ls["id"])["ip_port_mappings"]
    assert [v.split(":")[0] for v in got.values()] == ([f"lsp-{want}-10.3.0.21"] if want else [])


def test_the_state_of_a_member_is_the_one_of_its_own_port(lbs):
    lsp = server(lbs, "10.3.0.21")
    ls, p = pool(lbs, lbs.nlb())
    lbs.ok("POST", f"/pools/{p['id']}/health-monitors", 201, type="TCP")
    row = {"ip": "10.3.0.21", "port": 8080, "protocol": "tcp", "logical_port": lsp, "status": "offline"}
    lbs.ovn.monitors = [{**row, "logical_port": "someone-elses", "status": "online"}, {**row, "protocol": "udp", "status": "online"}, row]
    state = lambda: lbs.ok("GET", f"/pools/{p['id']}/members")["members"][0]["operating_status"]   # noqa: E731
    lbs.m.controller.read_health()
    assert state() == "OFFLINE"
    row["status"] = None   # not known yet
    lbs.m.controller.read_health()
    assert state() == "OFFLINE"
    assert lbs.ok("POST", f"/pools/{p['id']}/members", 201, address="10.3.0.22")["operating_status"] == "OFFLINE"   # nobody has seen it work
    lbs.ok("DELETE", f"/pools/{p['id']}/health-monitors", 204)
    assert state() == "ONLINE"   # nobody looks any more


# ── What goes wrong ───────────────────────────────────────────────────────────

def test_a_change_while_ovn_is_away_says_so_and_comes_later(lbs):
    lb = lbs.nlb()
    ls, p = pool(lbs, lb)
    lbs.ovn.down = True
    lbs.ok("POST", f"/pools/{p['id']}/members", 201, address="10.3.0.30")
    assert status(lbs, lb) == ("ERROR", "OVN: connection refused")
    assert [e for k, e in lbs.events if k == "load_balancer.error"] == [{"id": lb["id"], "name": "web", "reason": "OVN: connection refused", "project_id": "p2"}]
    lbs.m.controller.round_(0.0)
    assert status(lbs, lb)[0] == "ERROR" and len([k for k, _ in lbs.events if k == "load_balancer.error"]) == 1
    lbs.ovn.down = False
    lbs.m.controller.round_(0.0)
    assert status(lbs, lb) == ("ACTIVE", None) and "10.3.0.30:8080" in str(lbs.ovn.lb(ls["id"])["vips"])


def test_without_networking_the_health_checks_stay(lbs, monkeypatch):
    server(lbs, "10.3.0.21")
    lb = lbs.nlb()
    ls, p = pool(lbs, lb)
    lbs.ok("POST", f"/pools/{p['id']}/health-monitors", 201, type="TCP")
    before = lbs.ovn.lb(ls["id"])["ip_port_mappings"]

    def down(*a, **k):
        raise lbs.m.requests.ConnectionError("down")
    with monkeypatch.context() as mp:
        mp.setattr(lbs.m.peers, "net", down)
        lbs.ok("POST", f"/pools/{p['id']}/members", 201, address="10.3.0.30")
        assert status(lbs, lb) == ("ERROR", "networking-api does not answer") and lbs.ovn.lb(ls["id"])["ip_port_mappings"] == before
    lbs.m.controller.unfinished()
    assert status(lbs, lb) == ("ACTIVE", None)


def test_a_delete_is_finished_when_nothing_is_left(lbs):
    server(lbs, "10.3.0.21")
    lb = lbs.nlb(floating_network="net-ext")
    ls, p = pool(lbs, lb)
    lbs.ok("POST", f"/pools/{p['id']}/health-monitors", 201, type="TCP")
    lbs.ovn.down = True
    assert lbs.ok("DELETE", f"/load-balancers/{lb['id']}", 202) == {"status": "deleting", "id": lb["id"]}
    assert status(lbs, lb) == ("PENDING_DELETE", "OVN: connection refused")
    assert lbs.client.post(f"/pools/{p['id']}/members", json={"address": "10.3.0.30"}).status_code == 409
    assert len(net_ports(lbs.net)) == 3   # the address is not free while something answers there
    lbs.ovn.down = False
    lbs.m.controller.unfinished()
    lbs.ok("GET", f"/load-balancers/{lb['id']}", 404)
    assert lbs.ovn.tables["load_balancer"] == {} and lbs.names == {}
    assert [p.name for p in net_ports(lbs.net).values()] == ["vm-net-p2-10.3.0.21"]
    with lbs.m.SessionLocal() as db:
        assert [db.query(t).count() for t in (lbs.m.Listener, lbs.m.Pool, lbs.m.Member, lbs.m.HealthMonitor, lbs.m.CheckPort)] == [0] * 5
    assert lbs.events[-1] == ("load_balancer.delete", {"id": lb["id"], "name": "web", "project_id": "p2", "user_id": "u-other", "actor_project_id": "p2"})


def test_an_address_that_is_gone_already_does_not_keep_a_load_balancer(lbs):
    lb = lbs.nlb()
    lbs.ok("DELETE", f"/load-balancers/{lb['id']}")
    lb = lbs.nlb()
    with lbs.net.db.SessionLocal() as db:
        db.delete(db.get(lbs.net.models.Port, lb["vip_port_id"]))
        db.commit()
    assert lbs.ok("DELETE", f"/load-balancers/{lb['id']}")["status"] == "deleted"


def test_the_comparison_puts_ovn_right_and_leaves_what_is_right_alone(lbs):
    lb = lbs.nlb()
    one, _ = pool(lbs, lb, port=80)
    two, _ = pool(lbs, lb, port=81)
    asked = len(lbs.seen["calls"])
    lbs.ovn.calls.clear()
    lbs.m.controller.compare()
    assert lbs.ovn.calls == [] and len(lbs.seen["calls"]) == asked + 1   # one list of ports for all of them
    lbs.ovn.lb(one["id"])["vips"] = {"9.9.9.9:80": ""}
    lbs.ovn._change(["destroy", "load_balancer", lbs.ovn.lb(two["id"])["_uuid"]])
    lbs.ovn.new("load_balancer", name=f"cloudx-ls-{two['id']}")   # made by hand, twice
    lbs.ovn.new("load_balancer", name=f"cloudx-ls-{two['id']}")
    lbs.ovn.new("load_balancer", name="cloudx-ls-left-over", external_ids={"cloudx_lb": "gone"})
    lbs.ovn.new("load_balancer", name="someone-elses")
    lbs.m.controller.compare()
    names = sorted(r["name"] for r in lbs.ovn.tables["load_balancer"].values())
    assert names == sorted([f"cloudx-ls-{one['id']}", f"cloudx-ls-{two['id']}", "someone-elses"])
    assert list(lbs.ovn.lb(one["id"])["vips"]) == [f"{lb['vip_address']}:80"] and list(lbs.ovn.lb(two["id"])["vips"]) == [f"{lb['vip_address']}:81"]


def test_a_router_does_not_take_an_address_of_its_external_network(lbs):
    """It answers there for the load balancers that it has: a private network with the same range would take the address from its owner."""
    o = lbs.ovn
    lb = lbs.nlb()
    ls, _ = pool(lbs, lb)
    legs = [o.new("logical_router_port", name="leg-home", networks="10.9.0.1/24"), o.new("logical_router_port", name="leg-ext", networks=["203.0.113.9/24", "2001:db8::9/64"], gateway_chassis=["gw"])]
    joins = [o.new("logical_switch_port", name=f"to-{n}", type="router", options={"router-port": n}) for n in ("leg-home", "leg-ext")]
    o.named("logical_switch", "p2-net")["ports"].append(joins[0])
    o.switch("ext", joins[1])
    o.new("logical_router", name="r", ports=legs)
    lbs.m.controller.compare()
    assert o.on(ls["id"]) == ({"p2-net"}, 1)
    o.named("logical_router_port", "leg-ext")["networks"] = [f"{lb['vip_address']}/24"]
    lbs.m.controller.compare()   # also those that were made before
    assert o.on(ls["id"]) == ({"p2-net"}, 0)


def test_it_is_on_every_switch_that_a_router_joins(lbs):
    o = lbs.ovn
    lb = lbs.nlb()
    ls, _ = pool(lbs, lb)
    home = o.named("logical_switch", "p2-net")
    legs = [o.new("logical_router_port", name=n) for n in ("leg-home", "leg-new")] + [o.new("logical_router_port", name="leg-ext", gateway_chassis=["gw"])]
    joins = [o.new("logical_switch_port", name=f"to-{n}", type="router", options={"router-port": n}) for n in ("leg-home", "leg-new", "leg-ext")]
    home["ports"].append(joins[0])
    o.switch("new", joins[1])
    o.switch("ext", joins[2])   # its clients come to the floating IP, by the router
    o.new("logical_router", name="r", ports=legs)
    own = o.new("logical_router_port", name="leg-vip")   # the small router of an address
    home["ports"].append(o.new("logical_switch_port", name="vip", type="router", options={"router-port": "leg-vip"}))
    o.new("logical_router", name="lb-vip", ports=[own], external_ids={"cloudx_port": "vip"})
    lbs.m.controller.compare()
    assert o.on(ls["id"]) == ({"p2-net", "new"}, 1)
    home["ports"].remove(joins[0])
    lbs.m.controller.compare()
    assert o.on(ls["id"]) == ({"p2-net"}, 0)


def test_an_older_networking_api_does_not_stop_an_nlb(lbs, monkeypatch):
    real = lbs.m.peers.net

    def older(method, path, *a, **kw):
        if path.startswith("/internal/ports/"):
            path = "/no/such/route"
        return real(method, path, *a, **kw)
    monkeypatch.setattr(lbs.m.peers, "net", older)
    assert lbs.nlb()["provisioning_status"] == "ACTIVE"


def test_one_controller_at_a_time(lbs, monkeypatch):
    from contextlib import contextmanager

    @contextmanager
    def taken():
        yield False
    monkeypatch.setattr(lbs.m.controller, "controller", taken)
    monkeypatch.setattr(lbs.m.controller, "fail_over", lambda: 1 / 0)
    assert lbs.m.controller.round_(5.0) == 5.0
