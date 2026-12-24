"""Every share keeps the export number it got: a mounted NFS client identifies the share by it."""
import importlib
import importlib.util
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from fastapi.testclient import TestClient

from shared.auth_middleware import require_auth, require_internal
from shared.ganesha_cfg import refused, render

VERSIONS = Path(__file__).resolve().parents[2] / "services/file_store/migrations/versions"


@pytest.fixture
def fs(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'fs.sqlite'}")
    monkeypatch.setenv("FILE_STORE_HOST", "node1")
    import services.file_store.app.main as m
    m = importlib.reload(m)
    m.Base.metadata.create_all(bind=m.engine)
    with m.SessionLocal() as db:
        for n in ("n1", "n2"):
            db.add(m.ShareNetwork(id=n, name=n, project_id="p1", network_id="x", host="node1", status="active"))
        db.commit()
    m.app.dependency_overrides[require_auth] = lambda: {"project_id": "p1", "role": "member"}
    m.app.dependency_overrides[require_internal] = lambda: None
    c = TestClient(m.app)
    c.m = m
    return c


def share(c, name, net="n1"):
    r = c.post("/shares", json={"name": name, "size_gb": 1, "share_network_id": net})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def numbers(c):
    return {s["id"]: s["export_id"] for s in c.get("/internal/fs-agent/node1").json()["shares"]}


def test_a_number_is_kept_and_never_used_again(fs):
    a, b = share(fs, "a"), share(fs, "b")
    assert numbers(fs) == {a: 1, b: 2}

    fs.delete(f"/shares/{b}")
    fs.post("/internal/fs-agent/node1/report", json={"shares": {b: "deleted"}})

    c = share(fs, "c")
    assert numbers(fs) == {a: 1, c: 3}   # 2 would hand a client that still has b mounted the files of c


def test_each_share_network_counts_on_its_own(fs):
    assert numbers(fs) == {}
    a, b = share(fs, "a"), share(fs, "b", "n2")
    assert numbers(fs) == {a: 1, b: 1}


def test_a_refused_name_takes_nothing_away(fs):
    share(fs, "a")
    assert fs.post("/shares", json={"name": "a", "size_gb": 1, "share_network_id": "n1"}).status_code == 409
    assert sorted(numbers(fs).values()) == [1]


def test_a_share_made_by_an_older_api_gets_a_number_when_the_worker_asks(fs):
    a = share(fs, "a")
    with fs.m.SessionLocal() as db:
        db.add(fs.m.Share(id="old", name="old", project_id="p1", share_network_id="n1", size_gb=1))
        db.commit()

    assert numbers(fs) == {a: 1, "old": 2} == numbers(fs)


def test_a_share_network_out_of_numbers_says_so(fs):
    with fs.m.SessionLocal() as db:
        db.get(fs.m.ShareNetwork, "n1").last_export_id = 65535   # ganesha: 16 bits
        db.commit()
    r = fs.post("/shares", json={"name": "a", "size_gb": 1, "share_network_id": "n1"})
    assert r.status_code == 409 and "share network" in r.json()["detail"]


# --- the ganesha config

def two(**kw):
    return [{"id": "b", "path": "/m/b", "rules": [{"to": "10.0.0.5/32", "level": "rw"}], "export_id": 1},
            {"id": "a", "path": "/m/a", "rules": [], "export_id": 7, **kw}]


def test_the_config_uses_the_numbers_of_the_shares():
    cfg = render("10.0.0.9", two())
    assert cfg.index("Export_Id = 1;") < cfg.index('Pseudo = "/b"') < cfg.index("Export_Id = 7;") < cfg.index('Pseudo = "/a"')


def test_ganesha_names_what_it_refuses_by_line():
    cfg = render("10.0.0.9", two())
    lines = cfg.splitlines()
    first, second = [i for i, ln in enumerate(lines, 1) if ln == "EXPORT {"]
    log = "24/12/2026 16:22:17 : epoch 6b2d46ab : comp01 : nfs-ganesha-1[sigmgr] config_errs_to_log :CONFIG :CRIT :Config File (/s/ganesha.conf:{}): {}\n"

    assert refused(cfg, "") == set()
    assert refused(cfg, log.format(second, "1 validation errors in block EXPORT") + log.format(second, "Errors processing block (EXPORT)")) == {"a"}
    assert refused(cfg, log.format(first + 7, "1 validation errors in block FSAL")) == {"b"}   # a block inside the export
    assert refused(cfg, log.format(2, "1 validation errors in block NFS_CORE_PARAM")) == {"a", "b"}   # not of one export: none is certain
    assert refused(cfg, "x :CONFIG :WARN :A protocol is specified for a CLIENT block that is not enabled, fixing up\n") == set()


# --- the migration

def run(engine, name, step="upgrade"):
    spec = importlib.util.spec_from_file_location(name, next(VERSIONS.glob(f"{name}_*.py")))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        getattr(module, step)()


def test_shares_of_before_get_the_numbers_ganesha_gave_them(tmp_path):
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'm.sqlite'}")
    run(engine, "file_store_0001")
    run(engine, "file_store_0002")
    with engine.begin() as conn:
        for n in ("n1", "n2", "empty"):
            conn.execute(sa.text("insert into fs_share_networks (id, name, project_id, network_id, host, status, created_at) values (:n, :n, 'p', 'x', 'h', 'active', '2026-01-01')"), {"n": n})
        for sid, net, status, ready in (("c", "n1", "available", "2026-01-01"), ("a", "n1", "error", None), ("b", "n1", "extending", "2026-01-01"),
                                        ("0", "n1", "deleting", "2026-01-01"), ("d", "n2", "available", "2026-01-01")):
            conn.execute(sa.text("insert into fs_shares (id, name, project_id, share_network_id, size_gb, status, ready_at, created_at) values (:i, :i, 'p', :n, 1, :s, :r, '2026-01-01')"),
                         {"i": sid, "n": net, "s": status, "r": ready})

    run(engine, "file_store_0003")
    with engine.begin() as conn:
        # the worker numbered what it served, in the order of the ids: b, c. The others come after them.
        assert dict(conn.execute(sa.text("select id, export_id from fs_shares")).all()) == {"b": 1, "c": 2, "0": 3, "a": 4, "d": 1}
        assert dict(conn.execute(sa.text("select id, last_export_id from fs_share_networks")).all()) == {"n1": 4, "n2": 1, "empty": 0}
        conn.execute(sa.text("update fs_shares set export_id = 9 where id = 'c'"))
        conn.execute(sa.text("update fs_share_networks set last_export_id = 9 where id = 'n1'"))

    run(engine, "file_store_0003")   # twice: nothing is numbered again
    with engine.connect() as conn:
        assert conn.execute(sa.text("select export_id from fs_shares where id = 'c'")).scalar() == 9
