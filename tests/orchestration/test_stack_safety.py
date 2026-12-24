"""What a stack made is never forgotten, and an update never throws data away unasked."""
import json
import threading
from datetime import timedelta

import pytest
from fastapi import HTTPException
from sqlalchemy import event

from services.orchestration.app import engine as eng
from tests.orchestration.test_stacks import A, B, Req, _patch_api


class Cloud:
    """The other services, with what exists in them. `broken`: (method, path prefix) that is refused; `sick`: names of servers
    and volumes that end in ERROR."""

    def __init__(self):
        self.things, self.n, self.broken, self.sick, self.log = {}, 0, set(), set(), []

    def call(self, svc, method, path, body=None, ok=(200, 201, 202, 204)):
        self.log.append((method, path, body))
        if any(method == m and path.startswith(p) for m, p in self.broken):
            raise eng.ResourceFailure(f"{method} {path} -> 500 broken")
        parts = path.strip("/").split("/")
        if method == "POST" and len(parts) == 1:
            self.n += 1
            tid = f"{parts[0]}-{self.n}"
            state = {"servers": "ACTIVE", "volumes": "available"}.get(parts[0], "ACTIVE")
            body = {("size" if k == "size_gb" and parts[0] == "volumes" else k): v for k, v in body.items()}   # as block-store answers
            self.things[tid] = {"id": tid, **body, "status": "ERROR" if body.get("name") in self.sick else state}
            return self.things[tid]
        tid = parts[1]
        if tid not in self.things:
            if 404 in ok:
                return None
            raise eng.ResourceFailure(f"{method} {path} -> 404")
        if path.endswith("/resize"):
            self.things[tid]["flavor"] = body["flavor"]
        if path.endswith("/extend"):
            assert body["new_size"] > self.things[tid]["size"]
            self.things[tid]["size"] = body["new_size"]
        if method == "DELETE" and len(parts) == 2:
            del self.things[tid]
        return self.things.get(tid, {})

    def left(self, kind=""):
        return sorted(t for t in self.things if t.startswith(kind))


@pytest.fixture
def cloud(stk, monkeypatch):
    m, s = stk
    event.listen(m.engine, "connect", lambda con, _: con.execute("PRAGMA foreign_keys=ON"))   # as PostgreSQL does
    m.engine.dispose()
    monkeypatch.setattr(eng, "POLL", 0)
    c = Cloud()
    _patch_api(monkeypatch, s, c)
    with m.SessionLocal() as db:
        c.db, c.s = db, s

        def status(ref="web"):
            db.expire_all()
            return s.show_stack(A, ref, db)["stack"]["stack_status"]
        c.status = status
        c.create = lambda t, name="web", **k: (s.create_stack(A, s.StackIn(name=name, template=t, **k), Req(), db), status(name))[1]
        c.update = lambda t, name="web", **k: (s.update_stack(A, name, s.StackUpdate(template=t, **{"rollback": False, **k}), Req(), db), status(name))[1]
        c.delete = lambda name="web": s.delete_stack(A, name, Req(), db)
        c.why = lambda ref="web": (db.expire_all(), s.show_stack(A, ref, db)["stack"]["stack_status_reason"])[1]
        yield c


VOL = {"resources": {"vol": {"type": "OS::Cinder::Volume", "properties": {"name": "data", "size": 5}}}}
SRV = {"type": "OS::Nova::Server", "properties": {"name": "vm", "image": "cirros", "flavor": "tiny", "network": "n"}}


def stack(**resources):
    return {"resources": resources}


def changed(t, resource, **props):
    t = json.loads(json.dumps(t))
    t["resources"][resource].setdefault("properties", {}).update(props)
    return t


# ---- data ----

@pytest.mark.parametrize("props", [{"name": "other"}, {"size": 3}, {"image": "ubuntu"}])
def test_an_update_does_not_replace_a_volume(cloud, props):
    cloud.create(VOL)
    with pytest.raises(HTTPException) as e:
        cloud.update(changed(VOL, "vol", **props))
    assert e.value.status_code == 400 and "'vol'" in e.value.detail and "data" in e.value.detail
    assert cloud.left() == ["volumes-1"] and cloud.status() == "CREATE_COMPLETE"


