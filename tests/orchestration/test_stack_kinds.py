"""Resources of the other services: load balancers, DNS, queues, buckets, shares, key pairs, server groups, attached volumes."""
import json
import re
from pathlib import Path

import pytest
from fastapi import HTTPException

from services.orchestration.app import engine as eng
from tests.orchestration.test_stack_language import drift
from tests.orchestration.test_stack_safety import SRV, VOL, Cloud, changed, cloud, stack  # noqa: F401
from tests.orchestration.test_stacks import A, _patch_api, stk  # noqa: F401


class Wide(Cloud):
    """Also what is made below something else (/pools/{id}/members), by PUT (/queues/{name}), and what is attached."""

    def call(self, svc, method, path, body=None, ok=(200, 201, 202, 204)):
        parts = path.strip("/").split("/")
        self.svcs = getattr(self, "svcs", {})
        self.svcs[parts[0]] = svc
        if path == "/keypairs/import":   # known by its name
            self.things[body["name"]] = {"id": 7, **body}
            return self.things[body["name"]]
        if parts[0] == "floating-ips" and len(parts) == 3:
            return {}
        if parts[0] == "shares" and parts[-1] == "extend":
            self.log.append((method, path, body))
            return self.things[parts[1]].update(body) or self.things[parts[1]]
        if parts[0] == "scaling-groups" and (len(parts) < 3 or parts[2] == "scale"):
            return self._group(method, parts, body, ok, super().call(svc, method, path, body, ok) if len(parts) < 3 else self.log.append((method, path, body)))
        if parts[-1] in ("attach", "detach"):
            self.log.append((method, path, body))
            vol = self.things[parts[1]]
            vol["attached_to_server_id"], vol["status"] = (body["server"], "in-use") if parts[-1] == "attach" else (None, "available")
            return vol
        if parts[0] == "load-balancers" and method == "POST" and len(parts) == 1:
            got = super().call(svc, method, path, body, ok)
            return self.things[got["id"]].update(provisioning_status="ERROR" if body["name"] in self.sick else "ACTIVE", vip_address="10.0.0.9", vip_port_id="port-9") or got
        if method == "POST" and len(parts) == 3 or method == "PUT" and parts[0] == "queues":
            if len(parts) == 3 and parts[1] not in self.things:
                raise eng.ResourceFailure(f"{path} -> 404")
            self.log.append((method, path, body))
            if any(method == m and path.startswith(p) for m, p in self.broken):
                raise eng.ResourceFailure(f"{method} {path} -> 500 broken")
            self.n += 1
            tid = parts[1] if len(parts) == 2 else f"{parts[-1]}-{self.n}"
            self.things[tid] = {"id": tid, "name": parts[1], **body}
            return self.things[tid]
        if len(parts) == 4 or parts[-1] == "health-monitors":
            self.log.append((method, path, body))
            tid = parts[3] if len(parts) == 4 else next((t for t in self.things if t.startswith("health-monitors")), None)
            if tid not in self.things:
                if 404 in ok:
                    return None
                raise eng.ResourceFailure(f"{path} -> 404")
            if method == "DELETE":
                return self.things.pop(tid)
            if method == "PUT" and parts[2] == "recordsets" and "records" not in body:   # as dns-api
                raise eng.ResourceFailure(f"PUT {path} -> 422")
            self.things[tid].update(body or {})
            return self.things[tid]
        if method == "DELETE" and parts[0] == "shares":
            self.things[parts[1]]["status"] = "deleting"
        got = super().call(svc, method, path, body, ok)
        if method in ("PUT", "PATCH"):
            self.things[parts[1]].update(body)
        if parts[0] == "shares" and method in ("POST", "GET") and got:
            got["status"] = "available"
        if parts[0] == "leases" and method == "GET" and got:
            self.asked = getattr(self, "asked", 0) + 1
            got.update(status="starting" if self.asked == 1 else "active", held=got.get("amount", 1) - (self.asked > 5))
        if parts[0] == "containers" and method == "GET" and got:
            got.update(status="error" if got["name"] in self.sick else "stopped" if got.get("restart_policy") == "no" else "running", ip="10.0.0.7", error="no such image" if got["name"] in self.sick else None)
        return got


