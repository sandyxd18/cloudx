import importlib.util
import random
from pathlib import Path

import pytest
from shared.fs_validate import check_access, check_size
from shared.ganesha_cfg import render

ROOT = Path(__file__).resolve().parents[2]


def load_plan():
    spec = importlib.util.spec_from_file_location("fs_plan", ROOT / "services/file_store_worker/app/plan.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_access_normalizes():
    assert check_access("10.0.0.5", "rw") == ("10.0.0.5/32", "rw")
    assert check_access("10.0.0.7/24", "ro") == ("10.0.0.0/24", "ro")


@pytest.mark.parametrize("to", ["0.0.0.0/0", "10.0.0.0/7", "::/0", "fd00::1", "abc", ""])
def test_access_rejects_wide_or_invalid(to):
    with pytest.raises(ValueError):
        check_access(to, "rw")


def test_access_rejects_bad_level_and_size():
    with pytest.raises(ValueError):
        check_access("10.0.0.5", "admin")
    for gb in (0, 1001, -1):
        with pytest.raises(ValueError):
            check_size(gb)
    assert check_size(5) == 5


def test_render_deny_all_without_rules_and_squash():
    cfg = render("10.0.0.9", [{"id": "a", "path": "/m/a", "rules": [], "export_id": 1}], "/r", "sn")
    assert "CLIENT" not in cfg and "Root_Squash" in cfg and "No_Root_Squash" not in cfg
    assert "Bind_addr = 10.0.0.9" in cfg and "Protocols = 4" in cfg


def test_render_levels_and_deterministic():
    shares = [{"id": "b", "path": "/m/b", "rules": [{"to": "10.0.0.5/32", "level": "ro"}], "export_id": 2},
              {"id": "a", "path": "/m/a", "rules": [{"to": "10.0.0.0/24", "level": "rw"}], "export_id": 1}]
    cfg = render("10.0.0.9", shares, "/r", "sn")
    assert "Clients = 10.0.0.5/32" in cfg and "Access_Type = RO" in cfg and "Access_Type = RW" in cfg
    random.shuffle(shares)
    assert render("10.0.0.9", shares, "/r", "sn") == cfg


def test_a_server_that_moved_is_the_same_one_to_its_clients():
    cfg = render("10.0.0.9", [], "/m/r-1", "cloudx-1")
    assert 'RecoveryRoot = "/m/r-1";' in cfg and 'Server_Scope = "cloudx-1";' in cfg and 'Server_Owner = "cloudx-1";' in cfg


def test_plan_goes_by_the_disk():
    m = load_plan()

    def share(status, gb=1, ready=True, task=None):
        return {"status": status, "size_gb": gb, "ready": ready, "task": task}

    def disk(gb=1, pool="p", tags=()):
        return {"mb": gb * 1024, "pool": pool, "tags": list(tags)}
    assert m.plan(share("creating", ready=False), None) == m.plan(share("error", ready=False), None) == "create"
    assert m.plan(share("available"), None) == m.plan(share("error"), None) == "gone"
    assert m.plan(share("deleting"), None) == m.plan(share("deleting"), disk()) == "delete"
    assert m.plan(share("available"), disk()) is m.plan(share("creating", ready=False), disk()) is None
    assert m.plan(share("available", 2), disk()) == m.plan(share("extending"), disk()) == m.plan(share("error"), disk()) == "extend"
    assert m.plan(share("shrinking"), disk(2)) == "shrink" and m.plan(share("shrinking"), disk()) is None
    assert m.plan(share("reverting", task="t"), disk()) == "revert"
    assert m.plan(share("reverting", task="t"), disk(tags=["cx_t"])) is None


def test_plan_of_a_disk_that_is_opened():
    m = load_plan()
    s = {"status": "available", "size_gb": 1, "ready": True, "task": None}
    d = {"mb": 1024, "pool": "volumes", "tags": []}
    assert [m.plan(s, {**d, "state": x}) for x in ("open", "closed", "broken")] == [None, "open", "reopen"]
    assert m.plan({**s, "size_gb": 2}, {**d, "state": "closed"}) == "extend" and m.plan({**s, "status": "deleting"}, {**d, "state": "broken"}) == "delete"


def test_the_pool_holds_the_share_and_every_snapshot_in_full():
    m = load_plan()
    snaps = [{"size_gb": 2, "status": "available"}, {"size_gb": 3, "status": "creating"}, {"size_gb": 9, "status": "deleting"}]
    assert m.pool_mb(5, snaps) == 10 * 1024
    assert m.meta_mb(1000 * 1024) * 2 ** 20 >= 1000 * 4096 * 64   # 64 bytes for a chunk of 256 KB


def test_the_owner_is_told_what_they_can_understand():
    m = load_plan()
    assert "no room" in m.why(RuntimeError('lvcreate failed: Volume group "vg-cloudx" has insufficient free space (1 extents): 2 required.'))
    assert "vg-cloudx" not in m.why(RuntimeError("mount /dev/vg-cloudx/fs-1 failed: x"))


def test_the_narrowest_rule_comes_first():
    """Ganesha goes by the first one that fits."""
    rules = [{"to": "10.0.0.0/24", "level": "rw"}, {"to": "10.0.0.5/32", "level": "ro"}, {"to": "10.0.0.0/16", "level": "ro"}, {"to": "10.0.0.4/30", "level": "rw"}]
    for _ in range(3):
        random.shuffle(rules)
        cfg = render("10.0.0.9", [{"id": "a", "path": "/m/a", "rules": rules, "export_id": 1}], "/r", "sn")
        assert [ln.split()[2] for ln in cfg.splitlines() if "Clients =" in ln] == ["10.0.0.5/32;", "10.0.0.4/30;", "10.0.0.0/24;", "10.0.0.0/16;"]
