import os

import pytest
from fastapi.testclient import TestClient
from jose import jwt

from tests.stack import fresh_service

INTERNAL = {"X-Internal-Token": "internal-secret"}


def bearer(role="member", project="p1", user="u1", **extra) -> dict:
    claims = {"project_id": project, "role": role, "user_id": user, **extra}
    return {"Authorization": "Bearer " + jwt.encode(claims, os.environ["AUTH_SECRET_KEY"], algorithm="HS256")}


@pytest.fixture
def km(monkeypatch, tmp_path):
    """The service, started on an empty database; `km.client` is a TestClient, `km.main` the module."""
    monkeypatch.setenv("KEY_MANAGER_MASTER_KEY", "super-secret-master-key-32bytes-len!!")
    monkeypatch.setenv("INTERNAL_TOKEN", "internal-secret")
    stack = fresh_service("key_manager", monkeypatch, tmp_path)
    stack.client = TestClient(stack.main.app, raise_server_exceptions=False)
    return stack
