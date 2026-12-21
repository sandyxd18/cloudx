"""networking_0014 adds dns_domain to networks; running it twice, or on a database that has it, changes nothing."""
import importlib.util
from pathlib import Path

import sqlalchemy as sa
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext

MIGRATION = Path(__file__).resolve().parents[2] / "services/networking/migrations/versions/networking_0014_network_dns_domain.py"


def run(engine):
    spec = importlib.util.spec_from_file_location("networking_0014", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        module.upgrade()


def test_existing_networks_have_no_domain():
    engine = sa.create_engine("sqlite://", poolclass=sa.pool.StaticPool)
    with engine.begin() as conn:
        conn.execute(sa.text("create table networking_networks (id varchar primary key, name varchar)"))
        conn.execute(sa.text("insert into networking_networks values ('n1', 'net')"))
    run(engine)
    run(engine)
    with engine.connect() as conn:
        assert conn.execute(sa.text("select id, dns_domain from networking_networks")).all() == [("n1", None)]
