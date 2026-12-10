"""Every service answers a domain-scoped token's list request (no 401/403/500): it sees its domain, or nothing."""
import time
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from jose import jwt
from shared import auth_middleware, domain

from tests.stack import fresh_service

ROUTES = [
    ("compute", "/servers"), ("compute", "/keypairs"), ("compute", "/server-groups"),
    ("block_store", "/volumes"), ("block_store", "/snapshots"), ("block_store", "/backups"),
    ("networking", "/networks"), ("networking", "/ports"), ("networking", "/routers"), ("networking", "/security-groups"),
    ("networking", "/floating-ips"), ("image", "/images"), ("key_manager", "/secrets"), ("dns", "/zones"),
    ("file_store", "/shares"), ("load_balancer", "/load-balancers"), ("container", "/containers"),
    ("database", "/instances"), ("orchestration", "/stacks"), ("orchestration", "/scaling-groups"),
    ("reservation", "/leases"), ("messaging", "/queues"), ("ha", "/protected"), ("object_store", "/buckets"),
    ("k8s_engine", "/clusters"),
]


def domain_token():
    claims = {"sub": "u", "username": "u", "project_id": "", "role": "member", "roles": ["member"], "scope_type": "domain",
              "domain_id": "d1", "domain_admin": True, "exp": datetime.now(timezone.utc) + timedelta(hours=1)}
    return {"X-Auth-Token": jwt.encode(claims, auth_middleware.SECRET_KEY, algorithm=auth_middleware.ALGORITHM)}


@pytest.mark.parametrize("svc,path", ROUTES)
def test_domain_token_can_list(svc, path, monkeypatch, tmp_path):
    monkeypatch.setenv("REVOCATION_CHECK", "false")
    monkeypatch.delenv("ACCEPT_DOMAIN_SCOPE", raising=False)
    monkeypatch.setitem(domain._cache, "d1", (time.monotonic() + 600, ["pa"]))
    stack = fresh_service(svc, monkeypatch, tmp_path)
    r = TestClient(stack.app, raise_server_exceptions=False).get(path, headers=domain_token())
    assert r.status_code == 200, r.text


def admin_domain_token():
    claims = {"sub": "a", "username": "a", "project_id": "", "role": "admin", "roles": ["admin"], "scope_type": "domain",
              "domain_id": "d1", "domain_admin": True, "exp": datetime.now(timezone.utc) + timedelta(hours=1)}
    return {"X-Auth-Token": jwt.encode(claims, auth_middleware.SECRET_KEY, algorithm=auth_middleware.ALGORITHM)}


@pytest.fixture
def two_domains(monkeypatch):
    monkeypatch.setenv("REVOCATION_CHECK", "false")
    monkeypatch.delenv("ACCEPT_DOMAIN_SCOPE", raising=False)
    monkeypatch.setitem(domain._cache, "d1", (time.monotonic() + 600, ["pa"]))


def test_admin_domain_token_sees_its_domain_networks_only(two_domains, monkeypatch, tmp_path):
    s = fresh_service("networking", monkeypatch, tmp_path)
    with s.db.SessionLocal() as db:
        db.add_all([s.models.Network(id="na", name="na", project_id="pa"), s.models.Network(id="nc", name="nc", project_id="pc")])
        db.commit()
    c = TestClient(s.app, raise_server_exceptions=False)
    body = c.get("/networks", headers=admin_domain_token()).json()
    ids = {n["id"] for n in (body.get("items") if isinstance(body, dict) else body)}
    assert "na" in ids and "nc" not in ids
    assert c.get("/networks/nc", headers=admin_domain_token()).status_code == 404


def test_admin_domain_token_sees_its_domain_events_only(two_domains, monkeypatch, tmp_path):
    s = fresh_service("event", monkeypatch, tmp_path)
    m = s.main
    with m.SessionLocal() as db:
        db.add_all([m.EventLog(event_type="x", resource_type="server", project_id="pa"),
                    m.EventLog(event_type="x", resource_type="server", project_id="pc")])
        db.commit()
    rows = TestClient(s.app).get("/events/logs", headers=admin_domain_token()).json()
    assert {r["project_id"] for r in rows} == {"pa"}
