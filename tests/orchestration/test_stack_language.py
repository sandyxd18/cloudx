"""Functions, conditions and constraints of templates; rollback of updates; what changed outside of the stack."""
import json

import pytest
from fastapi import HTTPException

from services.orchestration.app import engine as eng
from tests.orchestration.test_stack_safety import SG, SRV, VOL, changed, cloud, nested, stack  # noqa: F401
from tests.orchestration.test_stacks import A, Req, stk  # noqa: F401

NET = {"type": "OS::Neutron::Net"}


def value(v, params=None, state=None, **k):
    return eng.resolve(v, params or {}, state or {}, **k)


def test_functions():
    assert value({"str_replace": {"template": "a $ip $ipx", "params": {"$ip": 1, "$ipx": {"get_param": "p"}}}}, {"p": "two"}) == "a 1 two"
    assert value({"list_join": [",", ["a", {"get_param": "p"}], ["b"]]}, {"p": 5}) == "a,5,b"
    assert value({"get_param": ["p", "k", 1]}, {"p": {"k": ["x", "y"]}}) == "y"
    assert value({"str_replace": {"template": "ip $ip", "params": {"$ip": {"get_attr": ["vm", "ip"]}}}}, preview=True) == "ip <vm.ip>"


@pytest.mark.parametrize("v", [{"get_file": "x"}, {"Fn::Join": ["", []]}, {"repeat": {}}, {"str_replace": {"template": 5}}, {"list_join": ","}, {"get_param": ["p", "nope"]},
                               {"if": ["nope", 1, 2]}])
def test_what_is_not_supported_is_refused(cloud, v):  # noqa: F811
    with pytest.raises(HTTPException) as e:
        cloud.create({"parameters": {"p": {"type": "json", "default": {"k": 1}}}, **stack(net={**NET, "properties": {"name": v}})})
    assert e.value.status_code == 400


COND = {"parameters": {"env": {"type": "string", "default": "dev"}},
        "conditions": {"prod": {"equals": [{"get_param": "env"}, "prod"]}, "small": {"not": "prod"}, "both": {"and": ["prod", "small"]}, "one": {"or": ["prod", "small"]}},
        "resources": {"net": NET, "extra": {**NET, "condition": "prod", "depends_on": "net"}, "never": {**NET, "condition": "both"}, "sg": {**SG, "condition": "one",
                      "properties": {"name": {"if": ["prod", "sg-prod", "sg-dev"]}}}},
        "outputs": {"extra": {"condition": "prod", "value": {"get_resource": "extra"}}, "net": {"value": {"get_resource": "net"}}}}


def test_conditions(cloud):  # noqa: F811
    assert cloud.create(COND) == "CREATE_COMPLETE"
    assert len(cloud.left("networks")) == 1 and [t["name"] for t in cloud.things.values() if t["id"].startswith("sec")] == ["sg-dev"]
    assert list(cloud.s.stack_outputs(A, "web", cloud.db)["outputs"]) == ["net"]
    assert cloud.update(COND, parameters={"env": "prod"}) == "UPDATE_COMPLETE" and len(cloud.left("networks")) == 2
    assert cloud.update(COND) == "UPDATE_COMPLETE" and len(cloud.left("networks")) == 1
    cloud.delete()
    assert cloud.left() == []


def test_a_reference_to_a_resource_that_is_not_there(cloud):  # noqa: F811
    t = {**COND, "resources": {**COND["resources"], "sub": {"type": "OS::Neutron::Subnet", "properties": {"network": {"get_resource": "extra"}, "cidr": "10.0.0.0/24"}}}}
    with pytest.raises(HTTPException) as e:
        cloud.create(t)
    assert e.value.status_code == 400 and "extra" in e.value.detail