def test_a_volume_still_grows(cloud):
    cloud.create(VOL)
    assert cloud.update(changed(VOL, "vol", size=9)) == "UPDATE_COMPLETE" and cloud.left() == ["volumes-1"]


def test_a_size_may_be_text(cloud):
    cloud.create(VOL)
    assert cloud.update(changed(VOL, "vol", size="5")) == "UPDATE_COMPLETE" and cloud.update(changed(VOL, "vol", size="7")) == "UPDATE_COMPLETE"
    assert [b for m, p, b in cloud.log if p.endswith("/extend")] == [{"new_size": 7}] and cloud.left() == ["volumes-1"]


def test_a_new_name_does_not_replace_a_server(cloud):
    cloud.create(stack(vm=SRV))
    with pytest.raises(HTTPException) as e:
        cloud.update(changed(stack(vm=SRV), "vm", name="other"))
    assert e.value.status_code == 400 and cloud.left() == ["servers-1"]


def test_a_server_is_not_replaced_because_its_network_is(cloud):
    t = stack(net={"type": "OS::Neutron::Net"}, vm=changed(stack(vm=SRV), "vm", network={"get_resource": "net"})["resources"]["vm"])
    cloud.create(t)
    with pytest.raises(HTTPException) as e:
        cloud.update(changed(t, "net", mtu=1400))
    assert e.value.status_code == 400 and "'net'" in e.value.detail and "'vm'" in e.value.detail
    assert cloud.left() == ["networks-1", "servers-2"]


# ---- nothing is forgotten ----

def test_a_server_that_ends_in_error_is_removed_by_the_rollback(cloud):
    cloud.sick = {"vm"}
    assert cloud.create(stack(vm=SRV)) == "ROLLBACK_COMPLETE" and cloud.left() == []


def test_without_a_rollback_it_is_removed_with_the_stack(cloud):
    cloud.sick = {"vm"}
    assert cloud.create(stack(vm=SRV), disable_rollback=True) == "CREATE_FAILED" and cloud.left() == ["servers-1"]
    cloud.delete()
    assert cloud.left() == []


def test_a_router_without_its_gateway_is_removed_too(cloud):
    cloud.create(stack(r={"type": "OS::Neutron::Router", "properties": {"external_gateway_info": {"network": "ext"}}}))
    assert cloud.left() == ["routers-1"]
    cloud.broken = {("POST", "/routers/")}
    assert cloud.create(stack(r={"type": "OS::Neutron::Router", "properties": {"external_gateway_info": {"network": "ext"}}}), name="two") == "ROLLBACK_COMPLETE"
    assert cloud.left() == ["routers-1"]


def test_a_group_of_which_one_server_fails(cloud):
    cloud.sick = {"g-2"}
    g = {"type": "Cloudx::AutoScalingGroup", "properties": {"name": "g", "size": 3, "image": "i", "flavor": "f", "network": "n"}}
    assert cloud.create(stack(g=g)) == "ROLLBACK_COMPLETE" and cloud.left() == []


def test_a_group_that_grew_only_in_part_keeps_its_servers(cloud):
    g = stack(g={"type": "Cloudx::AutoScalingGroup", "properties": {"name": "g", "size": 1, "image": "i", "flavor": "f", "network": "n"}})
    cloud.create(g)
    cloud.sick = {"g-2"}
    assert cloud.update(changed(g, "g", size=3)) == "UPDATE_FAILED"
    cloud.delete()
    assert cloud.left() == []


def test_a_rollback_that_did_not_work_says_so_and_the_rest_goes_with_the_stack(cloud):
    cloud.broken = {("DELETE", "/networks"), ("POST", "/subnets")}
    t = stack(net={"type": "OS::Neutron::Net"}, sub={"type": "OS::Neutron::Subnet", "properties": {"network": {"get_resource": "net"}, "cidr": "10.0.0.0/24"}})
    assert cloud.create(t) == "ROLLBACK_FAILED" and cloud.left() == ["networks-1"]
    cloud.broken = set()
    cloud.delete()
    assert cloud.left() == []