@pytest.fixture
def wide(cloud, monkeypatch):  # noqa: F811
    cloud.__class__ = Wide
    return cloud


def ref(name):
    return {"get_resource": name}


LB = stack(
    lb={"type": "OS::Octavia::LoadBalancer", "properties": {"name": "web", "vip_network": "n"}},
    listener={"type": "OS::Octavia::Listener", "properties": {"loadbalancer": ref("lb"), "protocol": "HTTP", "protocol_port": 80}},
    pool={"type": "OS::Octavia::Pool", "properties": {"listener": ref("listener"), "protocol_port": 8080}},
    vm=SRV,
    member={"type": "OS::Octavia::PoolMember", "properties": {"pool": ref("pool"), "address": "10.0.0.5", "weight": 2}, "depends_on": "vm"},
    check={"type": "OS::Octavia::HealthMonitor", "properties": {"pool": ref("pool"), "type": "HTTP", "url_path": "/up"}},
    fip={"type": "OS::Neutron::FloatingIPAssociation", "properties": {"floatingip_id": ref("ip"), "port_id": {"get_attr": ["lb", "vip_port_id"]}}},
    ip={"type": "OS::Neutron::FloatingIP", "properties": {"floating_network": "public"}})
def _made_by_group(self, g):
    """One server more with every look at the group."""
    if "server_limit" in g and g["active_count"] >= g["server_limit"]:
        g["problem"] = "Quota exceeded"
    elif g["active_count"] < g["desired_instances"]:
        g["active_count"] += 1


def _group(self, method, parts, body, ok, got):
    if method == "DELETE":
        return got
    g = got if len(parts) < 3 else self.things[parts[1]]
    if not g:
        return g
    if method == "POST" and len(parts) == 1:
        g.update(status="active", active_count=0, problem=None, desired_instances=body.get("desired_instances", body.get("min_instances", 1)), **({"server_limit": 1} if body["name"] in self.sick else {}))
    elif method == "PATCH":
        g.update(body)
    elif method == "POST":
        g.update(body)
    else:
        _made_by_group(self, g)
    return dict(g)


Wide._group = _group
LB["outputs"] = {"vip": {"value": {"get_attr": ["lb", "vip_address"]}}}


def test_a_load_balancer(wide):
    assert wide.create(LB) == "CREATE_COMPLETE", wide.why()
    sent = {p: b for m, p, b in wide.log if m == "POST"}
    assert sent["/load-balancers"] == {"name": "web", "vip_network_id": "n", "lb_type": "ALB"}
    [lb], [listener], [pool] = wide.left("load-balancers"), wide.left("listeners"), wide.left("pools")
    assert sent[f"/load-balancers/{lb}/listeners"]["protocol_port"] == 80 and sent[f"/listeners/{listener}/pools"]["protocol_port"] == 8080
    assert sent[f"/pools/{pool}/members"] == {"name": "web-member", "address": "10.0.0.5", "weight": 2}
    assert sent[f"/pools/{pool}/health-monitors"] == {"type": "HTTP", "url_path": "/up"}
    assert wide.s.stack_outputs(A, "web", wide.db)["outputs"] == {"vip": "10.0.0.9"}
    assert {d for d, _ in drift(wide).values()} == {"IN_SYNC"}
    made = wide.left()
    assert wide.update(changed(changed(LB, "member", weight=5), "check", url_path="/ok")) == "UPDATE_COMPLETE", wide.why()
    assert wide.left() == made and wide.things[wide.left("members")[0]]["weight"] == 5 and wide.things[wide.left("health-monitors")[0]]["url_path"] == "/ok"
    wide.log = []
    wide.delete()
    assert wide.left() == []
    gone = [p.split("/")[1::2] for m, p, b in wide.log if m == "DELETE"]
    kinds = [parts[-1] if len(parts) > 1 else parts[0] for parts in gone]
    assert kinds.index("members") < kinds.index("pools") < kinds.index("listeners") < kinds.index("load-balancers")


