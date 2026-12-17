"""compute_0007 makes server names unique per project, also on a cloud that took compute_0006 with 1.0.28."""
from pathlib import Path

import pytest
from shared.migrate import upgrade
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError

from tests.compute.test_migration_keypair_owner import SERVER_COLS, server

ROOT = Path(__file__).resolve().parents[2] / "services"


@pytest.fixture
def url(tmp_path):
    url = f"sqlite:///{tmp_path / 'compute.sqlite'}"
    upgrade("compute", url, ROOT, "compute_0005")
    with create_engine(url).begin() as conn:
        conn.execute(text(f"INSERT INTO compute_servers ({SERVER_COLS}) VALUES {server('s1', 'a', 'p1', None)}"))
    upgrade("compute", url, ROOT, "compute_0007")
    return url


def test_two_projects_may_then_use_one_server_name_and_one_project_may_not(url):
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(text(f"INSERT INTO compute_servers ({SERVER_COLS}) VALUES {server('s5', 'a', 'p2', None)}"))
    with pytest.raises(IntegrityError), engine.begin() as conn:
        conn.execute(text(f"INSERT INTO compute_servers ({SERVER_COLS}) VALUES {server('s6', 'a', 'p1', None)}"))


def test_running_it_again_changes_nothing(url):
    upgrade("compute", url, ROOT, "compute_0007")
    with create_engine(url).connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM compute_servers")).scalar() == 1


def test_a_cloud_on_1_0_28_gets_server_names_per_project_from_compute_0007(tmp_path):
    """1.0.28 ships compute_0006 alone: server names stay cloud-wide there, and compute_0007 changes them on 2.0."""
    url = f"sqlite:///{tmp_path / 'c.sqlite'}"
    upgrade("compute", url, ROOT, "compute_0006")
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(text(f"INSERT INTO compute_servers ({SERVER_COLS}) VALUES {server('s1', 'a', 'p1', None)}"))
    with pytest.raises(IntegrityError), engine.begin() as conn:
        conn.execute(text(f"INSERT INTO compute_servers ({SERVER_COLS}) VALUES {server('s2', 'a', 'p2', None)}"))

    upgrade("compute", url, ROOT, "compute_0007")
    with engine.begin() as conn:
        conn.execute(text(f"INSERT INTO compute_servers ({SERVER_COLS}) VALUES {server('s2', 'a', 'p2', None)}"))