def test_what_a_failed_update_made_goes_with_the_stack(cloud):
    cloud.create(VOL)
    cloud.sick = {"vm"}
    assert cloud.update(stack(**VOL["resources"], net={"type": "OS::Neutron::Net"}, vm=changed(stack(vm=SRV), "vm", network={"get_resource": "net"})["resources"]["vm"])) == "UPDATE_FAILED"
    assert len(cloud.left()) == 3
    cloud.delete()
    assert cloud.left() == []


def test_the_next_update_starts_from_what_is_there(cloud):
    cloud.create(VOL)
    cloud.sick = {"vm"}
    t = stack(**VOL["resources"], net={"type": "OS::Neutron::Net"}, vm=changed(stack(vm=SRV), "vm", network={"get_resource": "net"})["resources"]["vm"])
    cloud.update(t)
    cloud.sick = set()
    assert cloud.update(t) == "UPDATE_COMPLETE"
    assert len(cloud.left("servers")) == 1 and len(cloud.left("networks")) == 1 and cloud.left("volumes") == ["volumes-1"]
    assert cloud.update(VOL) == "UPDATE_COMPLETE" and cloud.left() == ["volumes-1"]


def test_going_back_after_a_failed_update_removes_what_it_made(cloud):
    cloud.create(VOL)
    cloud.sick = {"vm"}
    cloud.update(stack(**VOL["resources"], net={"type": "OS::Neutron::Net"}, vm=SRV))
    assert cloud.update(VOL) == "UPDATE_COMPLETE" and cloud.left() == ["volumes-1"]


def test_a_server_whose_resize_failed_is_still_the_same_server(cloud):
    cloud.create(stack(vm=SRV))
    cloud.broken = {("POST", "/servers/servers-1/resize")}
    assert cloud.update(changed(stack(vm=SRV), "vm", flavor="big")) == "UPDATE_FAILED"
    cloud.broken = set()
    assert cloud.update(changed(stack(vm=SRV), "vm", flavor="big")) == "UPDATE_COMPLETE" and cloud.left() == ["servers-1"]


def nested(**inner):
    return stack(child={"type": "OS::Heat::Stack", "properties": {"template": {"resources": inner}}})


def test_a_nested_stack_that_cannot_be_deleted_fails_the_delete(cloud):
    cloud.create(nested(net={"type": "OS::Neutron::Net"}))
    cloud.broken = {("DELETE", "/networks")}
    cloud.delete()
    assert cloud.status() == "DELETE_FAILED" and "networks" in cloud.why()
    cloud.broken = set()
    cloud.delete()
    assert cloud.left() == []


def test_a_failed_update_of_a_nested_stack_is_not_forgotten(cloud):
    cloud.create(nested(net={"type": "OS::Neutron::Net"}))
    cloud.sick = {"vm"}
    assert cloud.update(nested(net={"type": "OS::Neutron::Net"}, vm=SRV)) == "UPDATE_FAILED"
    cloud.delete()
    assert cloud.left() == []


def test_a_stack_with_a_resource_that_was_never_made_can_be_deleted(cloud):
    cloud.broken = {("POST", "/servers")}
    assert cloud.create(stack(vm=SRV), disable_rollback=True) == "CREATE_FAILED"
    cloud.delete()
    with pytest.raises(HTTPException):
        cloud.status()


# ---- updates use what they refer to ----

def test_an_update_in_place_gets_real_ids(cloud):
    g = {"type": "Cloudx::AutoScalingGroup", "properties": {"name": "g", "size": 1, "image": "i", "flavor": "f", "network": {"get_resource": "net"}}}
    t = stack(net={"type": "OS::Neutron::Net"}, g=g)
    cloud.create(t)
    assert cloud.update(changed(t, "g", size=2)) == "UPDATE_COMPLETE"
    assert [cloud.things[s]["network"] for s in cloud.left("servers")] == ["networks-1", "networks-1"]


def test_an_address_follows_a_server_that_was_replaced(cloud):
    t = stack(vm=SRV, ip={"type": "OS::Neutron::FloatingIP", "properties": {"floating_network": "ext"}},
              link={"type": "OS::Neutron::FloatingIPAssociation", "properties": {"floatingip_id": {"get_resource": "ip"}, "server_id": {"get_resource": "vm"}}})
    cloud.create(t)
    assert cloud.update(changed(t, "vm", image="ubuntu")) == "UPDATE_COMPLETE"
    [new] = cloud.left("servers")
    assert [b for m, p, b in cloud.log if p.endswith("/associate")][-1] == {"server": new}


