"""OpenStack-API-Version: placement X.Y is read; what exists is limited by version (docs/superpowers/specs/2026-12-21-m3-part7-placement-design.md)."""
import importlib

import pytest
from fastapi.testclient import TestClient

from shared.auth_middleware import require_auth, require_internal

INVENTORY = {"total": 4, "reserved": 0, "min_unit": 1, "max_unit": 4, "step_size": 1, "allocation_ratio": 1.0}


def h(value):
    return {"OpenStack-API-Version": value}


@pytest.fixture
def placement(monkeypatch, tmp_path, pfile):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'placement.sqlite'}")
    import services.placement.app.main as main

    main = importlib.reload(main)
    main.Base.metadata.create_all(bind=main.engine)
    who = {"sub": "u", "role": "admin", "project_id": "p1", "domain_admin": False}
    main.app.dependency_overrides[require_auth] = lambda: who
    main.app.dependency_overrides[require_internal] = lambda: None
    with main.SessionLocal() as db:
        db.add(main.ResourceProvider(uuid="rp-1", name="node-1"))
        db.add(main.Inventory(resource_provider_id="rp-1", resource_class="VCPU", **INVENTORY))
        db.commit()
    return main


@pytest.fixture
def client(placement):
    return TestClient(placement.app, raise_server_exceptions=False)


def test_without_the_header_the_request_gets_the_latest_version(client):
    r = client.get("/resource_providers")

    assert r.status_code == 200
    assert r.headers["OpenStack-API-Version"] == "placement 1.36"


@pytest.mark.parametrize("value, used", [
    ("placement latest", "1.36"),
    ("placement 1.5", "1.5"),
    ("placement 1.0", "1.0"),
    ("placement 1.36", "1.36"),
    ("compute 2.1, placement 1.7", "1.7"),
    ("placement 1.7, compute 2.1", "1.7"),
    ("compute 2.1", "1.36"),
])
def test_the_answer_names_the_version_that_was_used(client, value, used):
    r = client.get("/", headers=h(value))

    assert r.status_code == 200
    assert r.headers["OpenStack-API-Version"] == f"placement {used}"
    assert "OpenStack-API-Version" in r.headers["Vary"]


@pytest.mark.parametrize("value", ["placement 1.37", "placement 0.9", "placement 2.0", "placement 1.100"])
def test_a_version_outside_the_range_is_406(client, value):
    r = client.get("/resource_providers", headers=h(value))

    assert r.status_code == 406
    body = r.json()
    assert "1.0" in body["detail"] and "1.36" in body["detail"]
    assert body["errors"][0]["status"] == 406


@pytest.mark.parametrize("value", ["placement", "placement abc", "placement 1", "placement 1.x", "placement 1.05",
                                   "placement 1.5.1", "placement -1.5", "placement Latest", "placement 1.5 extra"])
def test_a_malformed_header_is_400(client, value):
    r = client.get("/resource_providers", headers=h(value))

    assert r.status_code == 400
    assert r.json()["errors"][0]["status"] == 400


def test_the_check_runs_before_the_route_so_an_unknown_route_also_gets_it(client):
    assert client.get("/nowhere", headers=h("placement 9.9")).status_code == 406


# route -> minimum version (the table of the design)
ROUTES = [
    ("GET", "/resource_providers/rp-1/aggregates", None, "1.1"),
    ("PUT", "/resource_providers/rp-1/aggregates", {"aggregates": []}, "1.1"),
    ("GET", "/resource_classes", None, "1.2"),
    ("GET", "/resource_classes/VCPU", None, "1.2"),
    ("PUT", "/resource_classes/CUSTOM_X", None, "1.2"),
    ("DELETE", "/resource_classes/CUSTOM_GONE", None, "1.2"),
    ("GET", "/traits", None, "1.6"),
    ("GET", "/resource_providers/rp-1/traits", None, "1.6"),
    ("PUT", "/resource_providers/rp-1/traits", {"traits": ["HW_X"]}, "1.6"),
    ("GET", "/usages", None, "1.9"),
    ("GET", "/allocation_candidates?resources=VCPU:1", None, "1.10"),
    ("POST", "/allocations", {"consumer_uuid": "vm-1", "project_id": "p1",
                              "allocations": {"rp-1": {"resources": {"VCPU": 1}}}}, "1.13"),
    ("POST", "/reshaper", {"inventories": {}, "allocations": {}}, "1.30"),
]


def _older(version):
    major, minor = version.split(".")
    return f"placement {major}.{int(minor) - 1}"


