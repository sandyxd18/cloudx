"""The thin pool is made once. The worker's environment has LVM_VG_NAME, which lvs takes for the VG: a VG named as an argument is
then read as an LV, so lvs failed, the pool was never found and the second thin volume tried to make it again."""
import pytest

from services.block_store_worker.app.drivers import lvm


@pytest.fixture
def cmds(monkeypatch):
    seen = []
    monkeypatch.setattr(lvm, "_run", lambda cmd, **k: seen.append((cmd, k)) or (
        ("  vg-pool twi-aotz--\n  vol-a Vwi-a-tz--\n" if cmd[0] == "lvs" else "100")))
    return seen


def test_an_existing_pool_is_found_and_not_made_again(cmds):
    lvm.ensure_thin_pool("vg")
    [(cmd, kw)] = cmds
    assert "vg" not in cmd and "vg_name=vg" in cmd
    assert kw.get("check", True) is True   # an lvs that fails must not read as no pool


def test_a_missing_pool_is_made(cmds):
    lvm.ensure_thin_pool("other")
    assert [c[0][0] for c in cmds] == ["lvs", "vgs", "lvcreate"]