def test_a_subnet_is_made_again_with_its_network(cloud):
    t = stack(net={"type": "OS::Neutron::Net"}, sub={"type": "OS::Neutron::Subnet", "properties": {"network": {"get_resource": "net"}, "cidr": "10.0.0.0/24"}})
    cloud.create(t)
    assert cloud.update(changed(t, "net", mtu=1400)) == "UPDATE_COMPLETE"
    [net], [sub] = cloud.left("networks"), cloud.left("subnets")
    assert cloud.things[sub]["network"] == net and net != "networks-1"


# ---- a stack always ends ----

def test_a_job_that_breaks_leaves_a_failed_stack(cloud, monkeypatch):
    monkeypatch.setattr(eng, "outputs", lambda *a: 1 / 0)
    assert cloud.create(VOL) == "CREATE_FAILED" and "division" in cloud.why()


@pytest.mark.parametrize("value", [{"get_attr": "vol"}, {"get_attr": []}, {"get_attr": ["vol"]}, {"get_resource": ["vol"]}, {"get_param": ["x"]}])
def test_a_reference_that_is_none_is_refused(cloud, value):
    with pytest.raises(HTTPException) as e:
        cloud.create({**VOL, "outputs": {"x": {"value": value}}})
    assert e.value.status_code == 400


def test_depends_on_may_be_one_name():
    t = eng.load("resources: {abc: {type: OS::Neutron::Net}, b: {type: OS::Neutron::Net, depends_on: abc}}")
    assert eng.order(t) == ["abc", "b"]


@pytest.mark.parametrize("bad", ["resources: {a: {type: OS::Neutron::Net, properties: [1]}}", "resources: {a: {type: OS::Neutron::Net, depends_on: 5}}",
                                 "{resources: {a: {type: OS::Neutron::Net}}, parameters: [1]}", "{resources: {a: {type: OS::Neutron::Net}}, outputs: [1]}"])
def test_a_template_of_the_wrong_shape_is_refused(bad):
    with pytest.raises(eng.TemplateError):
        eng.order(eng.load(bad))


def test_a_restart_leaves_alone_what_another_instance_works_on(cloud):
    s, db = cloud.s, cloud.db
    cloud.create(VOL)
    row = db.query(s.Stack).one()
    row.status = "UPDATE_IN_PROGRESS"
    db.commit()
    assert s.recover_stuck_stacks(db) == 0
    row.updated_at = s.now() - timedelta(minutes=5)
    db.commit()
    assert s.recover_stuck_stacks(db) == 1 and cloud.status() == "UPDATE_FAILED"


def test_a_long_job_shows_that_it_is_alive(cloud, monkeypatch):
    s, db = cloud.s, cloud.db
    cloud.create(VOL)
    row = db.query(s.Stack).one()
    row.status, row.updated_at, row.run_id = "UPDATE_IN_PROGRESS", s.now() - timedelta(minutes=5), "r1"
    db.commit()
    monkeypatch.setattr(s, "ALIVE", 0.01)
    beat = threading.Event()
    real = s._touch
    monkeypatch.setattr(s, "_touch", lambda run_id: (real(run_id), beat.set()))
    with s._alive("r1"):
        assert beat.wait(5)
    db.expire_all()
    assert s.recover_stuck_stacks(db) == 0


# ---- whose stack ----

def test_a_name_means_the_stack_of_ones_own_project(cloud):
    s, db = cloud.s, cloud.db
    cloud.create(VOL)
    s.create_stack(B, s.StackIn(name="web", template=VOL), Req(), db)
    assert s.show_stack(A, "web", db)["stack"]["project_id"] == "p1"
    assert s.show_stack(B, "web", db)["stack"]["project_id"] == "p2"
    adm = {"project_id": "p1", "role": "admin"}
    assert s.show_stack(adm, "web", db)["stack"]["project_id"] == "p1"
    with pytest.raises(HTTPException) as e:
        s.delete_stack({"project_id": "p9", "role": "admin"}, "web", Req(), db)
    assert e.value.status_code == 409 and "id" in e.value.detail


