"""A volume with a snapshot schedule can be deleted: the schedule refers to its record and goes with it."""
from sqlalchemy import event

from services.conductor.app import main as conductor_main


def test_the_schedule_goes_with_the_volume(monkeypatch, tmp_path):
    c = conductor_main
    engine = c.create_engine(f"sqlite:///{tmp_path}/c.sqlite")
    event.listen(engine, "connect", lambda conn, _: conn.execute("PRAGMA foreign_keys=ON"))
    monkeypatch.setattr(c, "SessionLocal", c.sessionmaker(bind=engine))
    monkeypatch.setattr(c, "_publish_volume_event", lambda *a, **k: None)
    monkeypatch.setattr(c, "_row", lambda *a, **k: {"project_id": "p1"})
    with c.SessionLocal() as db:
        db.execute(c.text("CREATE TABLE block_store_volumes (id VARCHAR PRIMARY KEY)"))
        db.execute(c.text("CREATE TABLE block_store_snapshot_schedules (id VARCHAR PRIMARY KEY, volume_id VARCHAR REFERENCES block_store_volumes(id))"))
        db.execute(c.text("INSERT INTO block_store_volumes VALUES ('v1'), ('v2')"))
        db.execute(c.text("INSERT INTO block_store_snapshot_schedules VALUES ('s1', 'v1'), ('s2', 'v2')"))
        db.commit()
    assert c.handle_delete_volume_record({"volume_id": "v1"})["deleted"] == 1
    with c.SessionLocal() as db:
        assert db.execute(c.text("SELECT id FROM block_store_snapshot_schedules")).scalars().all() == ["s2"]
