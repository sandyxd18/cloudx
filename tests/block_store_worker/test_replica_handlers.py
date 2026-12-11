"""The worker side of replication: a sync snapshots the source (LVM snapshot, RBD snapshot), syncs the replica where it is
(this node's LVM, another node's LVM over TCP, Ceph, NFS) and removes the snapshot whatever happens; a failover turns the
replica into the volume and records where the earlier copy stays; a disable or a volume delete removes the replica."""
import pytest

from services.block_store_worker.app import main as worker
from services.block_store_worker.app import replica_sync as rs


@pytest.fixture
def env(monkeypatch):
    updates, calls, removed = [], [], []
    monkeypatch.setattr(worker, "conductor_update_volume", lambda vid, fields: updates.append((vid, fields)))
    monkeypatch.setattr(worker, "BLOCK_STORE_HOST", "node-1")
    monkeypatch.setattr(worker, "INTERNAL_TOKEN", "s3cret")
    monkeypatch.setattr(worker, "REPLICATION_PEERS", "node-2=10.0.0.2")
    monkeypatch.setattr(worker.lvm, "snapshot", lambda lv, snap, cow: calls.append(("lvm-snap", lv, snap)) or f"/dev/vg/{snap}")
    monkeypatch.setattr(worker.lvm, "delete", lambda name: removed.append(name))
    monkeypatch.setattr(worker.ceph, "snapshot", lambda name, snap, *a: f"rbd:volumes/{name}@{snap}")
    monkeypatch.setattr(worker.ceph, "delete_snapshot", lambda path: removed.append(path))
    monkeypatch.setattr(worker.ceph, "size_bytes", lambda name: 8 * rs.MIB)
    monkeypatch.setattr(worker.ceph, "pool", lambda: "volumes")
    monkeypatch.setattr(rs, "size_of", lambda path: 4 * rs.MIB)
    synced = []

    def sync(source, replica, full=False):
        synced.append((source, replica, full))
        return 4 * rs.MIB

    monkeypatch.setattr(worker.replica_sync, "sync", sync)
    monkeypatch.setattr(worker.socket, "gethostbyname", lambda h: {"10.0.0.2": "10.0.0.2"}.get(h, "10.9.9.9"))
    return updates, calls, removed, synced


def msg(source="lvm", target="lvm", host="node-2", full=False):
    path = {"lvm": "/dev/vg/vol-abc", "ceph": "rbd:volumes/vol-abc"}[source]
    return {"volume_id": "v1", "size_gb": 1, "full": full, "source": {"backend": source, "host": "node-1", "path": path},
            "target": {"backend": target, "host": host if target == "lvm" else None}}


def test_lvm_to_another_node_goes_over_tcp_to_its_peer_address(env, monkeypatch):
    updates, calls, removed, synced = env
    monkeypatch.setattr(worker.replication.RemoteReplica, "__init__",
                        lambda self, host, port, token, vid: setattr(self, "where", (host, port, token, vid)))
    worker.handle_replica_sync(msg(full=True))
    source, replica, full = synced[0]
    assert isinstance(replica, worker.replication.RemoteReplica) and replica.where == ("10.0.0.2", worker.REPLICATION_PORT,
                                                                                       "s3cret", "v1")
    assert isinstance(source, rs.FileSource) and source.path.startswith("/dev/vg/repsnap-") and full is True
    assert calls[0][1] == "vol-abc" and removed == [calls[0][2]]
    vid, fields = updates[-1]
    assert fields["replication_status"] == "synced" and fields["last_replication_bytes"] == 4 * rs.MIB
    assert fields["replication_error"] is None and fields["last_replicated_at"]


def test_ceph_to_this_nodes_lvm_is_local_and_reads_an_rbd_snapshot(env, monkeypatch):
    updates, calls, removed, synced = env
    monkeypatch.setattr(rs.lvm, "vg_name", lambda: "vg")
    worker.handle_replica_sync(msg(source="ceph", host="node-1"))
    source, replica, _ = synced[0]
    assert isinstance(replica, rs.LvmReplica) and isinstance(source, rs.CommandSource)
    assert source.size == 8 * rs.MIB and source.cmd[-2].startswith("volumes/vol-abc@repsnap-") and source.cmd[-1] == "-"
    assert removed and removed[0].startswith("rbd:volumes/vol-abc@repsnap-")


@pytest.mark.parametrize("target, kind", [("ceph", rs.RbdReplica), ("nfs", rs.FileReplica)])
def test_lvm_to_ceph_or_nfs_is_written_by_this_node(env, monkeypatch, target, kind):
    monkeypatch.setattr(rs.ceph, "pool", lambda: "volumes")
    worker.handle_replica_sync(msg(target=target))
    assert isinstance(env[3][0][1], kind)