def test_a_load_balancer_that_fails_leaves_nothing(wide):
    wide.sick = {"web"}
    assert wide.create(LB) == "ROLLBACK_COMPLETE" and "ERROR" in wide.why() and wide.left() == []


SMALL = stack(
    zone={"type": "OS::Designate::Zone", "properties": {"name": "shop.example", "email": "a@shop.example"}},
    www={"type": "OS::Designate::RecordSet", "properties": {"zone": ref("zone"), "name": "www", "type": "A", "records": ["10.0.0.5"], "ttl": 60}},
    jobs={"type": "OS::Zaqar::Queue", "properties": {"name": "jobs", "default_ttl": 100}},
    files={"type": "OS::Swift::Container", "properties": {"name": "files"}},
    share={"type": "OS::Manila::Share", "properties": {"name": "docs", "share_network": "sn", "size": 1}},
    key={"type": "OS::Nova::KeyPair", "properties": {"name": "me", "public_key": "ssh-ed25519 AAAA"}},
    group={"type": "OS::Nova::ServerGroup", "properties": {"name": "apart", "policy": "anti-affinity"}},
    vm={"type": "OS::Nova::Server", "properties": {**SRV["properties"], "key_name": ref("key"), "server_group": ref("group"),
                                                     "scheduler_hints": {"reservation": "L1"}}},
    disk={"type": "OS::Cinder::VolumeAttachment", "properties": {"volume_id": ref("vol"), "instance_uuid": ref("vm")}}, **VOL["resources"])


def test_the_others(wide):
    assert wide.create(SMALL) == "CREATE_COMPLETE", wide.why()
    [vm], [vol], [group] = wide.left("servers"), wide.left("volumes"), wide.left("server-groups")
    assert wide.things[vm]["lease_id"] == "L1"
    assert (wide.things[vm]["key_name"], wide.things[vm]["server_group"], wide.things[vol]["attached_to_server_id"]) == ("me", group, vm)
    assert tuple(eng.SERVICES[wide.svcs[k]] for k in ("zones", "shares", "queues", "buckets")) == ("dns", "file-store", "messaging", "object-store")
    assert wide.things[wide.left("shares")[0]]["size_gb"] == 1 and {d for d, _ in drift(wide).values()} == {"IN_SYNC"}
    made = wide.left()
    assert wide.update(changed(SMALL, "www", ttl=90)) == "UPDATE_COMPLETE" and wide.things[wide.left("recordsets")[0]]["ttl"] == 90, wide.why()
    new = changed(changed(changed(changed(SMALL, "www", records=["10.0.0.6"]), "jobs", default_ttl=200), "share", size=3), "zone", ttl=900)
    assert wide.update(new) == "UPDATE_COMPLETE", wide.why()
    assert wide.left() == made and wide.things["jobs"]["default_ttl"] == 200
    assert [b for m, p, b in wide.log if p.endswith("/extend")] == [{"size_gb": 3}]
    del wide.things["jobs"]
    assert drift(wide)["jobs"][0] == "DELETED"
    wide.log = []
    wide.delete()
    assert wide.left() == []
    order = [p.strip("/").split("/")[0 if m == "DELETE" else -1] for m, p, b in wide.log if m == "DELETE" or p.endswith("detach")]
    assert order.index("detach") < order.index("servers")


