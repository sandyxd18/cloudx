"""A volume that was deleted while it was still being made does not stay on the storage without a record."""
import types

import pytest

from services.block_store_worker.app import main as w


@pytest.fixture
def env(monkeypatch):
    seen = types.SimpleNamespace(removed=[], updates=[], answer=(200, {"status": "creating"}))

    def get(url, **kwargs):
        if isinstance(seen.answer, Exception):
            raise seen.answer
        code, body = seen.answer
        return types.SimpleNamespace(status_code=code, json=lambda: body)

    monkeypatch.setattr(w.catalog, "url", lambda name: "http://block-store")
    monkeypatch.setattr(w.requests, "get", get)
    monkeypatch.setattr(w.ceph, "create", lambda lv, size: f"rbd:volumes/{lv}")
    monkeypatch.setattr(w.ceph, "delete", seen.removed.append)
    monkeypatch.setattr(w.images, "base_parent", lambda lv: None)
    monkeypatch.setattr(w, "conductor_update_volume", lambda vid, f: seen.updates.append(f["status"]))
    monkeypatch.setattr(w, "conductor_delete_volume", lambda vid: None)
    monkeypatch.setattr(w, "_mc_alias", lambda: None)
    monkeypatch.setattr(w, "_mc", lambda *a, **k: None)
    monkeypatch.setattr(w, "_import_file_to_volume", lambda *a, **k: "rbd:volumes/vol-abc")
    return seen


def create():
    w.handle_create_volume({"volume_id": "abc", "size_gb": 1, "backend": "ceph"})


def restore():
    w.handle_restore_backup({"volume_id": "abc", "size_gb": 1, "backend": "ceph", "backup_id": "b", "object_key": "k"})


@pytest.mark.parametrize("make", [create, restore])
@pytest.mark.parametrize("answer", [(404, {"detail": "volume 'abc' not found"}), (200, {"status": "deleting"})], ids=["gone", "deleting"])
def test_it_is_removed_again(env, make, answer):
    env.answer = answer
    make()
    assert env.removed == [w._lv_name("abc")] and env.updates == []


@pytest.mark.parametrize("make", [create, restore])
@pytest.mark.parametrize("answer", [(200, {"status": "creating"}), (404, {"detail": "Not Found"}), (502, {}), w.requests.ConnectionError("down")],
                         ids=["there", "another 404", "a proxy", "no answer"])
def test_a_volume_that_may_be_there_is_kept(env, make, answer):
    env.answer = answer
    make()
    assert env.removed == [] and env.updates == ["available"]
