"""dns_0003: what the models need, and common suffixes that no project can take; twice changes nothing."""
import sqlalchemy as sa

from tests.dns.test_migration_dns_0002 import run


def test_the_tables_are_those_of_the_models(tmp_path, dns):
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'm.sqlite'}")
    for step in ("dns_0001", "dns_0002", "dns_0003", "dns_0003", "dns_0004", "dns_0004"):
        run(engine, step)
    insp = sa.inspect(engine)
    for table in dns.m.Base.metadata.sorted_tables:
        assert {c.name for c in table.columns} == {c["name"] for c in insp.get_columns(table.name)}, table.name
    with engine.begin() as conn:
        rows = conn.execute(sa.text("select pattern from dns_blacklists")).scalars().all()
        assert {"co.id", "com.au", "co.uk"} <= set(rows) and len(rows) == len(set(rows))
        conn.execute(sa.text("delete from dns_blacklists where pattern = 'co.id'"))
    run(engine, "dns_0003")
    with engine.connect() as conn:   # what an admin took out does not come back
        assert conn.execute(sa.text("select count(*) from dns_blacklists where pattern = 'co.id'")).scalar() == 0
