"""block_store_0008 turns consistency groups into volume groups on a database that has them: two group types, the old
groups of type `consistency`, members by volumes.group_id (the oldest group wins a volume that was in two, a volume that
is gone is dropped), group snapshots and their member snapshots linked by column, and a `groups` quota."""
import json
from pathlib import Path

import pytest
from shared.migrate import upgrade
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError

ROOT = Path(__file__).resolve().parents[2] / "services"


def _volume(vid, name, vtype, project="p1"):
    return (f"('{vid}', '{name}', 1, 'available', '', '{project}', 0, 0, 'disabled', '{vtype}', '2026-12-01')")


@pytest.fixture
def url(tmp_path):
    url = f"sqlite:///{tmp_path / 'bs.sqlite'}"
    upgrade("block_store", url, ROOT, "block_store_0007")
    with create_engine(url).begin() as conn:
        conn.execute(text("INSERT INTO block_store_volumes (id, name, size_gb, status, path, project_id, bootable, multiattach, "
                          "replication_status, volume_type, created_at) VALUES "
                          + ", ".join([_volume("v1", "a", "gp2"), _volume("v2", "b", "ceph"), _volume("v3", "c", "gp2")])))
        conn.execute(text("INSERT INTO block_store_consistency_groups (id, name, status, project_id, volume_ids, created_at) VALUES "
                          f"('g1', 'old', 'available', 'p1', '{json.dumps(['v1', 'v2', 'gone'])}', '2026-12-01'), "
                          f"('g2', 'new', 'available', 'p1', '{json.dumps(['v2', 'v3'])}', '2026-12-02'), "
                          "('g3', 'empty', 'available', 'p1', NULL, '2026-12-03')"))
        conn.execute(text("INSERT INTO block_store_cgsnapshots (id, name, consistency_group_id, status, project_id, created_at) "
                          "VALUES ('c1', 'snap', 'g1', 'available', 'p1', '2026-12-04')"))
        conn.execute(text("INSERT INTO block_store_snapshots (id, name, volume_id, size_gb, status, path, project_id, created_at) "
                          "VALUES ('c1-v1', 'cgsnap-1', 'v1', 1, 'available', 'p', 'p1', '2026-12-04'), "
                          "('s9', 'plain', 'v1', 1, 'available', 'p', 'p1', '2026-12-04')"))
    upgrade("block_store", url, ROOT)
    return url


def _rows(url, sql):
    with create_engine(url).connect() as conn:
        return conn.execute(text(sql)).all()


def test_two_group_types_and_old_groups_are_consistency_groups(url):
    types = {name: json.loads(specs) for name, specs in _rows(url, "SELECT name, specs FROM block_store_group_types")}
    assert types == {"default": {"consistent_snapshot": False}, "consistency": {"consistent_snapshot": True}}
    rows = _rows(url, "SELECT g.id, t.name, g.volume_types FROM block_store_groups g "
                      "JOIN block_store_group_types t ON t.id = g.group_type_id ORDER BY g.id")
    assert [(gid, tname) for gid, tname, _ in rows] == [("g1", "consistency"), ("g2", "consistency"), ("g3", "consistency")]
    allowed = {gid: sorted(json.loads(vt)) for gid, _, vt in rows}
    assert allowed["g1"] == ["ceph", "gp2"] and allowed["g2"] == ["gp2"]   # v2 stayed in g1
    assert allowed["g3"] == ["ceph", "gp2"]   # a group without members allows the types in use


def test_the_oldest_group_keeps_a_volume_that_was_in_two(url):
    assert dict(_rows(url, "SELECT id, group_id FROM block_store_volumes")) == {"v1": "g1", "v2": "g1", "v3": "g2"}


def test_group_snapshots_and_their_members_are_linked_by_column(url):
    assert _rows(url, "SELECT id, group_id, name FROM block_store_group_snapshots") == [("c1", "g1", "snap")]
    assert dict(_rows(url, "SELECT id, group_snapshot_id FROM block_store_snapshots")) == {"c1-v1": "c1", "s9": None}


def test_the_old_tables_are_gone_and_a_groups_quota_exists(url):
    tables = {r[0] for r in _rows(url, "SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert "block_store_consistency_groups" not in tables and "block_store_cgsnapshots" not in tables
    with create_engine(url).begin() as conn:
        conn.execute(text("INSERT INTO block_store_volume_quotas (project_id, volumes, gigabytes, snapshots, created_at) "
                          "VALUES ('p1', 1, 1, 1, '2026-12-05')"))
    assert _rows(url, "SELECT groups FROM block_store_volume_quotas") == [(10,)]


def test_group_names_stay_unique_per_project(url):
    insert = ("INSERT INTO block_store_groups (id, name, status, project_id, group_type_id, volume_types, created_at) "
              "VALUES ('{id}', 'old', 'available', '{p}', 't', '[]', '2026-12-05')")
    with create_engine(url).begin() as conn:
        conn.execute(text(insert.format(id="g8", p="p2")))
    with pytest.raises(IntegrityError), create_engine(url).begin() as conn:
        conn.execute(text(insert.format(id="g9", p="p1")))


def test_running_it_again_changes_nothing(url):
    upgrade("block_store", url, ROOT)
    assert len(_rows(url, "SELECT id FROM block_store_groups")) == 3
    assert len(_rows(url, "SELECT id FROM block_store_group_types")) == 2