@pytest.mark.parametrize("spec,bad,good", [
    ({"type": "string", "constraints": [{"length": {"min": 3, "max": 5}}]}, ["ab", "abcdef"], "abc"),
    ({"type": "number", "constraints": [{"range": {"min": 1, "max": 9}}]}, [0, 10], 9),
    ({"type": "string", "constraints": [{"allowed_values": ["a", "b"], "description": "a or b"}]}, ["c"], "b"),
    ({"type": "string", "constraints": [{"allowed_pattern": "[a-z]+"}]}, ["a1", "A"], "abc"),
    ({"type": "json"}, ["{", 5], {"a": 1}),
    ({"type": "comma_delimited_list"}, [5], ["a", "b"]),
])
def test_constraints(spec, bad, good):
    t = {"parameters": {"p": spec}, **stack(net=NET)}
    assert eng.merge_params(t, {"p": good}) == {"p": good}
    for b in bad:
        with pytest.raises(eng.TemplateError):
            eng.merge_params(t, {"p": b})


def test_lists_and_json_come_as_text_too():
    t = {"parameters": {"l": {"type": "comma_delimited_list"}, "j": {"type": "json"}}, **stack(net=NET)}
    assert eng.merge_params(t, {"l": "a, b", "j": '{"x": 1}'}) == {"l": ["a", "b"], "j": {"x": 1}}


def test_a_slow_pattern_is_cut_off():
    t = {"parameters": {"p": {"type": "string", "constraints": [{"allowed_pattern": "(a+)+$"}]}}, **stack(net=NET)}
    with pytest.raises(eng.TemplateError):
        eng.merge_params(t, {"p": "a" * 5000 + "b"})


HIDDEN = {"parameters": {"pw": {"type": "string", "hidden": True}, "n": {"type": "string", "default": "x"}},
          **stack(net={**NET, "properties": {"name": {"get_param": "n"}}}, sg={**SG, "properties": {"name": "sg", "description": {"get_param": "pw"}}})}


def test_a_hidden_parameter_is_not_shown_and_stays(cloud):  # noqa: F811
    cloud.create(HIDDEN, parameters={"pw": "s3cret"})
    shown = cloud.s.show_stack(A, "web", cloud.db)["stack"]["parameters"]
    assert shown == {"pw": "******", "n": "x"}
    cloud.log = []
    assert cloud.update(HIDDEN, parameters=shown) == "UPDATE_COMPLETE" and cloud.log == []       # what the dashboard sends back
    assert "s3cret" not in json.dumps([cloud.s.show_stack(A, "web", cloud.db), cloud.s.stack_events(A, "web", cloud.db)], default=str)


def test_the_name_of_the_stack(cloud):  # noqa: F811
    cloud.create(stack(net={**NET, "properties": {"name": {"list_join": ["-", [{"get_param": "OS::stack_name"}, "net"]]}}}))
    assert cloud.things["networks-1"]["name"] == "web-net"
    cloud.log = []
    assert cloud.update(stack(net={**NET, "properties": {"name": {"list_join": ["-", [{"get_param": "OS::stack_name"}, "net"]]}}})) == "UPDATE_COMPLETE" and cloud.log == []


# ---- rollback of an update ----

def bigger(cloud):  # noqa: F811
    old = stack(**VOL["resources"], sg=SG, net={**NET, "properties": {"mtu": 1500}})
    cloud.create(old)
    new = changed(changed(changed(old, "vol", size=9), "sg", rules=[{"protocol": "udp"}]), "net", mtu=1400)
    new["resources"].update(net2=NET, vm={**SRV, "depends_on": ["vol", "sg", "net", "net2"]})
    cloud.sick = {"vm"}
    return old, new


