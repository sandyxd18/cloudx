"""block_store_0004 adds the key column to a table that already holds backups: those rows are of unencrypted volumes (every
backup made before the revision) and must come out with a NULL key, whether the column is new or already there."""
import importlib.util
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext

MIGRATION = Path(__file__).resolve().parents[2] / "services/block_store/migrations/versions/block_store_0004_backup_encryption_key.py"


@pytest.fixture
def old_db():
    """The backups table as block_store_0003 left it, with two backups in it."""
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(sa.text("create table block_store_backups (id varchar primary key, name varchar, volume_id varchar, status varchar)"))
        conn.execute(sa.text("insert into block_store_backups values ('b1', 'old-1', 'v1', 'available'), ('b2', 'old-2', 'v2', 'error')"))
    return engine


def _migration():
    spec = importlib.util.spec_from_file_location("block_store_0004", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run(engine, step):
    with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        getattr(_migration(), step)()


def _columns(engine):
    return {c["name"] for c in sa.inspect(engine).get_columns("block_store_backups")}


def test_existing_backups_get_a_null_key_and_keep_their_data(old_db):
    _run(old_db, "upgrade")

    assert "encryption_key_id" in _columns(old_db)
    with old_db.connect() as conn:
        rows = conn.execute(sa.text("select id, name, status, encryption_key_id from block_store_backups order by id")).all()
    assert [tuple(r) for r in rows] == [("b1", "old-1", "available", None), ("b2", "old-2", "error", None)]


def test_running_the_upgrade_twice_does_not_fail_or_touch_a_key(old_db):
    _run(old_db, "upgrade")
    with old_db.begin() as conn:
        conn.execute(sa.text("update block_store_backups set encryption_key_id='sec-1' where id='b1'"))

    _run(old_db, "upgrade")

    with old_db.connect() as conn:
        assert conn.execute(sa.text("select encryption_key_id from block_store_backups where id='b1'")).scalar() == "sec-1"


def test_downgrade_removes_the_column_and_keeps_the_backups(old_db):
    _run(old_db, "upgrade")
    _run(old_db, "downgrade")

    assert "encryption_key_id" not in _columns(old_db)
    with old_db.connect() as conn:
        assert conn.execute(sa.text("select count(*) from block_store_backups")).scalar() == 2
