"""compute_0008 adds reservation_id and launch_index; a server made before it was launched alone, as number 0."""
from pathlib import Path

from shared.migrate import upgrade
from sqlalchemy import create_engine, inspect, text

from tests.compute.test_migration_keypair_owner import SERVER_COLS, server

ROOT = Path(__file__).resolve().parents[2] / "services"


def test_existing_servers_get_index_0_and_a_reservation_of_their_own(tmp_path):
    url = f"sqlite:///{tmp_path / 'compute.sqlite'}"
    upgrade("compute", url, ROOT, "compute_0007")
    engine = create_engine(url)
    with engine.begin() as conn:
        for sid, name in (("aaaaaaaa-1", "a"), ("bbbbbbbb-2", "b")):
            conn.execute(text(f"INSERT INTO compute_servers ({SERVER_COLS}) VALUES {server(sid, name, 'p1', None)}"))

    upgrade("compute", url, ROOT, "compute_0008")
    upgrade("compute", url, ROOT, "compute_0008")

    with engine.connect() as conn:
        rows = conn.execute(text("SELECT id, launch_index, reservation_id FROM compute_servers ORDER BY id")).all()
    assert rows == [("aaaaaaaa-1", 0, "r-aaaaaaaa"), ("bbbbbbbb-2", 0, "r-bbbbbbbb")]
    assert "ix_compute_servers_reservation_id" in {i["name"] for i in inspect(engine).get_indexes("compute_servers")}
