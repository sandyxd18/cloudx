"""The events of the conductor say whose resource it is, and are sent only when something changed."""
import pytest

from services.conductor.app import main as conductor


@pytest.fixture
def sent(monkeypatch, tmp_path):
    engine = conductor.make_engine(f"sqlite:///{tmp_path / 'c.sqlite'}")
    monkeypatch.setattr(conductor, "engine", engine)
    monkeypatch.setattr(conductor, "SessionLocal", conductor.sessionmaker(bind=engine))
    with engine.begin() as db:
        for ddl in ("compute_servers (id, project_id, status, host, error_message, resize_pending_since)",
                    "block_store_volumes (id, project_id, status, attached_to_server_id, error_message)",
                    "block_store_snapshot_schedules (id, volume_id)",
                    "block_store_backups (id, project_id, volume_id, status, object_key, error_message)"):
            db.execute(conductor.text(f"CREATE TABLE {ddl}"))
        db.execute(conductor.text("INSERT INTO compute_servers (id, project_id, status) VALUES ('s1', 'p1', 'ACTIVE')"))
        db.execute(conductor.text("INSERT INTO block_store_volumes (id, project_id, status) VALUES ('v1', 'p1', 'available')"))
        db.execute(conductor.text("INSERT INTO block_store_backups (id, project_id, volume_id, status) VALUES ('b1', 'p1', 'v1', 'creating')"))
    events = []
    monkeypatch.setattr(conductor.rpc_client, "publish_event", lambda name, payload: events.append((name, payload)))
    return events


def test_a_backup_event_names_the_backup_its_volume_and_its_project(sent):
    conductor.handle_update_backup({"backup_id": "b1", "fields": {"status": "available"}})
    conductor.handle_mark_backup_error({"backup_id": "b1", "error_message": "no space"})
    whose = {"backup_id": "b1", "volume_id": "v1", "project_id": "p1"}
    assert sent == [("backup.update", {**whose, "status": "available"}),
                    ("backup.update", {**whose, "status": "error", "error_message": "no space"})]


def test_a_resource_is_deleted_once(sent):
    for _ in range(2):
        conductor.handle_delete_volume_record({"volume_id": "v1"})
        conductor.handle_delete_server_record({"server_id": "s1"})
    assert [(n, p["project_id"]) for n, p in sent] == [("volume.delete", "p1"), ("volume.delete.end", "p1"),
                                                       ("server.delete", "p1"), ("compute.instance.delete.end", "p1")]


def test_a_change_of_something_that_is_gone_is_no_event(sent):
    conductor.handle_update_volume({"volume_id": "gone", "fields": {"status": "available"}})
    conductor.handle_mark_volume_error({"volume_id": "gone"})
    conductor.handle_update_server({"server_id": "gone", "fields": {"status": "ACTIVE"}})
    conductor.handle_mark_server_error({"server_id": "gone"})
    conductor.handle_update_backup({"backup_id": "gone", "fields": {"status": "available"}})
    conductor.handle_mark_backup_error({"backup_id": "gone"})
    assert sent == []


def test_a_volume_that_a_server_gets_is_marked_as_used_by_a_server(sent):
    with conductor.engine.begin() as db:
        db.execute(conductor.text("ALTER TABLE block_store_volumes ADD COLUMN used_by"))
    used = lambda: conductor.engine.connect().execute(conductor.text("SELECT used_by FROM block_store_volumes")).scalar()   # noqa: E731
    conductor.handle_update_volume({"volume_id": "v1", "fields": {"status": "available"}})
    assert used() is None
    conductor.handle_update_volume({"volume_id": "v1", "fields": {"status": "in-use", "attached_to_server_id": "s1"}})
    assert used() == "server"
