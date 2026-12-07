"""One Ceph snapshot restores to any number of volumes: it is protected by the first."""
import pytest

from services.block_store_worker.app.drivers import ceph


def rbd(monkeypatch, error=None):
    seen = []

    def run(*args, **k):
        seen.append(args)
        if error and args[:2] == ("snap", "protect"):
            raise RuntimeError(error)
        return ""
    monkeypatch.setattr(ceph, "_rbd", run)
    monkeypatch.setattr(ceph, "pool", lambda: "p")
    return seen


@pytest.mark.parametrize("error", [None, "rbd failed (exit 16): rbd: snap is already protected"])
def test_a_snapshot_is_cloned_whether_or_not_it_was_before(monkeypatch, error):
    seen = rbd(monkeypatch, error)
    assert ceph.clone("a", "s", "b") == "rbd:p/b"
    assert seen[-1] == ("clone", "p/a@s", "p/b")


def test_another_failure_is_one(monkeypatch):
    seen = rbd(monkeypatch, "rbd failed (exit 2): No such file or directory")
    with pytest.raises(RuntimeError):
        ceph.clone("a", "s", "b")
    assert len(seen) == 1
