"""networking_0012 records the OVN name of networks and routers that exist: their name, which is what their OVN objects
are called (networks and routers cannot be renamed)."""
import importlib.util
from pathlib import Path

import sqlalchemy as sa
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext

MIGRATION = Path(__file__).resolve().parents[2] / "services/networking/migrations/versions/networking_0012_ovn_names.py"


def run(engine, step):
    spec = importlib.util.spec_from_file_location("networking_0012", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        getattr(module, step)()


def old_db():
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        for table in ("networking_networks", "networking_routers"):
            conn.execute(sa.text(f"create table {table} (id varchar primary key, name varchar)"))
        conn.execute(sa.text("insert into networking_networks values ('n1', 'web'), ('n2', 'public-net')"))
        conn.execute(sa.text("insert into networking_routers values ('r1', 'r1')"))
    return engine


def rows(engine, table):
    with engine.connect() as conn:
        return sorted(tuple(r) for r in conn.execute(sa.text(f"select id, name, ovn_name from {table}")))


def test_existing_networks_and_routers_keep_their_name_in_ovn():
    engine = old_db()
    run(engine, "upgrade")

    assert rows(engine, "networking_networks") == [("n1", "web", "web"), ("n2", "public-net", "public-net")]
    assert rows(engine, "networking_routers") == [("r1", "r1", "r1")]


def test_running_the_upgrade_twice_changes_nothing():
    engine = old_db()
    run(engine, "upgrade")
    with engine.begin() as conn:   # a network made after the upgrade, named by its id
        conn.execute(sa.text("insert into networking_networks values ('n3', 'new', 'net-n3')"))
    run(engine, "upgrade")
    run(engine, "downgrade")

    assert rows(engine, "networking_networks")[-1] == ("n3", "new", "net-n3")
