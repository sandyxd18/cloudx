"""Every route of placement is gated by the central policy: admin (or a service with the internal token) by default,
and a member only reads the usages of the own project (docs/superpowers/specs/2026-12-21-m3-part7-placement-design.md)."""
import importlib

import pytest
from fastapi.testclient import TestClient

from shared.auth_middleware import require_auth, require_internal
from tests.gates import assert_gated, route_actions

NEW = {
    ("GET", "/resource_providers"): "placement:resource-provider:list",
    ("GET", "/resource_providers/{rp_uuid}"): "placement:resource-provider:show",
    ("GET", "/resource_providers/{rp_uuid}/usages"): "placement:resource-provider:show",
    ("GET", "/resource_providers/{rp_uuid}/heartbeat"): "placement:resource-provider:show",
    ("POST", "/resource_providers/{rp_uuid}/heartbeat"): "placement:resource-provider:heartbeat",
    ("GET", "/compute_nodes"): "placement:compute-node:list",
    ("GET", "/resource_providers/{rp_uuid}/inventories"): "placement:inventory:list",
    ("GET", "/traits"): "placement:trait:list",
    ("GET", "/resource_providers/{rp_uuid}/traits"): "placement:trait:list",
    ("PUT", "/resource_providers/{rp_uuid}/traits"): "placement:trait:set",
    ("GET", "/resource_providers/{rp_uuid}/aggregates"): "placement:aggregate:list",
    ("PUT", "/resource_providers/{rp_uuid}/aggregates"): "placement:aggregate:set",
    ("GET", "/resource_classes"): "placement:resource-class:list",
    ("GET", "/resource_classes/{name}"): "placement:resource-class:list",
    ("PUT", "/resource_classes/{name}"): "placement:resource-class:set",
    ("DELETE", "/resource_classes/{name}"): "placement:resource-class:delete",
    ("GET", "/allocations/{consumer_uuid}"): "placement:allocation:list",
    ("GET", "/allocation_candidates"): "placement:allocation-candidate:list",
    ("POST", "/scheduler/select_destination"): "placement:scheduler:select",
    ("POST", "/reshaper"): "placement:reshaper:reshape",
    ("GET", "/usages"): "placement:usage:list",
}
ADMIN_ONLY = [(m, p, a) for (m, p), a in NEW.items() if a != "placement:usage:list"]


@pytest.fixture
def placement(monkeypatch, tmp_path, pfile):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'placement.sqlite'}")
    import services.placement.app.main as main

    main = importlib.reload(main)
    main.Base.metadata.create_all(bind=main.engine)
    who = {"sub": "u", "role": "admin", "project_id": "p1", "domain_admin": False}
    main.app.dependency_overrides[require_auth] = lambda: who
    main.app.dependency_overrides[require_internal] = lambda: None
    main.who = who
    with main.SessionLocal() as db:
        db.add(main.ResourceProvider(uuid="rp-1", name="node-1"))
        db.add(main.Allocation(consumer_uuid="vm-1", project_id="p1", resource_provider_id="rp-1", resource_class="VCPU", used=2))
        db.add(main.Allocation(consumer_uuid="vm-2", project_id="p2", resource_provider_id="rp-1", resource_class="VCPU", used=4))
        db.commit()
    return main


def member(placement, project="p1"):
    placement.who.clear()
    placement.who.update(sub="m", role="member", project_id=project, domain_admin=False)


def test_each_route_has_its_action(placement):
    found = {key: action for key, action in route_actions(placement.app).items() if key in NEW}

    assert found == NEW


def test_no_public_route_is_left_without_a_gate(placement):
    gated = set(route_actions(placement.app))
    open_ones = []
    for route in placement.app.routes:
        for method in getattr(route, "methods", None) or ():
            path = route.path
            if method in ("HEAD", "OPTIONS") or path.startswith("/internal") or path in ("/health", "/healthcheck", "/", "/metrics", "/openapi.json", "/docs", "/redoc", "/docs/oauth2-redirect"):
                continue
            if (method, path) not in gated:
                open_ones.append((method, path))
    assert open_ones == []


def test_member_domain_admin_and_reader_are_refused_and_admin_is_not(placement):
    assert_gated(placement.app, placement.who, ADMIN_ONLY)


def test_a_member_cannot_read_the_allocations_of_another_project(placement):
    member(placement, "p2")
    client = TestClient(placement.app, raise_server_exceptions=False)

    r = client.get("/allocations/vm-1")

    assert r.status_code == 403
    assert r.json() == {"detail": "Policy does not allow placement:allocation:list"}


def test_a_member_reads_the_usage_of_the_own_project_only(placement):
    member(placement)
    client = TestClient(placement.app, raise_server_exceptions=False)

    own = client.get("/usages")
    assert own.status_code == 200 and own.json()["usages"]["VCPU"] == 2 and own.json()["project_id"] == "p1"
    same = client.get("/usages?project_id=p1")
    assert same.status_code == 200 and same.json()["project_id"] == "p1"
    other = client.get("/usages?project_id=p2")
    assert other.status_code == 403
    assert other.json() == {"detail": "admin role required"}


def test_an_admin_reads_the_usage_of_any_project(placement):
    client = TestClient(placement.app, raise_server_exceptions=False)

    assert client.get("/usages?project_id=p2").json()["usages"]["VCPU"] == 4
    assert client.get("/usages").json()["project_id"] == "p1"


def test_a_reader_of_the_project_may_read_its_usage(placement):
    placement.who.update(role="reader")
    client = TestClient(placement.app, raise_server_exceptions=False)

    assert client.get("/usages").status_code == 200


def test_the_usage_rule_can_be_closed_by_the_file(placement, pfile):
    member(placement)
    pfile.write('"placement:usage:list": "role:admin"\n')
    client = TestClient(placement.app, raise_server_exceptions=False)

    r = client.get("/usages")

    assert r.status_code == 403
    assert r.json() == {"detail": "Policy does not allow placement:usage:list"}


def test_the_file_can_open_a_read_route_to_members(placement, pfile):
    member(placement)
    client = TestClient(placement.app, raise_server_exceptions=False)
    assert client.get("/resource_providers").status_code == 403

    pfile.write('"placement:resource-provider:list": "@"\n')

    assert client.get("/resource_providers").status_code == 200


@pytest.fixture
def service_client(monkeypatch, tmp_path):
    """No override of require_auth: the real checks run, with INTERNAL_TOKEN set."""
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'placement.sqlite'}")
    monkeypatch.setenv("INTERNAL_TOKEN", "service-token")
    import services.placement.app.main as main

    main = importlib.reload(main)
    main.Base.metadata.create_all(bind=main.engine)
    return TestClient(main.app, raise_server_exceptions=False)


@pytest.mark.parametrize("path", ["/compute_nodes", "/resource_providers", "/traits", "/allocations/vm-1"])
def test_a_service_with_the_internal_token_is_let_in(service_client, path):
    r = service_client.get(path, headers={"X-Internal-Token": "service-token"})

    assert r.status_code == 200, r.text


def test_a_wrong_internal_token_or_none_is_a_401(service_client):
    assert service_client.get("/compute_nodes", headers={"X-Internal-Token": "nope"}).status_code == 401
    assert service_client.get("/compute_nodes").status_code == 401
