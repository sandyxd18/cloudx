"""A snapshot of an NFS volume in use tells the worker which guest writes to it."""
import os
import sys

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "services"))

from shared.auth_middleware import require_auth  # noqa: E402
from tests.stack import fresh_service  # noqa: E402


@pytest.fixture
def block(monkeypatch, tmp_path, pfile):
    monkeypatch.setenv("VOLUME_STORE_PATH", str(tmp_path / "volumes"))
    svc = fresh_service("block_store", monkeypatch, tmp_path)
    svc.app.dependency_overrides[require_auth] = lambda: {"sub": "u", "role": "admin", "project_id": "p1", "domain_admin": False}
    svc.casts = []
    monkeypatch.setattr(svc.clients, "cast_to_worker", lambda method, payload: svc.casts.append((method, payload)))
    svc.server = {"id": "srv-1", "status": "ACTIVE", "host": "comp01", "libvirt_domain_name": "dom-1", "root_volume_id": "root-v", "locked": False}
    monkeypatch.setattr(svc.clients, "server_placement", lambda server_id: svc.server)
    return svc


def add(svc, **kw):
    with svc.SessionLocal() as db:
        db.add(svc.Volume(**{"id": "v1", "name": "data", "size_gb": 3, "status": "in-use", "project_id": "p1", "backend": "nfs",
                             "path": "/nfs/vol-1.qcow2", "attached_to_server_id": "srv-1", "target_device": "sdc", **kw}))
        db.commit()


def snap(svc):
    vid = "root-v" if svc.server and getattr(svc, "root", False) else "v1"
    return TestClient(svc.app, raise_server_exceptions=False).post(f"/volumes/{vid}/snapshots", json={"name": "s"})


def test_the_worker_learns_which_guest_uses_the_volume(block):
    add(block)
    assert snap(block).status_code == 201
    assert block.casts[0][1]["server"] == {"host": "comp01", "libvirt_domain_name": "dom-1", "target_dev": "sdc", "volume_id": "v1"}


def test_a_root_disk_is_sda(block):
    add(block, id="root-v", target_device=None)
    block.root = True
    assert snap(block).status_code == 201
    assert block.casts[0][1]["server"]["target_dev"] == "sda"


@pytest.mark.parametrize("change", [{"backend": "lvm"}, {"backend": "ceph"}, {"attached_to_server_id": None, "status": "available"}])
def test_other_backends_and_free_volumes_name_no_guest(block, change):
    add(block, **change)
    assert snap(block).status_code == 201
    assert "server" not in block.casts[0][1]


def test_a_server_that_is_gone_is_not_asked(block):
    add(block)
    block.server = None
    assert snap(block).status_code == 201
    assert "server" not in block.casts[0][1]


def test_a_multi_attach_volume_in_use_is_refused(block):
    add(block, multiattach=True)
    assert snap(block).status_code == 409 and not block.casts


def test_a_group_snapshot_names_the_guest_too(block):
    add(block)
    with block.SessionLocal() as db:
        db.add(block.GroupType(id="t-con", name="consistency", specs='{"consistent_snapshot": true}'))
        db.commit()
    client = TestClient(block.app, raise_server_exceptions=False)
    cg = client.post("/consistencygroups", json={"name": "g", "volume_ids": ["v1"]})
    assert cg.status_code == 201, cg.text
    r = client.post("/cgsnapshots", json={"name": "gs", "consistency_group_id": cg.json()["id"]})
    assert r.status_code == 201, r.text
    method, sent = block.casts[-1]
    [member] = sent["members"]
    assert method == "create_group_snapshot" and member["server"]["libvirt_domain_name"] == "dom-1"
    assert [g["libvirt_domain_name"] for g in sent["guests"]] == ["dom-1"]   # paused while the copy begins


def back_up(svc):
    return TestClient(svc.app, raise_server_exceptions=False).post("/volumes/v1/backup", json={"name": "b"})


def test_a_backup_names_the_guest_and_is_a_qcow2_object(block):
    add(block)
    assert back_up(block).status_code == 202
    [(method, sent)] = block.casts
    assert method == "backup_volume" and sent["server"]["libvirt_domain_name"] == "dom-1" and sent["object_key"].endswith(".qcow2")


def test_a_backup_on_another_backend_is_a_raw_object(block):
    add(block, backend="lvm", path="/dev/vg/vol-1")
    assert back_up(block).status_code == 202
    assert "server" not in block.casts[0][1] and block.casts[0][1]["object_key"].endswith(".raw")


@pytest.mark.parametrize("change", [{"multiattach": True}, {"status": "migrating"}, {"status": "migrating", "backend": "lvm"}])
def test_a_backup_that_cannot_hold_one_moment_is_refused(block, change):
    add(block, **change)
    assert back_up(block).status_code == 409 and not block.casts
    assert TestClient(block.app).get("/backups").json()["items"] == []
