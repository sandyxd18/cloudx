"""dns_0002: users' zones of before keep being served and are marked as such; running it twice changes nothing."""
import importlib.util
from pathlib import Path

import sqlalchemy as sa
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext

VERSIONS = Path(__file__).resolve().parents[2] / "services/dns/migrations/versions"


def run(engine, name, step="upgrade"):
    spec = importlib.util.spec_from_file_location(name, next(VERSIONS.glob(f"{name}_*.py")))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        getattr(module, step)()


def test_zones_of_before(tmp_path):
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'd.sqlite'}")
    run(engine, "dns_0001")
    with engine.begin() as conn:
        for name, kind in (("example.com", "user"), ("cloud.lab", "platform")):
            conn.execute(sa.text("insert into dns_zones (id, name, kind, scope, email, ttl, serial, status, created_at) values (:n, :n, :k, 'public', '', 300, 1, 'ACTIVE', '2026-01-01')"), {"n": name, "k": kind})
    run(engine, "dns_0002")
    with engine.begin() as conn:
        assert dict(conn.execute(sa.text("select name, proof from dns_zones")).all()) == {"example.com": "legacy", "cloud.lab": None}
        conn.execute(sa.text("update dns_zones set proof = null"))
    run(engine, "dns_0002")
    with engine.connect() as conn:
        assert conn.execute(sa.text("select count(*) from dns_zones where proof is not null")).scalar() == 0
    run(engine, "dns_0002", "downgrade")
    assert "proof" not in {c["name"] for c in sa.inspect(engine).get_columns("dns_zones")}
