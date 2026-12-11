"""block_store_0009 adds the replication columns; a volume replicated before it gets its own type as the target type (its
replica is on the LVM of another node), the others none."""
from pathlib import Path

from shared.migrate import upgrade
from sqlalchemy import create_engine, text

ROOT = Path(__file__).resolve().parents[2] / "services"


def test_existing_replicas_get_their_volume_type_as_target_type(tmp_path):
    url = f"sqlite:///{tmp_path / 'bs.sqlite'}"
    upgrade("block_store", url, ROOT, "block_store_0008")
    with create_engine(url).begin() as conn:
        conn.execute(text(
            "INSERT INTO block_store_volumes (id, name, size_gb, status, path, project_id, bootable, multiattach, "
            "replication_status, replication_target, volume_type, created_at) VALUES "
            "('v1', 'a', 1, 'available', '', 'p1', 0, 0, 'synced', 'node-2', 'gp2', '2026-12-01'), "
            "('v2', 'b', 1, 'available', '', 'p1', 0, 0, 'disabled', NULL, 'gp2', '2026-12-01')"))
    upgrade("block_store", url, ROOT)
    with create_engine(url).connect() as conn:
        rows = conn.execute(text("SELECT id, replication_target_type, replication_interval, last_replication_bytes, "
                                 "replication_error FROM block_store_volumes ORDER BY id")).all()
    assert [tuple(r) for r in rows] == [("v1", "gp2", None, None, None), ("v2", None, None, None, None)]
