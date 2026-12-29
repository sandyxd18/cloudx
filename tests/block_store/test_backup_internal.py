"""database-api asks for a backup it did not start itself (its request ended with another process), so without anybody's token."""
from fastapi.testclient import TestClient

from tests.block_store import test_clone

USER, block = test_clone.USER, test_clone.block


def test_a_service_may_ask_for_a_backup(block, monkeypatch):
    svc, db, _ = block
    monkeypatch.setenv("INTERNAL_TOKEN", "between-us")
    b = svc.backup_volume("src", svc.BackupIn(name="b1"), USER, db)
    svc.app.dependency_overrides[svc.get_db] = lambda: db
    try:
        c = TestClient(svc.app)
        assert c.get(f"/backups/{b['id']}", headers={"X-Internal-Token": "between-us"}).json()["status"] == "creating"
        assert c.get(f"/backups/{b['id']}", headers={"X-Internal-Token": "wrong"}).status_code == 401
        assert c.get(f"/backups/{b['id']}").status_code == 401
    finally:
        svc.app.dependency_overrides.pop(svc.get_db)