def test_a_container(wide):
    web = {"type": "OS::Zun::Container", "properties": {"name": "web", "image": "nginx", "network": "n1", "memory": 256, "environment": {"A": "1"}, "command": ["sleep", "9"], "security_groups": ["sg"],
                                                          "mounts": [{"volume": "v1", "path": "/data"}]}}
    t = {**stack(web=web, job={"type": "OS::Zun::Container", "properties": {"name": "job", "image": "nginx", "network": "n1", "restart_policy": "no"}}),
         "outputs": {"ip": {"value": {"get_attr": ["web", "ip"]}}}}
    assert wide.create(t) == "CREATE_COMPLETE", wide.why()
    sent = next(b for m, p, b in wide.log if p == "/containers" and b["name"] == "web")
    assert sent == {"name": "web", "image": "nginx", "network_id": "n1", "memory_mb": 256, "env": {"A": "1"}, "command": ["sleep", "9"], "security_group_ids": ["sg"],
                    "mounts": [{"volume": "v1", "path": "/data"}]}
    assert eng.SERVICES[wide.svcs["containers"]] == "container" and wide.s.stack_outputs(A, "web", wide.db)["outputs"] == {"ip": "10.0.0.7"}
    assert {d for d, _ in drift(wide).values()} == {"IN_SYNC"}
    made = wide.left()
    wide.log = []
    new = changed(t, "web", cpu=2)
    del new["resources"]["web"]["properties"]["memory"]
    assert wide.update(new) == "UPDATE_COMPLETE" and wide.left() == made, wide.why()
    assert [(m, b) for m, p, b in wide.log if m not in ("GET", "POST")] == [("PATCH", {"cpu": 2, "memory_mb": 128})]
    assert wide.update(changed(new, "web", image="nginx:2")) == "UPDATE_COMPLETE" and wide.left() != made and len(wide.left()) == 2
    wide.delete()
    assert wide.left() == []
    wide.sick = {"web"}
    assert wide.create(t) == "ROLLBACK_COMPLETE" and "went to error: no such image" in wide.why() and wide.left() == []


ASG = stack(web={"type": "Cloudx::ScalingGroup", "properties": {"name": "web", "image": "ubuntu", "flavor": "small", "network": "app", "min_size": 2, "max_size": 6, "size": 3, "security_groups": ["sg"],
                                                                "target_cpu": 60, "zones": ["a"]}},
            day={"type": "Cloudx::ScalingGroupSchedule", "properties": {"group": ref("web"), "cron": "0 8 * * 1-5", "timezone": "Asia/Jakarta", "min_size": 4}})


def test_a_scaling_group(wide):
    assert wide.create(ASG) == "CREATE_COMPLETE", wide.why()
    sent = {p: b for m, p, b in wide.log if m == "POST"}
    [g], [day] = wide.left("scaling-groups"), wide.left("schedules")
    assert sent["/scaling-groups"] == {"name": "web", "image_id": "ubuntu", "flavor_id": "small", "network_id": "app", "min_instances": 2, "max_instances": 6, "desired_instances": 3,
                                       "security_groups": ["sg"], "target_cpu_percent": 60, "zones": ["a"]}
    assert sent[f"/scaling-groups/{g}/schedules"] == {"cron": "0 8 * * 1-5", "timezone": "Asia/Jakarta", "min_instances": 4}
    assert eng.SERVICES[wide.svcs["scaling-groups"]] == "orchestration" and wide.things[g]["active_count"] == 3   # it waited for them
    wide.things[g]["desired_instances"] = 5   # by its load: that is no difference from the template
    assert {d for d, _ in drift(wide).values()} == {"IN_SYNC"}
    wide.log = []
    new = changed(ASG, "web", image="ubuntu-new", max_size=8)
    del new["resources"]["web"]["properties"]["target_cpu"]
    assert wide.update(new) == "UPDATE_COMPLETE", wide.why()
    assert [(m, p, b) for m, p, b in wide.log if m != "GET"] == [("PATCH", f"/scaling-groups/{g}", {"image_id": "ubuntu-new", "max_instances": 8, "target_cpu_percent": None})]
    wide.log = []
    assert wide.update(changed(new, "web", size=7)) == "UPDATE_COMPLETE", wide.why()
    assert [(m, p, b) for m, p, b in wide.log if m != "GET"] == [("POST", f"/scaling-groups/{g}/scale", {"desired_instances": 7})] and wide.things[g]["active_count"] == 7
    assert wide.update(changed(changed(new, "web", size=7), "day", cron="0 9 * * *")) == "UPDATE_COMPLETE" and wide.left("schedules") != [day]
    with pytest.raises(HTTPException) as no:
        wide.update(changed(new, "web", pool="p1"))
    assert no.value.status_code == 400 and "delete its servers" in str(no.value.detail)
    wide.delete()
    assert wide.left("scaling-groups") == []


