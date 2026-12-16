"""The target node's worker copies a detached LVM volume from its source node over iSCSI; the source drops its old LV
only once the volume's record names the new node."""
import pytest

from services.block_store_worker.app import main as w


class FakeRpc:
    def __init__(self, fail=None):
        self.calls, self.casts, self.fail = [], [], fail

    def call(self, queue, method, args, timeout=None):
        self.calls.append((queue, method, args))
        if method == self.fail:
            return {"error": "boom"}
        return {"target_iqn": "iqn.x:vol-1", "portal": "10.0.0.1:3260", "lun": 0} if method == "export_volume" else {}

    def cast(self, queue, method, args):
        self.casts.append((queue, method, args))


@pytest.fixture
def node(monkeypatch):
    seen, updates = [], []
    rpc = FakeRpc()
    monkeypatch.setattr(w, "_rpc", rpc)
    monkeypatch.setattr(w, "BLOCK_STORE_HOST", "stor02")
    monkeypatch.setattr(w.lvm, "exists", lambda lv: False)
    monkeypatch.setattr(w.lvm, "create", lambda lv, size: seen.append(("create", lv, size)) or f"/dev/vg/{lv}")
    monkeypatch.setattr(w.lvm, "delete", lambda lv: seen.append(("delete", lv)))
    monkeypatch.setattr(w.lvm, "fit", lambda lv, source: None)
    monkeypatch.setattr(w.iscsi_initiator, "initiator_iqn", lambda: "iqn.stor02")
    monkeypatch.setattr(w.iscsi_initiator, "login", lambda portal, iqn, lun=0: seen.append(("login", portal, iqn)) or "/dev/sdx")
    monkeypatch.setattr(w.iscsi_initiator, "logout", lambda portal, iqn: seen.append(("logout", portal, iqn)))
    monkeypatch.setattr(w, "run_cancellable", lambda cmd, **kw: seen.append(tuple(cmd[:3])))
    monkeypatch.setattr(w, "_volume_record", lambda vid: {"id": vid})
    monkeypatch.setattr(w, "conductor_update_volume", lambda vid, fields: updates.append((vid, fields)))
    return rpc, seen, updates


ARGS = {"volume_id": "v1", "size_gb": 3, "source_host": "stor01"}
LV = w._lv_name("v1")


def test_the_copy_runs_over_iscsi_and_the_record_moves_before_the_source_drops_its_lv(node):
    rpc, seen, updates = node

    w.handle_move_volume_to_node(dict(ARGS))

    assert [(q, m) for q, m, _ in rpc.calls] == [("block-store.stor01", "export_volume"), ("block-store.stor01", "unexport_volume")]
    assert rpc.calls[0][2] == {"volume_id": "v1", "initiator_iqn": "iqn.stor02"}
    assert seen == [("login", "10.0.0.1:3260", "iqn.x:vol-1"), ("create", LV, 3), ("dd", "if=/dev/sdx", f"of=/dev/vg/{LV}"),
                    ("logout", "10.0.0.1:3260", "iqn.x:vol-1")]
    assert updates == [("v1", {"status": "available", "host": "stor02", "path": f"/dev/vg/{LV}", "error_message": None,
                               "migration_cancel_requested_at": None})]
    assert rpc.casts == [("block-store.stor01", "drop_moved_volume", {"volume_id": "v1", "new_host": "stor02", "new_path": f"/dev/vg/{LV}"})]


def test_a_failed_copy_removes_the_new_lv_and_leaves_the_volume_where_it_was(node, monkeypatch):
    rpc, seen, updates = node

    def dd_fails(cmd, **kw):
        seen.append(tuple(cmd[:3]))
        raise RuntimeError("I/O error")

    monkeypatch.setattr(w, "run_cancellable", dd_fails)

    w.handle_move_volume_to_node(dict(ARGS))

    assert ("delete", LV) in seen and seen[-1] == ("logout", "10.0.0.1:3260", "iqn.x:vol-1")
    assert [m for _, m, _ in rpc.calls] == ["export_volume", "unexport_volume"]
    [(vid, fields)] = updates
    assert fields["status"] == "available" and "host" not in fields and "I/O error" in fields["error_message"]
    assert rpc.casts == []


