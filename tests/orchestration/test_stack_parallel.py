"""Resources that do not need each other are worked on at the same time."""
import threading
import time

import pytest

from services.orchestration.app import engine as eng
from tests.orchestration.test_stack_runs import lab  # noqa: F401
from tests.orchestration.test_stack_safety import SRV, changed, cloud, nested, stack  # noqa: F401
from tests.orchestration.test_stacks import stk  # noqa: F401

NET = {"type": "OS::Neutron::Net", "properties": {"name": "n"}}
SUB = {"type": "OS::Neutron::Subnet", "properties": {"network": {"get_resource": "net"}, "cidr": "10.0.0.0/24"}}
ROUTER = {"type": "OS::Neutron::Router"}
IFACE = {"type": "OS::Neutron::RouterInterface", "properties": {"router": {"get_resource": "r"}, "subnet": {"get_resource": "sub"}}}
FIP = {"type": "OS::Neutron::FloatingIP", "properties": {"floating_network": "ext"}}


def vm(name, network=None, **more):
    return {"type": "OS::Nova::Server", "properties": {**SRV["properties"], "name": name, "network": network or {"get_resource": "net"}}, **more}


def before(t, first, then):
    o = eng.order(eng.load(t))
    return o.index(first) < o.index(then)


# ---- what waits for what ----

def test_who_uses_a_network_waits_for_its_subnets_and_routers():
    t = stack(vm=vm("a"), lb={"type": "OS::Octavia::LoadBalancer", "properties": {"vip_network": {"get_resource": "net"}}}, net=NET, sub=SUB, r=ROUTER, i=IFACE)
    needs = eng.needed(eng.load(t))
    assert {"net", "sub", "i"} <= needs["vm"] and {"net", "sub", "i"} <= needs["lb"]
    assert needs["sub"] == {"net"} and needs["i"] == {"r", "sub"}


def test_a_name_counts_as_a_reference():
    t = {"parameters": {"net_name": {"type": "string", "default": "x"}},
         **stack(vm=vm("a", "n"), vm2=vm("b", {"get_param": "net_name"}), sub=SUB, net=NET, other={"type": "OS::Neutron::Net", "properties": {"name": {"get_param": "net_name"}}})}
    needs = eng.needed(eng.load(t))
    assert needs["vm"] == {"net", "sub"} and needs["vm2"] == {"other"}


def test_an_address_waits_for_the_routers():
    t = stack(a={"type": "OS::Neutron::FloatingIPAssociation", "properties": {"floatingip_id": {"get_resource": "f"}, "server_id": {"get_resource": "vm"}}},
              f=FIP, vm=vm("a"), net=NET, sub=SUB, r=ROUTER, i=IFACE)
    assert "i" in eng.needed(eng.load(t))["a"]


def test_what_is_not_said_never_makes_a_cycle():
    """The subnet waits for the server here, so the server cannot wait for the subnet."""
    t = stack(net=NET, vm=vm("a"), sub={**SUB, "depends_on": "vm"})
    assert before(t, "vm", "sub") and eng.needed(eng.load(t))["vm"] == {"net"}
    assert sorted(eng.order(eng.load(stack(a=vm("b", "x"), b={"type": "OS::Neutron::Net", "properties": {"name": "x"}, "depends_on": "a"})))) == ["a", "b"]


# ---- at the same time ----

class Meter:
    """How many are in it at once."""

    def __init__(self, monkeypatch, cloud, method, path, slow=0.08):  # noqa: F811
        self.now = self.most = 0
        self.lock, real = threading.Lock(), cloud.call

        def call(svc, m, p, *a, **k):
            if m == method and p.startswith(path):
                with self.lock:
                    self.now += 1
                    self.most = max(self.most, self.now)
                time.sleep(slow)
                with self.lock:
                    self.now -= 1
            with self.lock:
                return real(svc, m, p, *a, **k)
        monkeypatch.setattr(cloud, "call", call)


@pytest.fixture
def wide(cloud, monkeypatch):  # noqa: F811
    monkeypatch.setattr(eng, "WIDTH", 5)
    return cloud


def many(n=8):
    return stack(net=NET, sub=SUB, **{f"vm{i}": vm(f"s{i}") for i in range(n)})


def test_five_at_once(wide, monkeypatch):
    m = Meter(monkeypatch, wide, "POST", "/servers")
    assert wide.create(many()) == "CREATE_COMPLETE" and m.most == 5
    assert len(wide.left("servers")) == 8
    ups = [p for meth, p, _ in wide.log if meth == "POST"]
    assert ups[:2] == ["/networks", "/subnets"]
    m = Meter(monkeypatch, wide, "DELETE", "/servers")
    wide.delete()
    assert wide.left() == [] and m.most == 5
    downs = [p.split("/")[1] for meth, p, _ in wide.log if meth == "DELETE"]
    assert downs[-2:] == ["subnets", "networks"]


