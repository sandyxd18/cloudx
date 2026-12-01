"""A worker that moves a volume to another backend tells the conductor the new backend, path and host: `backend` was not among
the fields the conductor accepts, so it was dropped without a word (the cold migration never recorded its new backend)."""
from services.conductor.app import main as conductor_main


def make_db(monkeypatch, tmp_path):
    db_path = tmp_path / "conductor.sqlite"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_path}")
    conductor_main.engine.dispose()
    conductor_main.engine = conductor_main.create_engine(f"sqlite:///{db_path}", pool_pre_ping=True)
    conductor_main.SessionLocal = conductor_main.sessionmaker(bind=conductor_main.engine)
    with conductor_main.SessionLocal() as db:
        db.execute(conductor_main.text(
            "CREATE TABLE block_store_volumes (id VARCHAR PRIMARY KEY, name VARCHAR, project_id VARCHAR, size_gb INTEGER, status VARCHAR,"
            " backend VARCHAR, host VARCHAR, path VARCHAR, error_message VARCHAR)"))
        db.execute(conductor_main.text(
            "INSERT INTO block_store_volumes (id, name, project_id, size_gb, status, backend, host, path)"
            " VALUES ('v1', 'v1', 'p1', 3, 'migrating', 'lvm', 'stor01', '/dev/vg/vol-1')"))
        db.commit()
    monkeypatch.setattr(conductor_main, "_publish_volume_event", lambda *a, **k: None)
    monkeypatch.setattr(conductor_main, "_row", lambda *a, **k: {"project_id": "p1", "status": "migrating"})


def row(conductor):
    with conductor.SessionLocal() as db:
        return tuple(db.execute(conductor.text("select status, backend, host, path from block_store_volumes where id='v1'")).one())


def test_the_new_backend_path_and_a_cleared_host_are_recorded(monkeypatch, tmp_path):
    make_db(monkeypatch, tmp_path)

    res = conductor_main.handle_update_volume({"volume_id": "v1", "fields": {"status": "in-use", "backend": "ceph", "host": None, "path": "rbd:volumes/vol-1"}})

    assert set(res["updated"]) == {"status", "backend", "host", "path"}
    assert row(conductor_main) == ("in-use", "ceph", None, "rbd:volumes/vol-1")
