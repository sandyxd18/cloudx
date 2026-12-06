"""A storage node tells block-store how big its volume group is and how much of it is free."""
from services.block_store_worker.app import main as w
from services.block_store_worker.app.drivers import lvm


def test_the_volume_group_size_and_free_space_come_from_vgs(monkeypatch):
    seen = []
    monkeypatch.setattr(lvm, "vg_name", lambda: "vg-cloudx")
    monkeypatch.setattr(lvm, "_run", lambda cmd, **kw: (seen.append(cmd), "  80.00 78.25\n")[1])

    assert lvm.capacity() == {"total_gb": 80.0, "free_gb": 78.25}
    assert seen[0][:1] == ["vgs"] and seen[0][-1] == "vg-cloudx"


def test_the_rpc_names_the_node(monkeypatch):
    monkeypatch.setattr(lvm, "capacity", lambda: {"total_gb": 80.0, "free_gb": 12.5})

    assert w.handle_pool_stats({}) == {"host": w.BLOCK_STORE_HOST, "backend": "lvm", "total_gb": 80.0, "free_gb": 12.5}
    assert w.HANDLERS["pool_stats"] is w.handle_pool_stats
