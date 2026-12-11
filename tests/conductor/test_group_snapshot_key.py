"""The snapshot of a group member is encrypted with its volume's key, like any snapshot: without it a restore is a plain volume whose
guest reads the LUKS container. It also belongs to its volume's project (snapshot names are unique per project)."""
import pytest

from services.conductor.app import main as c


@pytest.mark.parametrize("key", ["key-1", None])
def test_the_record_takes_the_key_of_the_volume(monkeypatch, tmp_path, key):
    engine = c.create_engine(f"sqlite:///{tmp_path}/c.sqlite")
    monkeypatch.setattr(c, "SessionLocal", c.sessionmaker(bind=engine))
    from sqlalchemy import event
    event.listen(engine, "connect", lambda conn, _: conn.create_function("now", 0, lambda: "2026-12-07"))
    with c.SessionLocal() as db:
        db.execute(c.text("CREATE TABLE block_store_volumes (id VARCHAR, encryption_key_id VARCHAR, project_id VARCHAR)"))
        db.execute(c.text("CREATE TABLE block_store_snapshots (id VARCHAR PRIMARY KEY, name VARCHAR, volume_id VARCHAR, project_id VARCHAR, size_gb INTEGER,"
                          " status VARCHAR, path VARCHAR, backend VARCHAR, encryption_key_id VARCHAR, created_at VARCHAR)"))
        db.execute(c.text("INSERT INTO block_store_volumes VALUES ('v1', :k, 'p1'), ('v2', 'key-2', 'p2')"), {"k": key})
        db.commit()

    c.HANDLERS["create_snapshot_record"]({"snapshot_id": "g-v1", "name": "cgsnap", "volume_id": "v1", "path": "/dev/vg/s", "backend": "lvm"})

    with c.SessionLocal() as db:
        assert list(db.execute(c.text("SELECT id, encryption_key_id, status, project_id FROM block_store_snapshots"))) == [("g-v1", key, "available", "p1")]