@pytest.mark.parametrize("method, path, body, minimum", ROUTES)
def test_a_route_is_missing_below_its_minimum_and_there_at_it(client, method, path, body, minimum):
    below = client.request(method, path, json=body, headers=h(_older(minimum)))
    at = client.request(method, path, json=body, headers=h(f"placement {minimum}"))

    assert below.status_code == 404, (path, below.text)
    assert at.status_code != 404 or "resource class" in at.text, (path, at.status_code, at.text)


def test_routes_of_cloudx_are_not_versioned(client):
    for path in ("/compute_nodes", "/resource_providers", "/resource_providers/rp-1/inventories",
                 "/resource_providers/rp-1/usages", "/allocations/vm-1"):
        r = client.get(path, headers=h("placement 1.0"))
        assert r.status_code == 200, (path, r.status_code, r.text)


def test_the_internal_routes_ignore_the_header_for_gating(client):
    r = client.put("/internal/resource_providers/node-1/inventories", json={"inventories": {"VCPU": INVENTORY}},
                   headers=h("placement 1.0"))
    assert r.status_code == 200, r.text


def test_candidate_parameters_are_refused_below_their_version(client):
    base = "/allocation_candidates?resources=VCPU:1"
    assert client.get(base + "&limit=5", headers=h("placement 1.15")).status_code == 400
    assert client.get(base + "&limit=5", headers=h("placement 1.16")).status_code == 200
    assert client.get(base + "&required=HW_X", headers=h("placement 1.16")).status_code == 400
    assert client.get(base + "&required=HW_X", headers=h("placement 1.17")).status_code == 200
    assert client.get(base + "&forbidden=HW_X", headers=h("placement 1.21")).status_code == 400
    assert client.get(base + "&forbidden=HW_X", headers=h("placement 1.22")).status_code == 200
    # no parameter, no complaint
    assert client.get(base, headers=h("placement 1.10")).status_code == 200


def test_a_refused_parameter_names_the_version_it_needs(client):
    r = client.get("/allocation_candidates?resources=VCPU:1&forbidden=HW_X", headers=h("placement 1.10"))

    assert r.status_code == 400
    assert "forbidden" in r.json()["detail"] and "1.22" in r.json()["detail"]


def test_in_tree_and_the_parent_field_need_1_14(client):
    client.post("/resource_providers", json={"name": "child", "parent_provider_id": "rp-1"}, headers=h("placement 1.14"))

    refused = client.get("/resource_providers?in_tree=rp-1", headers=h("placement 1.13"))
    assert refused.status_code == 400 and "1.14" in refused.json()["detail"]
    tree = client.get("/resource_providers?in_tree=rp-1", headers=h("placement 1.14"))
    assert tree.status_code == 200 and len(tree.json()["resource_providers"]) == 2

    old = client.get("/resource_providers", headers=h("placement 1.13")).json()["resource_providers"]
    new = client.get("/resource_providers", headers=h("placement 1.14")).json()["resource_providers"]
    assert all("parent_provider_id" not in rp for rp in old)
    assert all("parent_provider_id" in rp for rp in new)
    one = client.get("/resource_providers/rp-1", headers=h("placement 1.13")).json()
    assert "parent_provider_id" not in one


def test_a_provider_cannot_be_created_with_a_parent_below_1_14(client):
    r = client.post("/resource_providers", json={"name": "child", "parent_provider_id": "rp-1"}, headers=h("placement 1.13"))

    assert r.status_code == 400 and "1.14" in r.json()["detail"]
    ok = client.post("/resource_providers", json={"name": "plain"}, headers=h("placement 1.13"))
    assert ok.status_code == 201 and "parent_provider_id" not in ok.json()


def test_putting_a_resource_class_is_201_then_204_from_1_7(client):
    first = client.put("/resource_classes/CUSTOM_A", headers=h("placement 1.7"))
    again = client.put("/resource_classes/CUSTOM_A", headers=h("placement 1.7"))
    assert first.status_code == 201
    assert again.status_code == 204 and again.content == b""

    # below 1.7 it stays 201 (the answer of before)
    old_first = client.put("/resource_classes/CUSTOM_B", headers=h("placement 1.6"))
    old_again = client.put("/resource_classes/CUSTOM_B", headers=h("placement 1.6"))
    assert old_first.status_code == 201 and old_again.status_code == 201
    assert old_again.json()["created"] is False


def test_without_the_header_a_resource_class_put_is_204_for_an_existing_one(client):
    client.put("/resource_classes/CUSTOM_C")

    assert client.put("/resource_classes/CUSTOM_C").status_code == 204