def test_an_update_that_fails_is_taken_back(cloud):  # noqa: F811
    old, new = bigger(cloud)
    assert cloud.update(new, rollback=True) == "UPDATE_ROLLBACK_COMPLETE" and "ERROR" in cloud.why()
    [net], [vol] = cloud.left("networks"), cloud.left("volumes")
    assert cloud.things[net]["mtu"] == 1500 and cloud.left("servers") == []
    assert (vol, cloud.things[vol]["size"]) == ("volumes-1", 9)       # the data is safe, and it stays big
    assert [b["protocol"] for m, p, b in cloud.log if p.endswith("/rules") and m == "POST"][-1] == "tcp"
    assert json.loads(cloud.db.query(cloud.s.Stack).one().template) == old
    cloud.sick = set()
    assert cloud.update(new) == "UPDATE_COMPLETE"


def test_without_a_rollback_it_stops(cloud):  # noqa: F811
    _, new = bigger(cloud)
    assert cloud.update(new, rollback=False) == "UPDATE_FAILED" and len(cloud.left("networks")) == 2


def test_a_rollback_that_fails_says_both(cloud):  # noqa: F811
    old, new = bigger(cloud)
    cloud.broken = {("DELETE", "/servers")}
    assert cloud.update(new, rollback=True) == "UPDATE_ROLLBACK_FAILED"
    cloud.broken = set()
    assert cloud.update(changed(old, "vol", size=9)) == "UPDATE_COMPLETE" and cloud.left("servers") == []


def test_a_volume_that_the_update_removes_is_there_until_the_end(cloud):  # noqa: F811
    old = stack(**VOL["resources"], net=NET)
    cloud.create(old)
    cloud.sick = {"vm"}
    assert cloud.update(stack(net=NET, vm=SRV), rollback=True) == "UPDATE_ROLLBACK_COMPLETE"
    assert cloud.left() == ["networks-2", "volumes-1"] or cloud.left() == ["networks-1", "volumes-2"]
    assert not [p for m, p, b in cloud.log if m == "DELETE" and p.startswith("/volumes")]       # the same volume, with its data
    cloud.sick = set()
    assert cloud.update(stack(net=NET, vm=SRV)) == "UPDATE_COMPLETE" and cloud.left("volumes") == []


def test_a_server_that_goes_keeps_its_network_until_then(cloud):  # noqa: F811
    inner = {**SRV, "properties": {**SRV["properties"], "network": {"get_resource": "net"}}}
    cloud.create(stack(net=NET, vm=inner))
    assert cloud.update(stack(other=NET)) == "UPDATE_COMPLETE"
    assert [p.split("/")[1] for m, p, b in cloud.log if m == "DELETE"] == ["servers", "networks"] and len(cloud.left()) == 1


def test_a_new_volume_of_the_same_name_needs_the_name(cloud):  # noqa: F811
    cloud.create(VOL)
    assert cloud.update({"resources": {"vol2": VOL["resources"]["vol"]}}) == "UPDATE_COMPLETE"
    assert [(m, p) for m, p, b in cloud.log if m != "GET"][-2:] == [("DELETE", "/volumes/volumes-1"), ("POST", "/volumes")]


def test_a_nested_template_has_its_own_references(cloud):  # noqa: F811
    inner = {"parameters": {"cidr": {"type": "string"}}, "resources": {"n": NET, "s": {"type": "OS::Neutron::Subnet", "properties": {
        "network": {"get_resource": "n"}, "cidr": {"get_param": "cidr"}}}}, "outputs": {"id": {"value": {"get_resource": "s"}}}}
    t = {"resources": {"child": {"type": "OS::Heat::Stack", "properties": {"template": inner, "parameters": {"cidr": "10.1.0.0/24"}}}},
         "outputs": {"sub": {"value": {"get_attr": ["child", "outputs", "id"]}}}}
    assert cloud.create(t) == "CREATE_COMPLETE"
    assert cloud.s.stack_outputs(A, "web", cloud.db)["outputs"] == {"sub": cloud.left("subnets")[0]}
    cloud.log = []
    assert cloud.update(t) == "UPDATE_COMPLETE" and cloud.log == []


# ---- what changed outside of the stack ----

