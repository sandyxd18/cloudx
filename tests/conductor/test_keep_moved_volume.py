"""The snapshots of a volume that moved remember where they stayed: the node and the name of the old volume they depend on."""
import pytest

from services.conductor.app import main as c


@pytest.fixture
def rows(monkeypatch, tmp_path):
    engine = c.create_engine(f"sqlite:///{tmp_path}/c.sqlite")
    monkeypatch.setattr(c, "SessionLocal", c.sessionmaker(bind=engine))
    with c.SessionLocal() as db:
        db.execute(c.text("CREATE TABLE block_store_volumes (id VARCHAR, host VARCHAR)"))
        db.execute(c.text("CREATE TABLE block_store_snapshots (id VARCHAR, name VARCHAR, status VARCHAR, size_gb INTEGER, volume_id VARCHAR,"
                          " backend VARCHAR, path VARCHAR, host VARCHAR, kept_volume VARCHAR)"))
        for row in (("l", "v1", "lvm", "/dev/vg/snap-1", None, None), ("c", "v1", "ceph", "rbd:p/vol-1@snap-2", None, None),
                    ("earlier", "v1", "ceph", "rbd:p/old-0@snap-3", None, "old-0"), ("failed", "v1", "lvm", "/dev/vg/snap-4", "h0", None),
                    ("other", "v2", "ceph", "rbd:p/vol-1@snap-9", None, None)):
            db.execute(c.text("INSERT INTO block_store_snapshots (id, volume_id, backend, path, host, kept_volume) VALUES (:a,:b,:c,:d,:e,:f)"), dict(zip("abcdef", row)))
        db.execute(c.text("INSERT INTO block_store_volumes VALUES ('v1', 'h2')"))
        db.commit()

    def read():
        with c.SessionLocal() as db:
            return {r[0]: tuple(r[1:]) for r in db.execute(c.text("SELECT id, path, host, kept_volume FROM block_store_snapshots"))}
    return read


def keep(**kw):
    return c.HANDLERS["keep_moved_volume"]({"volume_id": "v1", "backend": "lvm", "host": "h1", "name": "vol-1", "kept_volume": "old-1", **kw})


def test_lvm_snapshots_get_the_node_and_the_name(rows):
    before = rows()
    assert keep()["updated"] == 1
    assert rows() == {**before, "l": ("/dev/vg/snap-1", "h1", "old-1")}


def test_ceph_snapshots_get_the_path_under_the_new_name(rows):
    before = rows()
    keep(backend="ceph", host=None)
    assert rows() == {**before, "c": ("rbd:p/old-1@snap-2", None, "old-1")}


def test_an_old_volume_that_kept_its_name_only_gives_the_node(rows):
    before = rows()
    keep(kept_volume=None)
    assert rows() == {**before, "l": ("/dev/vg/snap-1", "h1", None)}


def test_the_reconciler_checks_a_snapshot_on_the_node_that_holds_it(rows):
    keep()
    hosts = {s["id"]: s["host"] for s in c.handle_list_all_snapshots({})["snapshots"]}
    assert hosts["l"] == "h1" and hosts["c"] == "h2"
