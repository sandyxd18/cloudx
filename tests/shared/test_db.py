from pathlib import Path

import pytest
from shared.db import get_db_url, make_engine


def test_get_db_url_with_env(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://user:pass@localhost:5432/testdb")
    assert get_db_url("mydb") == "postgresql+psycopg://user:pass@localhost:5432/testdb"


def test_get_db_url_unset_raises(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("CLOUDX_ALLOW_DEFAULT_DB", raising=False)
    with pytest.raises(RuntimeError, match="Database configuration error"):
        get_db_url("mydb")


def test_get_db_url_unset_with_opt_in(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("CLOUDX_ALLOW_DEFAULT_DB", "1")
    assert get_db_url("cloudx_test") == "postgresql+psycopg://cloudx:cloudx@127.0.0.1:5432/cloudx_test"


def test_a_process_keeps_one_connection_and_opens_more_when_it_needs_them():
    pool = make_engine("postgresql+psycopg2://a:b@127.0.0.1:1/x").pool
    assert (pool.size(), pool._max_overflow) == (1, 14)
    assert make_engine("postgresql+psycopg2://a:b@127.0.0.1:1/x", most=20).pool._max_overflow == 19


def test_every_service_takes_its_engine_from_here():
    """A pool of its own would keep five connections in each of some fifty processes."""
    services = Path(__file__).resolve().parents[2] / "services"
    own = [str(f.relative_to(services)) for f in services.glob("**/*.py")
           if "migrations" not in f.parts and "node_modules" not in f.parts and "create_engine(" in f.read_text()]
    assert own == ["shared/db.py"]