def test_a_failed_sync_records_why_and_still_drops_the_snapshot(env, monkeypatch):
    updates, calls, removed, _ = env

    def broken(*a, **k):
        raise rs.ReplicationError("the receiver on node-2 refused: invalid mac")

    monkeypatch.setattr(worker.replica_sync, "sync", broken)
    monkeypatch.setattr(worker.replication.RemoteReplica, "__init__", lambda self, *a: None)
    worker.handle_replica_sync(msg())
    assert removed == [calls[0][2]]
    fields = updates[-1][1]
    assert fields["replication_status"] == "error" and "invalid mac" in fields["replication_error"]


def test_no_token_no_remote_sync(env, monkeypatch):
    monkeypatch.setattr(worker, "INTERNAL_TOKEN", "")
    worker.handle_replica_sync(msg())
    assert env[0][-1][1]["replication_status"] == "error" and "internal_token" in env[0][-1][1]["replication_error"]
    assert env[3] == []


def test_failover_moves_the_volume_and_pins_the_old_snapshots(env, monkeypatch):
    updates = env[0]
    rpc_calls = []
    monkeypatch.setattr(worker.replica_sync, "promote", lambda backend, vid, final, rollback:
                        ("rbd:volumes/" + final, None) if not rollback else (_ for _ in ()).throw(AssertionError))
    monkeypatch.setattr(worker._rpc, "call", lambda q, m, a, timeout=30: rpc_calls.append((q, m, a)) or {"ok": True})
    worker.handle_replica_promote({"volume_id": "v1", "rollback": False,
                                   "target": {"backend": "ceph", "host": None, "type": "ceph-rbd"},
                                   "old": {"backend": "lvm", "host": "node-1", "path": "/dev/vg/vol-v1"}})
    assert rpc_calls == [("conductor", "keep_moved_volume", {"volume_id": "v1", "backend": "lvm", "host": "node-1",
                                                             "name": worker._lv_name("v1"), "kept_volume": None})]
    fields = updates[-1][1]
    assert fields["status"] == "available" and fields["backend"] == "ceph" and fields["host"] is None
    assert fields["volume_type"] == "ceph-rbd" and fields["replication_status"] == "failed-over"
    assert fields["path"] == f"rbd:volumes/{worker._lv_name('v1')}" and fields["replication_target"] is None
    assert "node-1" in fields["replication_error"] and "/dev/vg/vol-v1" in fields["replication_error"]


def test_a_failed_failover_leaves_the_volume_where_it_was(env, monkeypatch):
    def broken(*a):
        raise rs.ReplicationError("the replica vg/rep-v1 is not on this node")

    monkeypatch.setattr(worker.replica_sync, "promote", broken)
    worker.handle_replica_promote({"volume_id": "v1", "rollback": True, "target": {"backend": "lvm", "host": "node-1",
                                                                                   "type": "gp2"},
                                   "old": {"backend": "lvm", "host": "node-2", "path": "/dev/vg/vol-v1"}})
    fields = env[0][-1][1]
    assert fields == {"status": "available", "replication_status": "error",
                      "replication_error": "failover failed: the replica vg/rep-v1 is not on this node"}


def test_delete_removes_the_replica_of_its_backend(env, monkeypatch):
    gone = []
    monkeypatch.setattr(worker.replica_sync, "delete_replica", lambda backend, vid: gone.append((backend, vid)))
    worker.handle_replica_delete({"volume_id": "v1", "target": {"backend": "nfs", "host": None}})
    worker.handle_replica_delete({"volume_id": "v2"})   # a message from before the target existed: an LVM replica
    assert gone == [("nfs", "v1"), ("lvm", "v2")]


def test_allowed_peer_logic_with_malformed_entries(monkeypatch):
    monkeypatch.setattr(worker, "REPLICATION_PEERS", "  node1 = 10.0.0.1 , , bad , x= , node2=10.0.0.2 ")
    allowed = worker._build_allowed_peer()
    assert worker._parse_replication_peers() == {"node1": "10.0.0.1", "node2": "10.0.0.2"}
    assert allowed("10.0.0.1") and allowed("10.0.0.2") and allowed("127.0.0.1") and allowed("::1")
    assert not allowed("10.0.0.3")


def test_receiver_starts_only_with_lvm_and_a_token(monkeypatch):
    served = []
    monkeypatch.setattr(worker.replication, "serve", lambda port, token, peer_fn: served.append((port, token)))
    monkeypatch.setattr(worker, "STORAGE_LVM_DRIVER", True)
    monkeypatch.setattr(worker, "INTERNAL_TOKEN", "secret")
    monkeypatch.setattr(worker, "REPLICATION_PORT", 9999)
    worker._maybe_start_receiver()
    monkeypatch.setattr(worker, "INTERNAL_TOKEN", "")
    worker._maybe_start_receiver()
    assert served == [(9999, "secret")]
