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
