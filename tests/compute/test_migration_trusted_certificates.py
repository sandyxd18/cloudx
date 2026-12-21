"""compute_0009 adds trusted_image_certificates; servers made before it trust no list of their own."""
from pathlib import Path

from shared.migrate import upgrade
from sqlalchemy import create_engine, text

from tests.compute.test_migration_keypair_owner import SERVER_COLS, server

ROOT = Path(__file__).resolve().parents[2] / "services"


def test_the_column_is_added_once_and_empty_for_old_servers(tmp_path):
    url = f"sqlite:///{tmp_path / 'compute.sqlite'}"
    upgrade("compute", url, ROOT, "compute_0008")
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(text(f"INSERT INTO compute_servers ({SERVER_COLS}) VALUES {server('aaaaaaaa-1', 'a', 'p1', None)}"))

    upgrade("compute", url, ROOT, "compute_0009")
    upgrade("compute", url, ROOT, "compute_0009")

    with engine.connect() as conn:
        assert conn.execute(text("SELECT trusted_image_certificates FROM compute_servers")).all() == [(None,)]
