"""A volume type can name the NFS backend: the driver, the lookups and the worker already know it."""
import os
import sys

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "services"))

from shared.auth_middleware import require_auth  # noqa: E402
from tests.stack import fresh_service  # noqa: E402


@pytest.fixture
def client(monkeypatch, tmp_path, pfile):
    svc = fresh_service("block_store", monkeypatch, tmp_path)
    svc.app.dependency_overrides[require_auth] = lambda: {"sub": "u", "role": "admin", "project_id": "p1", "domain_admin": False}
    return TestClient(svc.app, raise_server_exceptions=False)


def test_a_volume_type_with_the_nfs_backend_is_created(client):
    r = client.post("/volume-types", json={"name": "nfs-test", "backend": "nfs", "disk_type": "sata_hdd"})
    assert r.status_code == 201 and r.json()["backend"] == "nfs"


def test_an_unknown_backend_is_still_refused_and_names_the_valid_ones(client):
    r = client.post("/volume-types", json={"name": "x", "backend": "gluster", "disk_type": "sata_hdd"})
    assert r.status_code == 400
    assert "lvm" in r.json()["detail"] and "ceph" in r.json()["detail"] and "nfs" in r.json()["detail"]