def test_an_export_the_source_refuses_changes_nothing(node, monkeypatch):
    rpc, seen, updates = node
    rpc.fail = "export_volume"

    w.handle_move_volume_to_node(dict(ARGS))

    assert seen == [] and rpc.casts == []
    assert updates[0][1]["status"] == "available" and "boom" in updates[0][1]["error_message"]


def test_an_lv_of_that_name_on_the_target_is_not_touched(node, monkeypatch):
    rpc, seen, updates = node
    monkeypatch.setattr(w.lvm, "exists", lambda lv: True)

    w.handle_move_volume_to_node(dict(ARGS))

    assert seen == [] and rpc.calls == [] and rpc.casts == []
    assert "already has an LV" in updates[0][1]["error_message"]


def test_a_cancel_during_the_copy_stops_it_removes_the_new_lv_and_leaves_the_volume_where_it_was(node, monkeypatch):
    rpc, seen, updates = node
    reads = []
    monkeypatch.setattr(w, "_volume_record", lambda vid: reads.append(vid) or
                        ({"migration_cancel_requested_at": "2026-12-16T10:00:00"} if len(reads) > 1 else {}))

    def dd(cmd, *, cancelled, every, timeout):
        seen.append(tuple(cmd[:3]))
        assert every == 5 and timeout == w._copy_seconds(3)
        if cancelled():
            raise w.Cancelled("dd was cancelled")

    monkeypatch.setattr(w, "run_cancellable", dd)

    w.handle_move_volume_to_node(dict(ARGS))

    assert ("delete", LV) in seen and seen[-1] == ("logout", "10.0.0.1:3260", "iqn.x:vol-1")
    assert [m for _, m, _ in rpc.calls] == ["export_volume", "unexport_volume"]
    assert updates == [("v1", {"status": "available", "error_message": "cold migration cancelled on request",
                               "migration_cancel_requested_at": None})]
    assert rpc.casts == []


def test_a_cancel_asked_before_the_move_began_changes_nothing(node, monkeypatch):
    rpc, seen, updates = node
    monkeypatch.setattr(w, "_volume_record", lambda vid: {"migration_cancel_requested_at": "2026-12-16T10:00:00"})

    w.handle_move_volume_to_node(dict(ARGS))

    assert seen == [] and rpc.calls == [] and rpc.casts == []
    assert updates[0][1]["error_message"] == "cold migration cancelled on request"


@pytest.fixture
def source(monkeypatch):
    dropped, records = [], []
    monkeypatch.setattr(w, "BLOCK_STORE_HOST", "stor01")
    monkeypatch.setattr(w, "_delete_backing", lambda backend, vid: dropped.append((backend, vid)))
    monkeypatch.setattr(w, "_volume_record", lambda vid: records.pop(0) if len(records) > 1 else (records[0] if records else None))
    monkeypatch.setattr(w.time, "sleep", lambda s: None)
    return dropped, records


DROP = {"volume_id": "v1", "new_host": "stor02", "new_path": f"/dev/vg/{LV}"}


def test_the_source_drops_its_lv_once_the_record_names_the_new_node(source):
    dropped, records = source
    records += [{"host": "stor01", "path": "/dev/vg/old"}, None, {"host": "stor02", "path": f"/dev/vg/{LV}"}]

    w.handle_drop_moved_volume(dict(DROP))

    assert dropped == [("lvm", "v1")]


def test_the_source_keeps_its_lv_when_the_record_never_moves(source):
    dropped, records = source
    records.append({"host": "stor01", "path": "/dev/vg/old"})

    w.handle_drop_moved_volume(dict(DROP))

    assert dropped == []


def test_the_source_never_drops_an_lv_the_record_says_is_its_own(source):
    dropped, records = source
    records.append({"host": "stor01", "path": f"/dev/vg/{LV}"})

    w.handle_drop_moved_volume({**DROP, "new_host": "stor01"})

    assert dropped == []


def test_the_handlers_are_registered():
    assert w.HANDLERS["move_volume_to_node"] is w.handle_move_volume_to_node
    assert w.HANDLERS["drop_moved_volume"] is w.handle_drop_moved_volume
