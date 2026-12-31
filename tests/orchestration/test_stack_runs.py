"""A run that dies with its process is gone on with by another instance."""
import json
from datetime import timedelta

import pytest
from sqlalchemy.exc import OperationalError
from fastapi import HTTPException

from tests.orchestration.test_stack_safety import SG, SRV, VOL, changed, cloud, nested, stack  # noqa: F401
from tests.orchestration.test_stacks import A, Req, stk  # noqa: F401

NET = {"type": "OS::Neutron::Net"}


class Died(BaseException):
    """The process is gone: nothing of the run goes on, no handler sees it."""


@pytest.fixture
def lab(cloud, monkeypatch):  # noqa: F811
    s = cloud.s
    cloud.trusts, cloud.asked, cloud.headers = {}, [], {"Authorization": "Bearer x"}

    def auth(method, path, **kw):
        cloud.asked.append((method, path))
        if cloud.trusts is None:
            raise s.requests.ConnectionError("auth-api is away")
        if method == "POST" and path == "/internal/trusts":
            cloud.trusts[f"t{len(cloud.trusts) + 1}"] = kw["headers"]["Authorization"]
            return {"id": f"t{len(cloud.trusts)}"}
        tid = path.split("/")[3]
        if method == "DELETE":
            cloud.trusts.pop(tid, None)
            return {}
        if tid not in cloud.trusts:
            raise s.Refused("trust revoked")
        return {"token": f"new-{tid}"}
    monkeypatch.setattr(s, "_auth", auth)
    made = []
    monkeypatch.setattr(s.eng, "Api", lambda authorization: made.append(authorization) or cloud)
    cloud.tokens = made
    real, run = cloud.call, s._run

    def die(method, path, after=True):
        """The process dies at this call: after the other service did it, or before."""
        def call(svc, m, p, *a, **k):
            if m == method and p.startswith(path):
                monkeypatch.setattr(cloud, "call", real)
                if after:
                    real(svc, m, p, *a, **k)
                raise Died
            return real(svc, m, p, *a, **k)
        monkeypatch.setattr(cloud, "call", call)

    def dying(fn):
        try:
            run(fn)
        except Died:
            pass
    monkeypatch.setattr(s, "_run", dying)
    cloud.die = die

    def later(seconds=None):
        """The look of another instance, some time after that."""
        cloud.db.query(s.Stack).update({"updated_at": s.now() - timedelta(seconds=seconds or s.SILENT + 1)})
        cloud.db.commit()
        n = s.recover_stuck_stacks(cloud.db)
        cloud.db.expire_all()
        return n
    cloud.later = later
    return cloud


def test_a_creation_goes_on(lab):
    lab.die("GET", "/servers/")     # the server exists, its state is not known yet
    assert lab.create(stack(net=NET, vm={**SRV, "depends_on": "net"})) == "CREATE_IN_PROGRESS"
    assert lab.left() == ["networks-1", "servers-2"]
    assert lab.later() == 1 and lab.status() == "CREATE_COMPLETE"
    assert lab.left() == ["networks-1", "servers-3"]      # the half one was made again, the network was kept
    assert lab.tokens[-1] == "Bearer new-t1" and lab.trusts == {}
    assert "continued" in " ".join(e["resource_status_reason"] or "" for e in lab.s.stack_events(A, "web", lab.db)["events"])


def test_an_update_goes_on_with_the_template_that_was_asked_for(lab):
    old = stack(**VOL["resources"], sg=SG)
    lab.create(old)
    lab.die("POST", "/security-groups/")
    new = changed(changed(old, "sg", rules=[{"protocol": "udp"}]), "vol", size=9)
    new["resources"]["net"] = NET
    lab.update(new)
    assert lab.later() == 1 and lab.status() == "UPDATE_COMPLETE"
    assert lab.left("networks") and [b["protocol"] for m, p, b in lab.log if p.endswith("/rules") and m == "POST"][-1] == "udp"
    assert json.loads(lab.db.query(lab.s.Stack).one().template) == new


def test_a_deletion_goes_on(lab):
    lab.create(stack(net=NET, vm={**SRV, "depends_on": "net"}))
    lab.die("DELETE", "/servers/")
    lab.delete()
    assert lab.later() == 1 and lab.left() == []
    with pytest.raises(HTTPException):
        lab.status()


def test_a_rollback_goes_on_as_a_rollback(lab):
    lab.sick = {"vm"}
    lab.die("DELETE", "/servers/", after=False)
    lab.create(stack(net=NET, vm={**SRV, "depends_on": "net"}))
    lab.sick = set()
    assert lab.later() == 1 and lab.status() == "ROLLBACK_COMPLETE" and lab.left() == []
    assert "ERROR" in lab.why()


def test_a_nested_stack_that_was_half_made_leaves_nothing(lab):
    lab.die("GET", "/servers/")
    lab.create(nested(net=NET, vm={**SRV, "depends_on": "net"}))
    assert lab.later() == 1 and lab.status() == "CREATE_COMPLETE"
    assert len(lab.left("servers")) == 1 and len(lab.left("networks")) == 1
    lab.delete()
    assert lab.left() == [] and lab.db.query(lab.s.Stack).count() == 0


def test_a_resize_that_was_done_is_not_asked_for_again(lab):
    lab.create(stack(vm=SRV))
    lab.die("GET", "/servers/")
    lab.things["servers-1"]["flavor"] = "tiny"
    real = lab.things["servers-1"]
    lab.update(changed(stack(vm=SRV), "vm", flavor="big"))
    real["flavor"] = "big"
    asked = len([1 for m, p, b in lab.log if p.endswith("/resize")])
    assert lab.later() == 1 and lab.status() == "UPDATE_COMPLETE"
    assert len([1 for m, p, b in lab.log if p.endswith("/resize")]) == asked