def test_a_scaling_group_that_does_not_get_its_servers(wide):
    wide.sick = {"web"}
    assert wide.create(ASG) == "ROLLBACK_COMPLETE" and "1 of 3 servers: Quota exceeded" in wide.why() and wide.left() == []


def test_a_group_without_a_cpu_target_in_a_template(wide):
    t = stack(web={"type": "Cloudx::ScalingGroup", "properties": {"image": "i", "flavor": "f", "network": "n", "max_size": 2}})
    assert wide.create(t) == "CREATE_COMPLETE", wide.why()
    assert next(b for m, p, b in wide.log if m == "POST")["target_cpu_percent"] is None


def test_a_lease_and_a_server_in_it(wide):
    end = "2030-01-02T00:00:00"
    vm = {**SRV, "properties": {**SRV["properties"], "lease_id": ref("places")}}
    t = stack(places={"type": "OS::Blazar::Lease", "properties": {"name": "places", "flavor": "small", "amount": 2, "end_date": end}}, vm=vm)
    assert wide.create(t) == "CREATE_COMPLETE", wide.why()
    sent = {p: b for m, p, b in wide.log if m == "POST"}
    assert sent["/leases"] == {"name": "places", "flavor": "small", "amount": 2, "end_at": end}
    [lease] = wide.left("leases")
    assert sent["/servers"]["lease_id"] == lease and eng.SERVICES[wide.svcs["leases"]] == "reservation" and wide.asked >= 2   # it waited for the start
    wide.asked = 9                                                    # a place less than at the start: nobody changed the lease
    assert {d for d, _ in drift(wide).values()} == {"IN_SYNC"}
    made, wide.log = wide.left(), []
    new = changed(t, "places", end_date="2030-01-03T00:00:00", on_end="delete")
    del new["resources"]["places"]["properties"]["amount"]
    assert wide.update(new) == "UPDATE_COMPLETE" and wide.left() == made, wide.why()
    assert [b for m, p, b in wide.log if m == "PATCH"] == [{"end_at": "2030-01-03T00:00:00", "on_end": "delete", "amount": 1}]
    wide.delete()
    assert wide.left() == []


def test_the_defaults_of_a_lease_are_those_of_the_service():
    from services.reservation.app.main import LeaseIn
    assert eng.KINDS["OS::Blazar::Lease"].unset == {k: LeaseIn.model_fields[k].default for k in ("amount", "on_end")}


@pytest.mark.parametrize("name,props", [("zone", {"name": "other.example"}), ("files", {"name": "other"}), ("jobs", {"name": "other"}), ("share", {"share_network": "x"}), ("share", {"size": 0.5})])
def test_what_holds_data_is_not_replaced(wide, name, props):
    wide.create(SMALL)
    made = wide.left()
    with pytest.raises(HTTPException) as e:
        wide.update(changed(SMALL, name, **props))
    assert e.value.status_code == 400 and f"'{name}'" in e.value.detail and wide.left() == made


def test_a_share_that_goes_is_there_until_the_end(wide):
    t = stack(share=SMALL["resources"]["share"])
    wide.create(t)
    wide.sick = {"vm"}
    assert wide.update(stack(vm=SRV), rollback=True) == "UPDATE_ROLLBACK_COMPLETE" and len(wide.left("shares")) == 1
    assert not [p for m, p, b in wide.log if m == "DELETE" and p.startswith("/shares")]


@pytest.mark.parametrize("t,text", [
    ({"type": "OS::Octavia::Listener", "properties": {"protocol": "HTTP", "protocol_port": 80}}, "loadbalancer"),
    ({"type": "OS::Nova::KeyPair", "properties": {"name": "me"}}, "public_key"),
    ({"type": "OS::Zaqar::Queue", "properties": {"name": "q", "color": "red"}}, "color"),
    ({"type": "OS::Barbican::Secret", "properties": {"payload": "x"}}, "unsupported type"),
])
def test_what_is_missing_or_unknown_is_said_first(wide, t, text):
    with pytest.raises(HTTPException) as e:
        wide.create(stack(x=t))
    assert e.value.status_code == 400 and text in e.value.detail and wide.log == []


