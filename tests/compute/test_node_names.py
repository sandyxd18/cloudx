"""The names of the nodes are for admins and services. Members see the availability zones, without their nodes."""
import pytest
from fastapi.testclient import TestClient
from shared.auth_middleware import require_auth

from tests.stack import fresh_service

ADMIN_ONLY = ("/os-services", "/os-aggregates", "/os-aggregates/ssd", "/servers/x/migration-candidates")


@pytest.fixture
def compute(monkeypatch, tmp_path):
    monkeypatch.setenv("INTERNAL_TOKEN", "service-token")
    svc = fresh_service("compute", monkeypatch, tmp_path)
    svc.who = {"sub": "u", "role": "member", "project_id": "p1", "domain_admin": True}
    svc.app.dependency_overrides[require_auth] = lambda: svc.who
    with svc.db.SessionLocal() as db:
        db.add(svc.models.Aggregate(id="a1", name="ssd", availability_zone="zone-a"))
        db.add(svc.models.AggregateHost(aggregate_id="a1", host="node-1"))
        db.commit()
    svc.client = TestClient(svc.app)
    return svc


@pytest.mark.parametrize("path", ADMIN_ONLY)
def test_a_member_and_a_domain_admin_do_not_see_the_nodes(compute, path):
    r = compute.client.get(path)
    assert r.status_code == 403 and "node-1" not in r.text


@pytest.mark.parametrize("path", ADMIN_ONLY[:3])
def test_admins_and_services_do(compute, path):
    assert compute.client.get(path, headers={"X-Internal-Token": "service-token"}).status_code == 200
    compute.who["role"] = "admin"
    assert compute.client.get(path).status_code == 200


def test_a_member_sees_the_zones_without_their_nodes(compute):
    def zones():
        return compute.client.get("/os-availability-zone").json()["availabilityZoneInfo"]

    assert zones() == [{"zoneName": "zone-a", "zoneState": {"available": True}, "hosts": None}]
    compute.who["role"] = "admin"
    assert zones()[0]["hosts"] == ["node-1"]
