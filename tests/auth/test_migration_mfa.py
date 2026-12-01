"""auth_0010 adds the MFA columns to a users table that already has users: they come out with MFA off."""
import importlib.util
from pathlib import Path

import sqlalchemy as sa
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext

MIGRATION = Path(__file__).resolve().parents[2] / "services/auth/migrations/versions/auth_0010_user_mfa.py"


def run(engine, step):
    spec = importlib.util.spec_from_file_location("auth_0010", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        getattr(module, step)()


def old_db():
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(sa.text("create table auth_users (id varchar primary key, username varchar)"))
        conn.execute(sa.text("insert into auth_users values ('u1', 'old-user')"))
    return engine


def test_existing_users_get_mfa_off_and_keep_their_data():
    engine = old_db()
    run(engine, "upgrade")

    with engine.connect() as conn:
        row = conn.execute(sa.text("select username, mfa_enabled, mfa_secret_id, mfa_recovery, mfa_last_step, mfa_failures, mfa_locked_until from auth_users")).one()
    assert tuple(row) == ("old-user", 0, None, None, None, 0, None)


def test_running_the_upgrade_twice_changes_nothing_and_the_downgrade_keeps_the_rows():
    engine = old_db()
    run(engine, "upgrade")
    run(engine, "upgrade")
    run(engine, "downgrade")

    assert "mfa_enabled" not in {c["name"] for c in sa.inspect(engine).get_columns("auth_users")}
    with engine.connect() as conn:
        assert conn.execute(sa.text("select count(*) from auth_users")).scalar() == 1
