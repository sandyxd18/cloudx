"""networking_0013 records the gateway address existing routers use: the shared one, so nothing changes on upgrade."""
import importlib.util
from pathlib import Path

import sqlalchemy as sa
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext

MIGRATION = Path(__file__).resolve().parents[2] / "services/networking/migrations/versions/networking_0013_router_external_ip.py"


def run(engine, step):
    spec = importlib.util.spec_from_file_location("networking_0013", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        getattr(module, step)()


def old_db():
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(sa.text("create table networking_networks (id varchar primary key, gateway_ip varchar)"))
        conn.execute(sa.text("create table networking_subnets (id varchar primary key, network_id varchar, allocation_start varchar)"))
        conn.execute(sa.text("create table networking_routers (id varchar primary key, external_network_id varchar)"))
        conn.execute(sa.text("insert into networking_networks values ('pool', '172.22.0.1'), ('nopool', '172.24.4.1')"))
        conn.execute(sa.text("insert into networking_subnets values ('s1', 'pool', '172.22.0.100'), ('s2', 'nopool', null)"))
        conn.execute(sa.text("insert into networking_routers values ('a', 'pool'), ('b', 'pool'), ('c', 'nopool'), ('d', null)"))
    return engine


def addresses(engine):
    with engine.connect() as conn:
        return dict(conn.execute(sa.text("select id, external_ip from networking_routers")).all())


def test_routers_with_a_gateway_get_the_address_they_use():
    engine = old_db()
    run(engine, "upgrade")

    assert addresses(engine) == {"a": "172.22.0.99", "b": "172.22.0.99", "c": "172.24.4.1", "d": None}


def test_running_the_upgrade_twice_keeps_addresses_set_since():
    engine = old_db()
    run(engine, "upgrade")
    with engine.begin() as conn:   # a router that got its own address after the upgrade
        conn.execute(sa.text("update networking_routers set external_ip = '172.22.0.100' where id = 'b'"))
    run(engine, "upgrade")
    run(engine, "downgrade")

    assert addresses(engine)["b"] == "172.22.0.100"
