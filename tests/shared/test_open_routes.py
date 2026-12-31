"""Without a login a service answers only what is listed here. Every route of every service is called."""
import re

import pytest
from fastapi.testclient import TestClient
from shared import catalog

from tests.gates import _api_routes
from tests.stack import fresh_service

EVERYWHERE = {"/health", "/healthcheck", "/metrics", "/"}
OPEN = {
    "auth": {("GET", "/v3"), ("GET", "/auth/sso/providers"),
             # they are the login: each checks what the caller brings
             ("POST", "/auth/tokens"), ("POST", "/auth/tokens/application-credential"), ("POST", "/auth/tokens/access-key"), ("POST", "/auth/tokens/webauthn/begin"),
             ("POST", "/auth/tokens/webauthn/finish"), ("POST", "/auth/sso/{name}/authorize"), ("POST", "/auth/sso/callback"),
             ("POST", "/auth/sso/saml/acs"), ("GET", "/auth/sso/{name}/saml/metadata"), ("POST", "/auth/sso/{name}/device"), ("POST", "/auth/sso/device/token")},
    "block_store": {("GET", "/v3")},
    "compute": {("GET", "/v2.1")},
    "database": {("POST", "/internal/db-agent/{iid}/join")},   # the token of its user data is in a header of its own
    "event": {("GET", "/events/types")},
    "image": {("GET", "/v2"), ("GET", "/images/{ref}"), ("GET", "/images/{ref}/download"), ("GET", "/images/{ref}/tags")},   # public images
    "k8s_engine": {("POST", "/internal/k8s-engine/clusters/{cls_id}/ready")},   # the token of its user data is in the body
    "networking": {("GET", "/v2.0")},
    "orchestration": {("POST", "/scaling-webhooks/{token}"), ("POST", "/stack-signals/{token}")},   # the address is the secret
}
SERVICES = ("auth", "billing", "block_store", "compute", "container", "database", "dns", "event", "file_store", "ha", "image", "k8s_engine", "key_manager",
            "load_balancer", "messaging", "networking", "object_store", "orchestration", "placement", "reservation", "telemetry")


@pytest.mark.parametrize("svc", SERVICES)
def test_only_the_listed_routes_answer_without_a_login(svc, monkeypatch, tmp_path):
    monkeypatch.setenv("INTERNAL_TOKEN", "service-token")
    monkeypatch.setenv("REVOCATION_CHECK", "false")
    monkeypatch.setenv("VOLUME_STORE_PATH", str(tmp_path / "volumes"))
    monkeypatch.setenv("BILLING_DATABASE_URL", f"sqlite:///{tmp_path / 'billing.sqlite'}")
    monkeypatch.setenv("ACCEPT_DOMAIN_SCOPE", "true")   # billing sets it at import; this way it is undone afterwards
    monkeypatch.setattr(catalog.requests.sessions.Session, "request", lambda *a, **k: pytest.fail("a service was asked for somebody without a login"))
    app = fresh_service(svc, monkeypatch, tmp_path).main.app
    client = TestClient(app, raise_server_exceptions=False)
    answered = set()
    for route in _api_routes(app.routes):
        for method in route.methods - {"HEAD", "OPTIONS"}:
            r = TestClient.request(client, method, re.sub(r"\{[^}]+\}", "x", route.path), json={})
            if r.status_code not in (401, 403) and route.path not in EVERYWHERE:
                answered.add((method, route.path))
    assert answered == OPEN.get(svc, set())
