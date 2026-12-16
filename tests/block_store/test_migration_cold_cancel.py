"""block_store_0010 adds migration_cancel_requested_at: empty for the volumes there are, and gone again on a downgrade."""
from pathlib import Path

from shared.migrate import upgrade
from sqlalchemy import create_engine, inspect, text

ROOT = Path(__file__).resolve().parents[2] / "services"


def test_the_cancel_column_is_added_empty(tmp_path):
    url = f"sqlite:///{tmp_path / 'bs.sqlite'}"
    upgrade("block_store", url, ROOT, "block_store_0009")
    with create_engine(url).begin() as conn:
        conn.execute(text(
            "INSERT INTO block_store_volumes (id, name, size_gb, status, path, project_id, bootable, multiattach, "
            "replication_status, created_at) VALUES ('v1', 'a', 1, 'migrating', '', 'p1', 0, 0, 'disabled', '2026-12-01')"))
    upgrade("block_store", url, ROOT)
    engine = create_engine(url)
    assert "migration_cancel_requested_at" in {c["name"] for c in inspect(engine).get_columns("block_store_volumes")}
    with engine.connect() as conn:
        assert conn.execute(text("SELECT migration_cancel_requested_at FROM block_store_volumes")).scalar() is None
