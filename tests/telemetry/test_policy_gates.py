"""The routes of telemetry are gated by the central policy; those of the collectors are not."""
import pytest
from fastapi.testclient import TestClient

from shared.auth_middleware import require_auth
from tests.gates import assert_gated, route_actions
from tests.stack import fresh_service

EXPECTED = {
    ("POST", "/telemetry/metrics"): "telemetry:metric:create",
    ("POST", "/telemetry/alarms/evaluate"): "telemetry:alarm:evaluate",
}
READ = {("GET", f"/telemetry/{p}"): "telemetry:metric:list" for p in ("metric-types", "samples", "metrics", "stats", "series", "rollups", "instances/{instance_id}/stats")}
MEMBERS = {
    ("POST", "/telemetry/alarms"): "telemetry:alarm:create",
    ("GET", "/telemetry/alarms"): "telemetry:alarm:list",
    ("GET", "/telemetry/alarms/{alarm_id}"): "telemetry:alarm:show",
    ("GET", "/telemetry/alarms/{alarm_id}/history"): "telemetry:alarm:show",
    ("GET", "/telemetry/alarms/{alarm_id}/deliveries"): "telemetry:alarm:show",
    ("PATCH", "/telemetry/alarms/{alarm_id}"): "telemetry:alarm:update",
    ("DELETE", "/telemetry/alarms/{alarm_id}"): "telemetry:alarm:delete",
}
ROUTES = [(method, path, action) for (method, path), action in EXPECTED.items()]
METRIC = {"instance_id": "i1", "project_id": "p1", "metric_type": "cpu_percent", "value": 1.0}
BATCH = [METRIC]
INTERNAL = {"X-Internal-Token": "service-token"}


@pytest.fixture
def telemetry(monkeypatch, tmp_path, pfile):
    monkeypatch.setenv("REVOCATION_CHECK", "false")
    monkeypatch.setenv("INTERNAL_TOKEN", "service-token")
    m = fresh_service("telemetry", monkeypatch, tmp_path).main
    m.client = TestClient(m.app, raise_server_exceptions=False)
    who = {"sub": "u", "role": "admin", "project_id": "p1", "domain_admin": False}
    m.app.dependency_overrides[require_auth] = lambda: who
    m.who = who
    yield m
    m.app.dependency_overrides.pop(require_auth, None)


def test_each_gated_route_has_its_action(telemetry):
    found = {key: action for key, action in route_actions(telemetry.app).items() if action.startswith("telemetry:")}

    assert found == EXPECTED | READ | MEMBERS
    assert not [path for (_, path) in found if path.endswith(("/batch", "/cleanup"))]


def test_member_domain_admin_and_reader_are_refused_and_admin_is_not(telemetry):
    assert_gated(telemetry.app, telemetry.who, ROUTES)


def test_admin_runs_the_gated_routes_without_a_server_error(telemetry):
    created = telemetry.client.post("/telemetry/metrics", json=METRIC)
    assert created.status_code == 201, created.text
    evaluated = telemetry.client.post("/telemetry/alarms/evaluate")
    assert evaluated.status_code == 200, evaluated.text
    assert evaluated.json() == {"changed": 0}


def test_a_policy_file_can_close_alarm_evaluate_for_admins(telemetry, pfile):
    pfile.write('"telemetry:alarm:evaluate": "!"\n')

    r = telemetry.client.post("/telemetry/alarms/evaluate")

    assert r.status_code == 403
    assert r.json() == {"detail": "Policy does not allow telemetry:alarm:evaluate"}


def test_the_bulk_routes_are_not_governed_by_the_file(telemetry, pfile):
    pfile.write('"telemetry:metric:create": "!"\n')

    closed = telemetry.client.post("/telemetry/metrics", json=METRIC)
    assert closed.status_code == 403

    telemetry.app.dependency_overrides.pop(require_auth)
    r = telemetry.client.post("/telemetry/metrics/batch", json=BATCH, headers=INTERNAL)
    assert r.status_code == 201, r.text