def test_a_failure_begins_nothing_new_and_all_goes(wide):
    wide.sick = {"s1"}
    t = many()
    t["resources"]["late"] = vm("late", depends_on=["vm1"])
    assert wide.create(t) == "ROLLBACK_COMPLETE" and wide.left() == [] and "vm1" in wide.why()
    assert "late" not in [(b or {}).get("name") for _, _, b in wide.log]


def test_an_update_too(wide, monkeypatch):
    wide.create(many(2))
    m = Meter(monkeypatch, wide, "POST", "/servers")
    assert wide.update(many(8)) == "UPDATE_COMPLETE" and m.most == 5 and len(wide.left("servers")) == 8
    m = Meter(monkeypatch, wide, "DELETE", "/servers")
    assert wide.update(many(1)) == "UPDATE_COMPLETE" and m.most == 5 and wide.left("servers") == ["servers-3"] or len(wide.left("servers")) == 1


def test_parts_of_a_load_balancer_one_at_a_time(wide, monkeypatch):
    """They all change one configuration, and the volumes of one server take device names one after another."""
    monkeypatch.setattr(wide, "call", wide.call)
    vols = {f"v{i}": {"type": "OS::Cinder::Volume", "properties": {"size": 1}} for i in range(4)}
    at = {f"a{i}": {"type": "OS::Cinder::VolumeAttachment", "properties": {"volume_id": {"get_resource": f"v{i}"}, "instance_uuid": {"get_resource": "vm"}}} for i in range(4)}
    m = Meter(monkeypatch, wide, "POST", "/volumes/")
    assert wide.create(stack(vm=vm("a", "z"), **vols, **at)) == "CREATE_COMPLETE" and m.most == 1


def test_nested_stacks_at_the_same_time(wide, monkeypatch):
    t = stack(**{f"n{i}": {"type": "OS::Heat::Stack", "properties": {"template": stack(net=NET, vm=vm("x"))}} for i in range(4)})
    m = Meter(monkeypatch, wide, "POST", "/servers")
    assert wide.create(t) == "CREATE_COMPLETE" and m.most == 4 and len(wide.left("servers")) == 4
    kids = wide.db.query(wide.s.Stack).filter(wide.s.Stack.parent_id.is_not(None)).all()
    assert len(kids) == 4 and {k.status for k in kids} == {"CREATE_COMPLETE"} and len({k.parent_id for k in kids}) == 1
    wide.delete()
    assert wide.left() == [] and wide.db.query(wide.s.Stack).count() == 0


def test_a_run_that_was_taken_ends_all_its_parts(wide, monkeypatch):
    real, n = wide.call, []

    def call(svc, method, path, *a, **k):
        if (method, path) == ("POST", "/servers"):
            n.append(1)
            if len(n) == 2:
                with wide.s.SessionLocal() as db:
                    db.query(wide.s.Stack).update({"run_id": "another"})
                    db.commit()
            time.sleep(.05)
        return real(svc, method, path, *a, **k)
    monkeypatch.setattr(wide, "call", call)
    assert wide.create(many(20)) == "CREATE_IN_PROGRESS" and len(n) <= 6


# ---- a long run outlives the token of its user ----

def test_a_token_that_ends_is_renewed(monkeypatch):
    seen = []

    class R:
        def __init__(self, status):
            self.status_code, self.content, self.text = status, b"{}", ""

        def json(self):
            return {}

    def request(method, url, headers, json, timeout):
        seen.append(headers["Authorization"])
        return R(401 if headers["Authorization"] == "Bearer old" else 200)
    monkeypatch.setattr(eng.requests, "request", request)
    monkeypatch.setattr(eng.catalog, "url", lambda s: "http://x")
    api = eng.Api("Bearer old")
    with pytest.raises(eng.ResourceFailure, match="401"):
        api.call("net", "GET", "/networks")
    api.renew = lambda: "Bearer new"
    api.call("net", "GET", "/networks")
    api.call("net", "GET", "/networks")
    assert seen == ["Bearer old", "Bearer old", "Bearer new", "Bearer new"]


def test_a_run_can_renew_its_token(lab, monkeypatch):  # noqa: F811
    real, got = lab.call, []
    monkeypatch.setattr(lab, "call", lambda *a, **k: (got.append(lab.renew()), real(*a, **k))[1])
    assert lab.create(stack(net=NET)) == "CREATE_COMPLETE" and got == ["Bearer new-t1"]