def drift(cloud):  # noqa: F811
    return {r["resource_name"]: (r["drift"], r["differences"]) for r in cloud.s.check_stack(A, "web", Req(), cloud.db)["resources"]}


def test_check(cloud):  # noqa: F811
    t = stack(**VOL["resources"], net={**NET, "properties": {"name": "n", "mtu": 1500}}, vm=SRV)
    cloud.create(t)
    assert {d for d, _ in drift(cloud).values()} == {"IN_SYNC"}
    [vol], [net], [vm] = cloud.left("volumes"), cloud.left("networks"), cloud.left("servers")
    cloud.things[vol]["size"] = 20
    cloud.things[net]["name"] = "other"
    del cloud.things[vm]
    got = drift(cloud)
    assert got["vol"] == ("MODIFIED", [{"property": "size", "expected": 5, "actual": 20}])
    assert got["net"] == ("MODIFIED", [{"property": "name", "expected": "n", "actual": "other"}]) and got["vm"][0] == "DELETED"
    assert cloud.update(t) == "UPDATE_COMPLETE" and len(cloud.left("servers")) == 1 and cloud.left("volumes") == [vol]


def test_check_looks_into_nested_stacks(cloud):  # noqa: F811
    cloud.create(nested(net=NET))
    assert drift(cloud)["child"][0] == "IN_SYNC"
    del cloud.things["networks-1"]
    assert drift(cloud)["child"] == ("MODIFIED", [{"property": "net", "expected": "exists", "actual": "deleted"}])


def test_check_does_not_take_a_failing_service_for_a_deletion(cloud):  # noqa: F811
    cloud.create(stack(net=NET))
    cloud.broken = {("GET", "/networks")}
    assert drift(cloud)["net"][0] == "UNKNOWN"


def test_preview_of_an_update(cloud):  # noqa: F811
    old = stack(**VOL["resources"], net=NET, sub={"type": "OS::Neutron::Subnet", "properties": {"network": {"get_resource": "net"}, "cidr": "10.0.0.0/24"}}, sg=SG)
    cloud.create(old)
    new = changed(changed(old, "net", mtu=1400), "vol", size=9)
    new["resources"]["vm"] = SRV
    del new["resources"]["sg"]
    cloud.log = []
    ask = lambda t: cloud.s.preview_update(A, "web", cloud.s.StackUpdate(template=t), cloud.db)   # noqa: E731
    assert {c["resource_name"]: (c["action"], c["properties"]) for c in ask(new)["changes"]} == {
        "vol": ("update", ["size"]), "net": ("replace", ["mtu"]), "sub": ("replace", ["network"]), "vm": ("create", []), "sg": ("delete", [])}
    assert {c["action"] for c in ask(old)["changes"]} == {"keep"} and cloud.log == [] and cloud.status() == "CREATE_COMPLETE"
    with pytest.raises(HTTPException) as e:
        ask(changed(old, "vol", name="x"))
    assert e.value.status_code == 400


def test_check_of_rules(cloud, monkeypatch):  # noqa: F811
    cloud.create(stack(sg={**SG, "properties": {"name": "sg", "rules": [{"protocol": "tcp", "port_range_min": 22, "port_range_max": 22}]}}))
    real = cloud.call

    def call(svc, method, path, *a, **k):
        if (method, path.split("/")[1]) == ("GET", "security-groups"):
            return {"name": "sg", "security_group_rules": [{"direction": "ingress", "ethertype": "IPv4", "protocol": "udp", "port_range_min": 53, "port_range_max": 53, "remote_ip_prefix": "10.0.0.0/8"}]}
        return real(svc, method, path, *a, **k)
    monkeypatch.setattr(cloud, "call", call)
    assert drift(cloud)["sg"] == ("MODIFIED", [{"property": "rules", "expected": ["ingress IPv4 tcp 22-22"], "actual": ["ingress IPv4 udp 53-53 10.0.0.0/8"]}])
