"""The migrations of 2.0: load balancers that work stay as they are, monitors say what they always did, and certificates keep their key."""
import importlib.util
from pathlib import Path

import sqlalchemy as sa
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext

VERSIONS = Path(__file__).resolve().parents[2] / "services/load_balancer/migrations/versions"


def run(engine, *names):
    for name in names:
        spec = importlib.util.spec_from_file_location(name, next(VERSIONS.glob(f"{name}_*.py")))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
            module.upgrade()


def rows(engine, sql):
    with engine.connect() as conn:
        return {r[0]: tuple(r[1:]) if len(r) > 2 else r[1] for r in conn.execute(sa.text(sql))}


def insert(conn, table, **values):
    conn.execute(sa.text(f"insert into {table} ({', '.join(values)}) values ({', '.join(':' + k for k in values)})"), values)


def old_db():
    """All migrations before this one, with data of that time."""
    engine = sa.create_engine("sqlite://")
    run(engine, *[f"load_balancer_{n:04}" for n in range(1, 7)])
    with engine.begin() as conn:
        for i, kind, status in (("n", "NLB", "ACTIVE"), ("a", "ALB", "ACTIVE"), ("e", "ALB", "ERROR")):
            insert(conn, "lb_load_balancers", id=i, name=i, project_id="p", lb_type=kind, vip_network_id="net", provisioning_status=status, operating_status="ONLINE",
                   created_at="2026-12-01 00:00:00")
        pools = (("n", "TCP", "HTTP"), ("n", "TCP", "PING"), ("n", "UDP", "TCP"), ("n", "UDP", "PING"), ("a", "HTTP", "HTTP"), ("a", "HTTPS", "HTTP"), ("a", "TCP", "HTTP"),
                 ("a", "HTTP", "PING"), ("a", "HTTP", "TCP"))
        for n, (lb, protocol, kind) in enumerate(pools):
            insert(conn, "lb_pools", id=f"{n}", load_balancer_id=lb, listener_id="l", name="p", protocol=protocol, lb_algorithm="ROUND_ROBIN", created_at="2026-12-01 00:00:00")
            insert(conn, "lb_health_monitors", id=f"{n}", pool_id=f"{n}", type=kind, delay=5, timeout=5, max_retries=3, url_path="/", created_at="2026-12-01 00:00:00")
    return engine


def test_what_works_is_not_applied_again_and_monitors_say_what_they_did():
    engine = old_db()
    run(engine, "load_balancer_0007")
    assert rows(engine, "select id, revision, applied_revision, network_revision from lb_load_balancers") == {"n": (1, 1, 1), "a": (1, 1, 1), "e": (1, 0, 0)}
    assert not any(rows(engine, "select id, managed_security_group from lb_load_balancers").values())
    # PING of an NLB was never a check at all: it stays, and is refused only when somebody sets it anew
    assert list(rows(engine, "select id, type from lb_health_monitors order by id").values()) == ["TCP", "PING", "UDP", "PING", "HTTP", "HTTP", "TCP", "TCP", "TCP"]


def test_a_second_run_changes_nothing():
    engine = old_db()
    run(engine, "load_balancer_0007")
    with engine.begin() as conn:
        conn.execute(sa.text("update lb_load_balancers set revision = 5, provisioning_status = 'ACTIVE'"))
    run(engine, "load_balancer_0007")
    assert rows(engine, "select id, applied_revision from lb_load_balancers") == {"n": 1, "a": 1, "e": 0}


def test_a_certificate_keeps_its_key_until_key_manager_has_it():
    engine = old_db()
    with engine.begin() as conn:
        insert(conn, "lb_certificates", id="c", load_balancer_id="a", name="c", certificate_pem="CERT", private_key_pem="KEY", created_at="2026-12-01 00:00:00")
    run(engine, "load_balancer_0007", "load_balancer_0008", "load_balancer_0008")
    assert rows(engine, "select id, certificate_pem, private_key_pem, container_id, stored from lb_certificates") == {"c": ("CERT", "KEY", None, 0)}
    assert set(rows(engine, "select id, member_tls from lb_pools").values()) == {0}
    with engine.begin() as conn:
        conn.execute(sa.text("update lb_certificates set certificate_pem = null, private_key_pem = null, container_id = 'ctr'"))


def test_an_alb_stays_on_its_one_node():
    engine = old_db()
    run(engine, "load_balancer_0007", "load_balancer_0008")
    with engine.begin() as conn:
        insert(conn, "lb_agent_hosts", host="n1", last_seen="2026-12-01 00:00:00")
    run(engine, "load_balancer_0009", "load_balancer_0009")
    assert set(rows(engine, "select id, topology from lb_load_balancers").values()) == {"SINGLE"} and rows(engine, "select host, standby from lb_agent_hosts") == {"n1": 0}
    assert rows(engine, "select id, host from lb_sides") == rows(engine, "select object_id, host from lb_statistics") == {}
