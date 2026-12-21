"""POST /servers/{ref}/trigger-crash-dump sends the guest an NMI; the server's status does not change."""
import pytest
from tests.compute import test_server_group_ownership as base
from tests.compute.test_server_group_ownership import ADMIN, OTHER, OWNER

env = base.env
URL = "/servers/srv1/trigger-crash-dump"


def add(env, status="ACTIVE", **extra):
    with env.svc.SessionLocal() as db:
        db.add(env.svc.Server(id="srv1", name="vm1", project_id="p1", image_id="img1", root_volume_id="vol1", flavor="small",
                              network_id="net1", port_id="port1", host="node-1", status=status, **extra))
        db.commit()


def status(env):
    with env.svc.SessionLocal() as db:
        return db.get(env.svc.Server, "srv1").status


@pytest.mark.parametrize("state", ["ACTIVE", "PAUSED", "RESCUE"])
def test_a_running_guest_gets_it_and_keeps_its_status(env, state):
    add(env, state)
    env.as_(OWNER)

    r = env.client.post(URL)

    assert r.status_code == 202, r.text
    assert r.json()["status"] == status(env) == state
    assert env.seen["casts"] == ["trigger_crash_dump"]


def test_it_is_in_the_action_log(env):
    add(env)
    env.as_(OWNER)
    env.client.post(URL)

    actions = env.client.get("/servers/srv1/os-instance-actions").json()["instanceActions"]

    assert [a["action"] for a in actions] == ["trigger-crash-dump"]


@pytest.mark.parametrize("state", ["SHUTOFF", "SUSPENDED", "BUILD", "ERROR", "MIGRATING", "SHELVED_OFFLOADED"])
def test_a_server_that_runs_no_guest_is_a_409(env, state):
    add(env, state)
    env.as_(OWNER)

    r = env.client.post(URL)

    assert r.status_code == 409 and state in r.json()["detail"]
    assert env.seen["casts"] == []


def test_a_locked_server_refuses_a_member_but_not_an_admin(env):
    add(env, locked=True)
    env.as_(OWNER)
    assert env.client.post(URL).status_code == 409
    env.as_(ADMIN)
    assert env.client.post(URL).status_code == 202


def test_a_server_of_another_project_is_not_found(env):
    add(env)
    env.as_(OTHER)

    assert env.client.post(URL).status_code == 404
    assert env.seen["casts"] == []
