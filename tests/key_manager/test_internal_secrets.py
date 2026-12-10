import base64
import importlib
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from jose import jwt

INTERNAL = {"X-Internal-Token": "internal-secret"}


def _bearer(role: str) -> dict:
    token = jwt.encode({"project_id": "proj-1", "role": role, "user_id": "usr-1"}, os.environ["AUTH_SECRET_KEY"], algorithm="HS256")
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def client(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'key_manager.sqlite'}")
    monkeypatch.setenv("KEY_MANAGER_MASTER_KEY", "super-secret-master-key-32bytes-len!!")
    monkeypatch.setenv("INTERNAL_TOKEN", "internal-secret")
    import services.key_manager.app.main as km_main
    km_main = importlib.reload(km_main)
    km_main.Base.metadata.create_all(bind=km_main.engine)
    return TestClient(km_main.app)


def test_create_returns_only_an_id_and_stores_a_random_passphrase(client):
    res = client.post("/internal/secrets", json={"project_id": "proj-1", "name": "volume-vol-a"}, headers=INTERNAL)
    assert res.status_code == 201
    body = res.json()
    assert set(body) == {"id"}
    got = client.get(f"/internal/secrets/{body['id']}", headers=INTERNAL).json()
    assert got["id"] == body["id"]
    assert len(base64.b64decode(got["payload"])) == 32


def test_two_keys_differ(client):
    ids = [client.post("/internal/secrets", json={"project_id": "p", "name": f"k{i}"}, headers=INTERNAL).json()["id"] for i in range(2)]
    payloads = {client.get(f"/internal/secrets/{i}", headers=INTERNAL).json()["payload"] for i in ids}
    assert len(payloads) == 2


def test_key_belongs_to_the_project_and_is_not_listed_for_other_projects(client):
    secret_id = client.post("/internal/secrets", json={"project_id": "proj-other", "name": "k"}, headers=INTERNAL).json()["id"]
    listed = client.get("/secrets", headers=_bearer("member")).json()
    assert secret_id not in [s["id"] for s in listed]


def test_delete_is_idempotent(client):
    secret_id = client.post("/internal/secrets", json={"project_id": "p", "name": "k"}, headers=INTERNAL).json()["id"]
    assert client.delete(f"/internal/secrets/{secret_id}", headers=INTERNAL).status_code == 204
    assert client.get(f"/internal/secrets/{secret_id}", headers=INTERNAL).status_code == 404
    assert client.delete(f"/internal/secrets/{secret_id}", headers=INTERNAL).status_code == 204


def test_a_plain_user_cannot_use_the_internal_routes(client):
    assert client.post("/internal/secrets", json={"project_id": "p", "name": "k"}, headers=_bearer("member")).status_code == 403
    secret_id = client.post("/internal/secrets", json={"project_id": "p", "name": "k"}, headers=INTERNAL).json()["id"]
    assert client.get(f"/internal/secrets/{secret_id}", headers=_bearer("member")).status_code == 403
    assert client.get(f"/internal/secrets/{secret_id}").status_code in (401, 403)


def test_a_given_payload_is_stored_as_is(client):
    """auth keeps the client secret of an identity provider here: the value is given, not generated."""
    res = client.post("/internal/secrets", json={"project_id": "p", "name": "idp-kc", "payload": "s3cr3t-from-idp"}, headers=INTERNAL)
    assert res.status_code == 201 and set(res.json()) == {"id"}
    got = client.get(f"/internal/secrets/{res.json()['id']}", headers=INTERNAL).json()
    assert got["payload"] == "s3cr3t-from-idp"


def test_a_given_payload_has_a_size_limit(client):
    res = client.post("/internal/secrets", json={"project_id": "p", "name": "x", "payload": "a" * 4097}, headers=INTERNAL)
    assert res.status_code == 422