# ---- size ----

def test_a_template_that_explodes_is_refused():
    lines = ["a0: &a0 [x, x, x, x, x, x, x, x, x]"] + [f"a{i}: &a{i} [{', '.join([f'*a{i - 1}'] * 9)}]" for i in range(1, 9)]
    with pytest.raises(eng.TemplateError, match="too large"):
        eng.load("\n".join([*lines, "resources: {a: {type: OS::Neutron::Net}}"]))


def test_a_template_that_contains_itself_is_refused():
    with pytest.raises(eng.TemplateError):
        eng.load("resources: {a: {type: OS::Neutron::Net, properties: &p {name: *p}}}")


def test_a_very_long_template_is_refused():
    with pytest.raises(eng.TemplateError, match="too large"):
        eng.load("resources: {a: {type: OS::Neutron::Net}}\n#" + "x" * 600_000)


# ---- scaling groups ----

@pytest.mark.parametrize("limits", [{"min_instances": 5, "max_instances": 2}, {"min_instances": -1}, {"max_instances": 0}])
def test_a_group_needs_limits_that_make_sense(stk, limits):
    from pydantic import ValidationError
    m, _ = stk
    with pytest.raises(ValidationError):
        m.ScalingGroupIn(name="g", image_id="i", flavor_id="f", network_id="n", **limits)


def test_a_change_of_one_limit_is_checked_against_the_other(stk):
    m, _ = stk
    with m.SessionLocal() as db:
        g = m.create_scaling_group(A, m.ScalingGroupIn(name="g", image_id="i", flavor_id="f", network_id="n", min_instances=2, max_instances=4), db)
        with pytest.raises(HTTPException) as e:
            m.update_scaling_group(A, g.id, m.ScalingGroupUpdate(max_instances=1), db)
        assert e.value.status_code == 400
        db.rollback()
        assert db.get(m.ScalingGroup, g.id).max_instances == 4


def test_a_manual_scale_out_with_an_image_that_is_gone(stk, monkeypatch):
    m, _ = stk

    class Gone:
        def __init__(self, *a):
            pass

        def call(self, svc, method, path, body=None, ok=()):
            if 404 in ok:
                return None
            raise eng.ResourceFailure("POST /servers -> 404 Image not found")
    monkeypatch.setattr(eng, "Api", Gone)
    with m.SessionLocal() as db:
        g = m.create_scaling_group(A, m.ScalingGroupIn(name="g", image_id="i", flavor_id="f", network_id="n"), db)
        with pytest.raises(HTTPException) as e:
            m.manual_scale_out(A, g.id, db, Req())
        assert e.value.status_code == 502 and "Image not found" in e.value.detail


# ---- after a failed update ----

SG = {"type": "OS::Neutron::SecurityGroup", "properties": {"name": "sg", "rules": [{"protocol": "tcp", "port_range_min": 22, "port_range_max": 22}]}}


def test_going_back_undoes_what_a_failed_update_changed(cloud):
    old = stack(vm=SRV, net={"type": "OS::Neutron::Net", "properties": {"mtu": 1500}})
    cloud.create(old)
    new = changed(changed(old, "vm", flavor="big"), "net", mtu=1400)
    new["resources"]["zz"] = {"type": "OS::Nova::Server", "properties": {**SRV["properties"], "name": "sick"}, "depends_on": ["vm", "net"]}
    cloud.sick = {"sick"}
    assert cloud.update(new) == "UPDATE_FAILED"
    assert cloud.update(old) == "UPDATE_COMPLETE"
    assert [b["flavor"] for m, p, b in cloud.log if p.endswith("/resize")] == ["big", "tiny"]
    [net] = cloud.left("networks")
    assert cloud.things[net]["mtu"] == 1500


def test_going_back_after_half_a_change(cloud):
    old = stack(sg=SG)
    cloud.create(old)
    cloud.broken = {("POST", "/security-groups/")}
    assert cloud.update(changed(old, "sg", rules=[{"protocol": "udp"}])) == "UPDATE_FAILED"
    cloud.broken, cloud.log = set(), []
    assert cloud.update(old) == "UPDATE_COMPLETE"
    assert [b["protocol"] for m, p, b in cloud.log if p.endswith("/rules") and m == "POST"] == ["tcp"]