def test_a_random_string_stays(wide):
    t = {**stack(pw={"type": "OS::Heat::RandomString", "properties": {"length": 20, "sequence": "digits"}}, vm=changed(stack(vm=SRV), "vm", user_data={"get_attr": ["pw", "value"]})["resources"]["vm"]),
         "outputs": {"pw": {"value": {"get_attr": ["pw", "value"]}}}}
    assert wide.create(t) == "CREATE_COMPLETE"
    pw = wide.s.stack_outputs(A, "web", wide.db)["outputs"]["pw"]
    assert len(pw) == 20 and pw.isdigit() and wide.things[wide.left("servers")[0]]["user_data"] == pw
    assert wide.update(t) == "UPDATE_COMPLETE" and wide.s.stack_outputs(A, "web", wide.db)["outputs"]["pw"] == pw
    assert pw not in json.dumps([wide.s.stack_resources(A, "web", wide.db), wide.s.stack_events(A, "web", wide.db)], default=str)
    assert drift(wide)["pw"][0] == "IN_SYNC"
    wide.delete()
    assert wide.left() == []


def test_an_id_that_is_a_path_is_refused(wide):
    assert wide.create(stack(m={"type": "OS::Octavia::Pool", "properties": {"listener": "../load-balancers/x", "protocol_port": 80}})) == "ROLLBACK_COMPLETE"
    assert wide.log == []


def test_a_property_that_is_taken_out_goes_back_to_the_default_of_the_service(wide):
    t = changed(changed(changed(LB, "pool", lb_algorithm="SOURCE_IP"), "listener", timeout_client=30), "lb", topology="SINGLE")
    assert wide.create(t) == "CREATE_COMPLETE", wide.why()
    for name, prop in (("member", "weight"), ("pool", "lb_algorithm"), ("listener", "timeout_client"), ("check", "url_path"), ("lb", "topology")):
        del t["resources"][name]["properties"][prop]
    wide.log = []
    assert wide.update(t) == "UPDATE_COMPLETE", wide.why()
    assert {p.split("/")[-2 if p.count("/") == 2 else -1 if p.endswith("monitors") else -2]: b for m, p, b in wide.log if m == "PUT"} == {
        "members": {"weight": 1}, "pools": {"lb_algorithm": "ROUND_ROBIN"}, "listeners": {"timeout_client": None}, "health-monitors": {"url_path": "/"}}


def test_every_default_is_the_one_of_the_service():
    from services.dns.app.routers.zones import ZoneIn
    from services.load_balancer.app import schemas as lb
    from services.messaging.app.schemas import QueueIn
    from services.object_store.app.schemas import BucketIn
    fields = dict(re.findall(r"    (cpu|memory_mb|restart_policy): \S+ = (\S+)", Path("services/container/app/main.py").read_text()))
    assert {k: str(v) for k, v in eng.KINDS["OS::Zun::Container"].unset.items()} == {"cpu": fields["cpu"], "memory": fields["memory_mb"], "restart_policy": fields["restart_policy"].strip('"')}
    for rtype, model in (("OS::Octavia::PoolMember", lb.MemberIn), ("OS::Octavia::Pool", lb.PoolIn), ("OS::Octavia::HealthMonitor", lb.HealthMonitorIn),
                         ("OS::Octavia::Listener", lb.ListenerIn), ("OS::Zaqar::Queue", QueueIn), ("OS::Swift::Container", BucketIn), ("OS::Designate::Zone", ZoneIn)):
        kind = eng.KINDS[rtype]
        for prop in kind.change:
            f = model.model_fields[kind.props[prop]]
            if not f.is_required():
                assert kind.unset.get(prop) == f.default, (rtype, prop)
