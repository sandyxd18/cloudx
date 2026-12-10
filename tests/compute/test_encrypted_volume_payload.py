"""compute-api passes only the id of an encryption key to the worker, and only for an encrypted volume."""
import importlib

from tests.stack import fresh_service


def _modules(monkeypatch, tmp_path):
    svc = fresh_service("compute", monkeypatch, tmp_path)
    actions = importlib.import_module("services.compute.app.routers.server_actions")
    ops = importlib.import_module("services.compute.app.routers.ops")
    return svc, actions, ops


def test_the_worker_payload_has_the_key_id_only_when_set(monkeypatch, tmp_path):
    svc, actions, _ = _modules(monkeypatch, tmp_path)
    plain = actions._volume_for_worker(svc.VolumeAttachIn(volume_id="v1", path="/dev/x"))
    sealed = actions._volume_for_worker(svc.VolumeAttachIn(volume_id="v1", path="/dev/x", encryption_key_id="sec-1"))
    assert "encryption_key_id" not in plain and sealed["encryption_key_id"] == "sec-1"


def test_a_migration_entry_reads_the_key_id_of_an_encrypted_volume(monkeypatch, tmp_path):
    _, _, ops = _modules(monkeypatch, tmp_path)
    asked = []
    monkeypatch.setattr(ops.clients, "block_get", lambda path, caller=None: asked.append(path) or {"encryption_key_id": "sec-1"})
    sealed = ops._volume_entry({"id": "v1", "path": "/dev/x", "encrypted": True}, "sdb")
    plain = ops._volume_entry({"id": "v2", "path": "/dev/y", "encrypted": False}, "sdc")
    assert sealed["encryption_key_id"] == "sec-1" and asked == ["/internal/volumes/v1"]
    assert "encryption_key_id" not in plain
