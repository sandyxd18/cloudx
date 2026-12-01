"""RBAC policies on QoS policies, subnet pools and address scopes: share one with a project, or with all of them, without the
`shared` flag."""
import pytest
from fastapi.testclient import TestClient

KINDS = {  # object_type -> (list path, key of the list, how to create one)
    "qos_policy": ("/qos/policies", "policies"),
    "subnetpool": ("/subnetpools", "subnet_pools"),
    "address_scope": ("/address-scopes", "address_scopes"),
}


@pytest.fixture
def api(networking, monkeypatch):
    from shared.auth_middleware import require_auth

    who = {"project_id": "proj-1", "role": "member"}
    networking.app.dependency_overrides[require_auth] = lambda: who
    monkeypatch.setattr(networking.ovn_cli, "ovn", lambda *a, **k: "")
    monkeypatch.setattr(networking.events, "_rpc", type("Rpc", (), {"publish_event": lambda *a, **k: None})())
    networking.who = who
    networking.client = TestClient(networking.app)
    with networking.db.SessionLocal() as db:
        m = networking.models
        db.add_all([m.Network(id="net-2", name="net-of-2", project_id="proj-2"),
                    m.Subnet(id="sub-2", name="sub-2", network_id="net-2", cidr="192.168.0.0/24", gateway="192.168.0.1", ip_version=4, project_id="proj-2"),
                    m.Network(id="net-1", name="net-of-1", project_id="proj-1"),
                    m.SecurityGroup(id="sg-default", name="default")])
        db.commit()
    return networking


def as_project(api, project, role="member"):
    api.who.update(project_id=project, role=role)


def make(api, kind, name="thing"):
    """One object of `kind` owned by the current project."""
    body = {"qos_policy": {"name": name}, "subnetpool": {"name": name, "prefixes": ["10.0.0.0/16"]},
            "address_scope": {"name": name, "ip_version": 4}}[kind]
    r = api.client.post(KINDS[kind][0], json=body)
    assert r.status_code == 201, r.text
    return r.json()


def grant(api, kind, obj, target="proj-2", action="access_as_shared"):
    return api.client.post("/rbac-policies", json={"object_type": kind, "object_id": obj["id"], "action": action, "target_project": target})


def sees(api, kind, obj):
    return api.client.get(f"{KINDS[kind][0]}/{obj['id']}").status_code == 200


def listed(api, kind):
    path, key = KINDS[kind]
    return [i["id"] for i in api.client.get(path).json()[key]]


# ── who sees what ───────────────────────────────────────────────────────────────

@pytest.mark.parametrize("kind", KINDS)
def test_an_object_is_private_until_it_is_shared_with_a_project(kind, api):
    obj = make(api, kind)
    as_project(api, "proj-2")
    assert not sees(api, kind, obj) and listed(api, kind) == []

    as_project(api, "proj-1")
    r = grant(api, kind, obj)
    assert r.status_code == 201, r.text
    assert (r.json()["object_type"], r.json()["object_id"], r.json()["target_project"]) == (kind, obj["id"], "proj-2")

    as_project(api, "proj-2")
    assert sees(api, kind, obj) and listed(api, kind) == [obj["id"]]
    as_project(api, "proj-3")
    assert not sees(api, kind, obj)


@pytest.mark.parametrize("kind", KINDS)
def test_a_star_entry_shares_the_object_with_every_project(kind, api):
    obj = make(api, kind)
    grant(api, kind, obj, target="*")

    for project in ("proj-2", "proj-3"):
        as_project(api, project)
        assert sees(api, kind, obj)


@pytest.mark.parametrize("kind", KINDS)
def test_removing_the_entry_hides_the_object_again(kind, api):
    obj = make(api, kind)
    entry = grant(api, kind, obj).json()

    assert api.client.delete(f"/rbac-policies/{entry['id']}").status_code == 204

    as_project(api, "proj-2")
    assert not sees(api, kind, obj)


# ── making the entries ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("kind", KINDS)
def test_only_the_owner_or_an_admin_shares_an_object(kind, api):
    obj = make(api, kind)
    grant(api, kind, obj, target="proj-2")
    as_project(api, "proj-2")

    r = grant(api, kind, obj, target="proj-3")

    assert r.status_code == 403
    as_project(api, "proj-9", role="admin")
    assert grant(api, kind, obj, target="proj-3").status_code == 201


@pytest.mark.parametrize("kind", KINDS)
def test_access_as_external_is_for_networks_only(kind, api):
    obj = make(api, kind)

    r = grant(api, kind, obj, action="access_as_external")

    assert r.status_code == 400 and "network" in r.json()["detail"]


@pytest.mark.parametrize("kind", KINDS)
def test_the_same_entry_twice_is_409_and_an_unknown_object_is_404(kind, api):
    obj = make(api, kind)
    assert grant(api, kind, obj).status_code == 201

    assert grant(api, kind, obj).status_code == 409
    assert grant(api, kind, {"id": "nope"}).status_code == 404


def test_an_entry_for_a_policy_does_not_share_a_pool_with_the_same_id(api):
    policy = make(api, "qos_policy")
    pool = make(api, "subnetpool")
    grant(api, "qos_policy", policy)

    as_project(api, "proj-2")
    assert sees(api, "qos_policy", policy) and not sees(api, "subnetpool", pool)