def test_the_same_template_again_changes_nothing(cloud):
    t = stack(net={"type": "OS::Neutron::Net"}, sub={"type": "OS::Neutron::Subnet", "properties": {"network": {"get_resource": "net"}, "cidr": "10.0.0.0/24"}},
              sg=SG, vm=changed(stack(vm=SRV), "vm", network={"get_resource": "net"}, user_data={"str_replace": {"template": "ip $ip", "params": {"$ip": {"get_attr": ["sub", "gateway_ip"]}}}})["resources"]["vm"])
    cloud.create(t)
    cloud.log = []
    assert cloud.update(t) == "UPDATE_COMPLETE" and cloud.log == []


def test_a_row_of_an_older_release_with_placeholders(cloud):
    t = stack(net={"type": "OS::Neutron::Net"}, g={"type": "Cloudx::AutoScalingGroup", "properties": {"name": "g", "size": 1, "image": "i", "flavor": "f", "network": {"get_resource": "net"}}})
    cloud.create(t)
    row = cloud.db.query(cloud.s.StackResource).filter_by(name="g").one()
    row.properties = json.dumps({**json.loads(row.properties), "network": "<net>"})
    cloud.db.commit()
    cloud.log = []
    assert cloud.update(t) == "UPDATE_COMPLETE" and cloud.log == []


def test_a_nested_stack_goes_back_too(cloud):
    old = nested(net={"type": "OS::Neutron::Net"})
    cloud.create(old)
    cloud.sick = {"vm"}
    assert cloud.update(nested(net={"type": "OS::Neutron::Net"}, net2={"type": "OS::Neutron::Net"}, vm={**SRV, "depends_on": "net2"})) == "UPDATE_FAILED"
    assert cloud.update(old) == "UPDATE_COMPLETE" and cloud.left() == ["networks-1"]


def test_the_ids_of_a_big_group_fit_in_their_column(cloud, monkeypatch):
    monkeypatch.setattr(cloud, "n", 10 ** 35)   # ids as long as a uuid
    g = stack(g={"type": "Cloudx::AutoScalingGroup", "properties": {"name": "g", "size": 5, "image": "i", "flavor": "f", "network": "n"}})
    assert cloud.create(g) == "CREATE_COMPLETE"
    width = cloud.s.StackResource.__table__.c.physical_id.type.length
    assert all(len(r.physical_id) <= width for r in cloud.db.query(cloud.s.StackResource))
    assert cloud.update(changed(g, "g", size=6)) == "UPDATE_COMPLETE" and len(cloud.left()) == 6
    cloud.delete()
    assert cloud.left() == []


def test_a_write_that_fails_does_not_break_the_rest_of_the_run(cloud, monkeypatch):
    real, n = cloud.s._recorder, []

    def recorder(db, sid, *run):
        rec = real(db, sid, *run)

        def record(name, rtype, status, *a, **k):
            if status == "CREATE_COMPLETE" and not n:
                n.append(1)
                db.add(cloud.s.StackEvent(stack_id=None, status="x"))   # what the database refuses
            return rec(name, rtype, status, *a, **k)
        return record
    monkeypatch.setattr(cloud.s, "_recorder", recorder)
    assert cloud.create(stack(net={"type": "OS::Neutron::Net"})) == "ROLLBACK_COMPLETE" and cloud.left() == []


def test_a_long_reason_of_a_nested_stack_fits(cloud, monkeypatch):
    real = cloud.call

    def call(svc, method, path, *a, **k):
        if path == "/servers":
            raise eng.ResourceFailure("x" * 400)
        return real(svc, method, path, *a, **k)
    monkeypatch.setattr(cloud, "call", call)
    seen = []
    event.listen(cloud.s.Stack, "before_update", lambda m, c, s: seen.append(len(s.status_reason or "")))
    assert cloud.create(nested(vm=SRV)) == "ROLLBACK_COMPLETE" and 0 < max(seen) <= 255
