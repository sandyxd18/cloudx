"""Server names are unique per project, not cloud-wide, and a server named by name is looked up the M2 way: the caller's
own project first, then the projects it may see; two candidates left is a 409 that asks for the id.

A server is booted with a keypair of the caller's own (see test_keypair_owner): another user's key is not found."""
import pytest
from tests.compute import test_server_group_ownership as base
from tests.compute.test_server_group_ownership import ADMIN, DOMAIN_ADMIN, INTERNAL, OTHER, OWNER

env = base.env

TEAMMATE = {**OWNER, "sub": "u-mate"}
PUB_A = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGtleWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFh a@x"
PUB_B = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGtleWJiYmJiYmJiYmJiYmJiYmJiYmJiYmJiYmJiYmJi b@x"


def create(env, who, name="vm1", **extra):
    env.as_(who)
    return env.client.post("/servers", json={"name": name, "flavor": "small", "network": "net1", "boot_volume": "vol1",
                                             **extra})


def test_two_projects_may_use_one_name(env):
    assert create(env, OWNER).status_code == 201
    assert create(env, OTHER).status_code == 201


def test_one_project_may_not_use_a_name_twice(env):
    assert create(env, OWNER).status_code == 201

    r = create(env, TEAMMATE)

    assert r.status_code == 409 and r.json()["detail"] == "server 'vm1' already exists"


def test_a_name_used_in_another_project_is_not_revealed(env):
    create(env, OTHER)

    assert create(env, OWNER).status_code == 201   # no 409 that would tell p1 about p2's server


@pytest.mark.parametrize("who", [OWNER, OTHER], ids=["p1", "p2"])
def test_each_project_finds_its_own_server_by_name(env, who):
    ids = {w["project_id"]: create(env, w).json()["id"] for w in (OWNER, OTHER)}
    env.as_(who)

    r = env.client.get("/servers/vm1")

    assert r.status_code == 200 and r.json()["id"] == ids[who["project_id"]]


@pytest.mark.parametrize("who", [ADMIN, INTERNAL], ids=["admin", "internal"])
def test_an_ambiguous_name_is_a_409_for_who_sees_both(env, who):
    ids = [create(env, w).json()["id"] for w in (OWNER, OTHER)]
    env.as_(who)

    r = env.client.get("/servers/vm1")

    assert r.status_code == 409 and r.json()["detail"] == "several servers are named 'vm1'; use the id"
    assert env.client.get(f"/servers/{ids[1]}").status_code == 200


def test_an_admin_finds_its_own_projects_server_first(env):
    create(env, OWNER)
    mine = create(env, ADMIN).json()["id"]
    env.as_(ADMIN)

    assert env.client.get("/servers/vm1").json()["id"] == mine


def test_a_domain_admin_finds_the_one_in_its_domain(env):
    ids = {w["project_id"]: create(env, w).json()["id"] for w in (OWNER, OTHER)}
    env.as_(DOMAIN_ADMIN)

    assert env.client.get("/servers/vm1").json()["id"] == ids["p1"]


def test_an_action_by_name_reaches_the_callers_server(env):
    ids = {w["project_id"]: create(env, w).json()["id"] for w in (OWNER, OTHER)}
    env.as_(OTHER)

    r = env.client.post("/servers/vm1/lock")

    assert r.status_code == 200, r.text
    with env.svc.SessionLocal() as db:
        assert db.get(env.svc.Server, ids["p2"]).locked and not db.get(env.svc.Server, ids["p1"]).locked


def test_a_deleted_servers_name_is_free_again_in_its_project(env):
    sid = create(env, OWNER).json()["id"]
    with env.svc.SessionLocal() as db:
        db.get(env.svc.Server, sid).status = "DELETED"
        db.commit()

    assert create(env, OWNER).status_code == 201


def import_key(env, who, key):
    env.as_(who)
    assert env.client.post("/keypairs/import", json={"name": "deploy", "public_key": key}).status_code == 201


def test_a_server_gets_the_callers_own_key_of_that_name(env):
    import_key(env, OWNER, PUB_A)
    import_key(env, TEAMMATE, PUB_B)

    r = create(env, TEAMMATE, key_name="deploy")

    assert r.status_code == 201, r.text
    with env.svc.SessionLocal() as db:
        assert db.get(env.svc.Server, r.json()["id"]).public_key_snapshot == PUB_B


@pytest.mark.parametrize("who", [TEAMMATE, OTHER], ids=["same_project", "other_project"])
def test_another_users_key_cannot_be_used(env, who):
    import_key(env, OWNER, PUB_A)
    kid = None
    env.as_(OWNER)
    kid = env.client.get("/keypairs/deploy").json()["id"]

    for ref in ("deploy", kid):
        r = create(env, who, key_name=ref)
        assert r.status_code == 404 and r.json()["detail"] == f"keypair '{ref}' not found"


def test_a_server_with_a_key_that_is_no_key_pair(env):
    """A scaling group brings the key of its template: it has no key pairs, and `key_name` is only the label."""
    server = create(env, OWNER, key_name="laptop", public_key=f" {PUB_A}\n")
    assert server.status_code == 201
    with env.svc.SessionLocal() as db:
        s = db.get(env.svc.Server, server.json()["id"])
        assert (s.keypair_name, s.public_key_snapshot) == ("laptop", PUB_A)
        assert not db.query(env.svc.Keypair).count()   # none was made


@pytest.mark.parametrize("given", [{"public_key": PUB_A}, {"public_key": "AAAA", "key_name": "k"}, {"public_key": f"{PUB_A}\n{PUB_B}", "key_name": "k"}, {"public_key": "", "key_name": "k"}])
def test_a_key_that_is_none(env, given):
    assert create(env, OWNER, **given).status_code == 422
