"""The tables that the migrations make are those of the models, also when a migration runs twice."""
import importlib.util
from pathlib import Path

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from services.ha.app.models import Base

VERSIONS = Path(__file__).parents[2] / "services" / "ha" / "migrations" / "versions"


def run(engine, name):
    spec = importlib.util.spec_from_file_location(name, next(VERSIONS.glob(f"{name}_*.py")))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        module.upgrade()


def test_the_tables_are_those_of_the_models_and_an_open_recovery_is_closed(tmp_path):
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'm.sqlite'}")
    for n in range(1, 5):
        run(engine, f"ha_000{n}")
    with engine.begin() as conn:
        for rid, status in (("a", "running"), ("b", "done")):
            conn.execute(sa.text("insert into ha_recoveries (id, host, server_id, status, started_at) values (:i, 'h', 's', :s, '2026-01-01')"), {"i": rid, "s": status})
    for name in ("ha_0005", "ha_0005", "ha_0006", "ha_0006", "ha_0007", "ha_0007"):
        run(engine, name)
    look = sa.inspect(engine)
    for table in Base.metadata.sorted_tables:
        assert {c.name for c in table.columns} == {c["name"] for c in look.get_columns(table.name)}, table.name
    with engine.connect() as conn:
        assert dict(conn.execute(sa.text("select id, status from ha_recoveries")).all()) == {"a": "failed", "b": "done"}
