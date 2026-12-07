"""block_store_0005: snapshots know the schedule that took them; records the old scheduler wrote without a snapshot say so."""
import importlib.util
from pathlib import Path

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

MIGRATION = Path(__file__).resolve().parents[2] / "services/block_store/migrations/versions/block_store_0005_snapshot_schedule.py"


def test_the_column_is_added_and_records_without_a_snapshot_become_errors():
    spec = importlib.util.spec_from_file_location("block_store_0005", MIGRATION)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(sa.text("CREATE TABLE block_store_snapshots (id TEXT PRIMARY KEY, name TEXT, status TEXT, path TEXT)"))
        for row in (("fake", "auto-snap-x-1", "available", ""), ("named", "auto-snap-x-2", "available", "/dev/vg/s"),
                    ("mine", "mine", "available", ""), ("busy", "auto-snap-x-3", "creating", "")):
            conn.execute(sa.text("INSERT INTO block_store_snapshots VALUES (:a,:b,:c,:d)"), dict(zip("abcd", row)))
        m.op = Operations(MigrationContext.configure(conn))
        m.upgrade()
        m.upgrade()
        rows = conn.execute(sa.text("SELECT id, status, schedule_id FROM block_store_snapshots")).all()
    assert {r[0]: r[1] for r in rows} == {"fake": "error", "named": "available", "mine": "available", "busy": "creating"}
    assert all(r[2] is None for r in rows)