def test_after_three_attempts_it_ends(lab):
    lab.create(stack(vm=SRV))
    for n in range(3):
        lab.die("DELETE", "/servers/")
        lab.things.setdefault("servers-1", {"id": "servers-1", "status": "ACTIVE"})
        lab.delete() if n == 0 else lab.later()
    assert lab.status() == "DELETE_IN_PROGRESS"
    lab.later()
    assert lab.status() == "DELETE_FAILED" and "3" in lab.why() and lab.trusts == {}


def test_without_a_trust_it_ends_as_before(lab):
    lab.trusts = None      # auth-api was away, or older than this
    lab.die("GET", "/servers/")
    lab.create(stack(vm=SRV))
    lab.trusts = {}
    lab.later()
    assert lab.status() == "CREATE_FAILED"
    lab.delete()
    assert lab.left() == []


def test_a_user_who_lost_the_right_ends_it(lab):
    lab.die("GET", "/servers/")
    lab.create(stack(vm=SRV))
    lab.trusts.clear()
    lab.later()
    assert lab.status() == "CREATE_FAILED" and "trust revoked" in lab.why()


def test_auth_api_away_at_the_takeover_is_tried_again(lab):
    lab.die("GET", "/servers/")
    lab.create(stack(vm=SRV))
    keep, lab.trusts = lab.trusts, None
    lab.later()
    assert lab.status() == "CREATE_IN_PROGRESS"
    lab.trusts = keep
    lab.later()
    assert lab.status() == "CREATE_COMPLETE"


def test_an_instance_that_was_only_slow_stops(lab, monkeypatch):
    s, real = lab.s, lab.call

    def call(svc, method, path, *a, **k):
        if method == "GET" and path.startswith("/servers/") and not lab.asked_twice:
            lab.asked_twice = True
            with s.SessionLocal() as db:      # another instance has taken it meanwhile
                db.query(s.Stack).update({"run_id": "another"})
                db.commit()
        return real(svc, method, path, *a, **k)
    lab.asked_twice = False
    monkeypatch.setattr(lab, "call", call)
    assert lab.create(stack(vm=SRV, net={**NET, "depends_on": "vm"})) == "CREATE_IN_PROGRESS"
    row = lab.db.query(s.StackResource).one()
    assert (row.name, row.status) == ("vm", "CREATE_IN_PROGRESS") and lab.trusts      # the trust belongs to the other now


def test_a_run_can_be_cancelled(lab, monkeypatch):
    s, real = lab.s, lab.call

    def call(svc, method, path, *a, **k):
        if method == "GET" and path.startswith("/servers/") and not lab.cancelled:
            lab.cancelled = True
            with s.SessionLocal() as db:
                s.stack_action(A, "web", Req(), db, {"cancel": None})
        return real(svc, method, path, *a, **k)
    lab.cancelled = False
    monkeypatch.setattr(lab, "call", call)
    assert lab.create(stack(vm=SRV, net={**NET, "depends_on": "vm"})) == "ROLLBACK_COMPLETE"
    assert "cancel" in lab.why() and lab.left() == []
    with pytest.raises(HTTPException) as e:
        s.stack_action(A, "web", Req(), lab.db, {"cancel": None})
    assert e.value.status_code == 409


def test_a_stopping_instance_hands_over_at_once(lab):
    s = lab.s
    lab.die("GET", "/servers/")
    lab.create(stack(vm=SRV))
    s.RUNNING.add(lab.db.query(s.Stack).one().run_id)
    s.stop_runs(wait=0)
    try:
        assert s.recover_stuck_stacks(lab.db) == 1
    finally:
        s.STOPPING.clear()
    lab.db.expire_all()
    assert lab.status() in ("CREATE_IN_PROGRESS", "CREATE_COMPLETE")


def test_a_volume_that_grew_is_not_extended_again(lab):
    lab.create(VOL)
    lab.die("POST", "/volumes/")
    lab.update(changed(VOL, "vol", size=9))
    assert lab.later() == 1 and lab.status() == "UPDATE_COMPLETE"
    assert len([1 for m, p, b in lab.log if p.endswith("/extend")]) == 1


def test_taking_back_goes_on_too(lab):
    old = stack(net={**NET, "properties": {"mtu": 1500}})
    lab.create(old)
    lab.sick = {"vm"}
    lab.die("DELETE", "/servers/")
    lab.update({"resources": {"net": {**NET, "properties": {"mtu": 1400}}, "vm": {**SRV, "depends_on": "net"}}}, rollback=True)
    assert lab.status() == "UPDATE_ROLLBACK_IN_PROGRESS"
    assert lab.later() == 1 and lab.status() == "UPDATE_ROLLBACK_COMPLETE" and "ERROR" in lab.why()
    [net] = lab.left()
    assert lab.things[net]["mtu"] == 1500


def test_a_database_that_is_away_does_not_end_a_run(lab, monkeypatch):
    real, todo = lab.call, [OperationalError("select 1", {}, Exception("the database system is shutting down"))]

    def call(svc, m, p, *a, **k):
        if m == "GET" and "/servers/" in p and todo:
            raise todo.pop()
        return real(svc, m, p, *a, **k)
    monkeypatch.setattr(lab, "call", call)
    assert lab.create(stack(net=NET, vm={**SRV, "depends_on": "net"})) == "CREATE_IN_PROGRESS"
    assert lab.later() == 1 and lab.status() == "CREATE_COMPLETE"