# ── what the target project can do with it ──────────────────────────────────────

def test_the_target_project_attaches_a_shared_policy_to_a_port_but_cannot_change_it(api):
    policy = make(api, "qos_policy", "gold")
    grant(api, "qos_policy", policy)
    as_project(api, "proj-2")

    port = api.client.post("/ports", json={"name": "p", "network": "net-of-2", "qos_policy_id": policy["id"]})
    assert port.status_code in (200, 201), port.text

    assert api.client.post(f"/qos/policies/{policy['id']}/bandwidth_limit_rules", json={"max_kbps": 10}).status_code == 403


def test_the_target_project_takes_a_subnet_from_a_shared_pool_and_puts_a_pool_in_a_shared_scope(api):
    scope = make(api, "address_scope")
    pool = make(api, "subnetpool")
    grant(api, "address_scope", scope)
    grant(api, "subnetpool", pool)
    as_project(api, "proj-2")

    sub = api.client.post("/subnets", json={"name": "s", "network": "net-of-2", "subnetpool_id": pool["id"]})
    mine = api.client.post("/subnetpools", json={"name": "mine", "prefixes": ["172.16.0.0/16"], "address_scope_id": scope["id"]})

    assert sub.status_code == 201, sub.text
    assert mine.status_code == 201, mine.text


def test_a_project_that_only_sees_a_pool_cannot_delete_it(api):
    pool = make(api, "subnetpool")
    grant(api, "subnetpool", pool, target="*")
    as_project(api, "proj-2")

    assert api.client.delete(f"/subnetpools/{pool['id']}").status_code == 403  # deleting a pool is an admin action
    as_project(api, "proj-9", role="admin")
    assert api.client.delete(f"/subnetpools/{pool['id']}").status_code == 204


# ── taking the access away ──────────────────────────────────────────────────────

def test_an_entry_stays_while_the_project_still_uses_the_policy(api):
    policy = make(api, "qos_policy", "gold")
    entry = grant(api, "qos_policy", policy).json()
    as_project(api, "proj-2")
    api.client.post("/ports", json={"name": "p", "network": "net-of-2", "qos_policy_id": policy["id"]})
    as_project(api, "proj-1")

    r = api.client.delete(f"/rbac-policies/{entry['id']}")

    assert r.status_code == 409 and "proj-2" in r.json()["detail"]
    as_project(api, "proj-2")
    api.client.patch("/ports/p", json={"qos_policy_id": None})
    as_project(api, "proj-1")
    assert api.client.delete(f"/rbac-policies/{entry['id']}").status_code == 204


def test_an_entry_stays_while_the_project_has_a_subnet_from_the_pool(api):
    pool = make(api, "subnetpool")
    entry = grant(api, "subnetpool", pool).json()
    as_project(api, "proj-2")
    api.client.post("/subnets", json={"name": "s", "network": "net-of-2", "subnetpool_id": pool["id"]})
    as_project(api, "proj-1")

    assert api.client.delete(f"/rbac-policies/{entry['id']}").status_code == 409


def test_an_entry_stays_while_the_project_has_a_pool_in_the_scope(api):
    scope = make(api, "address_scope")
    entry = grant(api, "address_scope", scope).json()
    as_project(api, "proj-2")
    api.client.post("/subnetpools", json={"name": "mine", "prefixes": ["172.16.0.0/16"], "address_scope_id": scope["id"]})
    as_project(api, "proj-1")

    assert api.client.delete(f"/rbac-policies/{entry['id']}").status_code == 409


def test_a_star_entry_is_kept_while_any_other_project_uses_the_object(api):
    policy = make(api, "qos_policy", "gold")
    entry = grant(api, "qos_policy", policy, target="*").json()
    as_project(api, "proj-3")
    with api.db.SessionLocal() as db:
        db.add(api.models.Network(id="net-3", name="net-of-3", project_id="proj-3"))
        db.commit()
    api.client.post("/ports", json={"name": "p3", "network": "net-of-3", "qos_policy_id": policy["id"]})
    as_project(api, "proj-1")

    assert api.client.delete(f"/rbac-policies/{entry['id']}").status_code == 409


def test_moving_an_entry_to_another_project_is_checked_like_removing_it(api):
    policy = make(api, "qos_policy", "gold")
    entry = grant(api, "qos_policy", policy).json()
    as_project(api, "proj-2")
    api.client.post("/ports", json={"name": "p", "network": "net-of-2", "qos_policy_id": policy["id"]})
    as_project(api, "proj-1")

    assert api.client.put(f"/rbac-policies/{entry['id']}", json={"target_project": "proj-3"}).status_code == 409


def test_deleting_the_object_removes_its_entries(api):
    policy = make(api, "qos_policy", "gold")
    pool = make(api, "subnetpool")
    scope = make(api, "address_scope")
    for kind, obj in (("qos_policy", policy), ("subnetpool", pool), ("address_scope", scope)):
        grant(api, kind, obj)

    as_project(api, "proj-9", role="admin")
    assert api.client.delete(f"/qos/policies/{policy['id']}").status_code == 204
    assert api.client.delete(f"/subnetpools/{pool['id']}").status_code == 204
    assert api.client.delete(f"/address-scopes/{scope['id']}").status_code == 204

    assert api.client.get("/rbac-policies").json()["rbac_policies"] == []
