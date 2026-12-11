"""block_store_0007 makes names unique per project on a database that has data: the snapshots take their volume's
project, the same name can then be used in another project, and the same project still refuses a second one."""
from pathlib import Path

import pytest
from shared.migrate import upgrade
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError

ROOT = Path(__file__).resolve().parents[2] / "services"


@pytest.fixture
def url(tmp_path):
    url = f"sqlite:///{tmp_path / 'bs.sqlite'}"
    upgrade("block_store", url, ROOT, "block_store_0006")
    with create_engine(url).begin() as conn:
        conn.execute(text("INSERT INTO block_store_volumes (id, name, size_gb, status, path, project_id, bootable, multiattach, "
                          "replication_status, created_at) VALUES ('v1', 'data', 1, 'available', '', 'p1', 0, 0, 'disabled', '2026-12-01'), "
                          "('v0', 'old', 1, 'available', '', NULL, 0, 0, 'disabled', '2026-12-01')"))
        conn.execute(text("INSERT INTO block_store_snapshots (id, name, volume_id, size_gb, status, path, created_at) VALUES "
                          "('s1', 'snap', 'v1', 1, 'available', '', '2026-12-01'), ('s0', 'gone', 'vx', 1, 'available', '', '2026-12-01')"))
    upgrade("block_store", url, ROOT, "block_store_0007")   # 0008 replaces the consistency group tables
    return url


def test_snapshots_take_the_project_of_their_volume(url):
    with create_engine(url).connect() as conn:
        rows = dict(conn.execute(text("SELECT id, project_id FROM block_store_snapshots")).all())
    assert rows == {"s1": "p1", "s0": None}   # a snapshot whose volume is gone stays for admins


@pytest.mark.parametrize("table,columns,values", [
    ("block_store_volumes", "id, name, size_gb, status, path, project_id, bootable, multiattach, replication_status",
     "'{id}', 'data', 1, 'available', '', '{p}', 0, 0, 'disabled'"),
    ("block_store_snapshots", "id, name, volume_id, size_gb, status, path, project_id", "'{id}', 'snap', 'v1', 1, 'available', '', '{p}'"),
    ("block_store_consistency_groups", "id, name, status, project_id", "'{id}', 'grp', 'available', '{p}'"),
    ("block_store_cgsnapshots", "id, name, consistency_group_id, status, project_id", "'{id}', 'cgs', 'g', 'available', '{p}'"),
])
def test_a_name_is_free_in_another_project_and_taken_in_the_same(url, table, columns, values):
    engine = create_engine(url)
    insert = f"INSERT INTO {table} ({columns}, created_at) VALUES ({{}}, '2026-12-01')"
    with engine.begin() as conn:   # p1 may already hold the name (v1, s1): other projects may use it too
        conn.execute(text(insert.format(values.format(id="b", p="p2"))))
        conn.execute(text(insert.format(values.format(id="c", p="p9"))))
    with pytest.raises(IntegrityError), engine.begin() as conn:
        conn.execute(text(insert.format(values.format(id="d", p="p9"))))


def test_running_it_again_changes_nothing(url):
    upgrade("block_store", url, ROOT, "block_store_0007")   # 0008 replaces the consistency group tables
    with create_engine(url).connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM block_store_snapshots")).scalar() == 2
