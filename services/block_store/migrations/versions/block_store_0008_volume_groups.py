"""consistency groups become volume groups with group types

Revision ID: block_store_0008
Revises: block_store_0007
Create Date: 2026-12-11

New: block_store_group_types (two rows: `default`, consistent_snapshot false, and `consistency`, true),
block_store_groups, block_store_group_snapshots, volumes.group_id, snapshots.group_snapshot_id, quotas.groups.

The data of block_store_consistency_groups and block_store_cgsnapshots moves over and the old tables go:
- every old group is of type `consistency`; it allows the volume types of its members (the types in use when it has none);
- a member is a volume whose group_id names the group. A volume in several groups stays in the oldest, the others are
  logged; ids of volumes that are gone are dropped;
- a group snapshot keeps its id; its member snapshots (named `<group snapshot id>-<volume id>`) get group_snapshot_id.

The downgrade rebuilds the old tables from the new ones.
"""
import json
import logging
import uuid
from datetime import datetime, timezone

from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect, text

revision = "block_store_0008"
down_revision = "block_store_0007"
branch_labels = None
depends_on = None

log = logging.getLogger("alembic.block_store_0008")

OLD_GROUPS, OLD_SNAPS = "block_store_consistency_groups", "block_store_cgsnapshots"
TYPES, GROUPS, GSNAPS = "block_store_group_types", "block_store_groups", "block_store_group_snapshots"


def _tables():
    return set(inspect(op.get_bind()).get_table_names())


def _columns(table):
    return {c["name"] for c in inspect(op.get_bind()).get_columns(table)}


def _create_new_tables() -> None:
    tables = _tables()
    if TYPES not in tables:
        op.create_table(
            TYPES,
            sa.Column("id", sa.String(), primary_key=True),
            sa.Column("name", sa.String(), nullable=False),
            sa.Column("description", sa.String(), nullable=True),
            sa.Column("specs", sa.String(), nullable=False, server_default="{}"),
            sa.Column("created_at", sa.DateTime(), nullable=False),
        )
        op.create_index(f"ix_{TYPES}_name", TYPES, ["name"], unique=True)
    if GROUPS not in tables:
        op.create_table(
            GROUPS,
            sa.Column("id", sa.String(), primary_key=True),
            sa.Column("name", sa.String(), nullable=False),
            sa.Column("description", sa.String(), nullable=True),
            sa.Column("status", sa.String(), nullable=False),
            sa.Column("project_id", sa.String(), nullable=True),
            sa.Column("group_type_id", sa.String(), nullable=False),
            sa.Column("volume_types", sa.String(), nullable=False, server_default="[]"),
            sa.Column("error_message", sa.String(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.UniqueConstraint("project_id", "name", name=f"uq_{GROUPS}_project_name"),
        )
        for column in ("name", "project_id", "group_type_id"):
            op.create_index(f"ix_{GROUPS}_{column}", GROUPS, [column])
    if GSNAPS not in tables:
        op.create_table(
            GSNAPS,
            sa.Column("id", sa.String(), primary_key=True),
            sa.Column("name", sa.String(), nullable=False),
            sa.Column("description", sa.String(), nullable=True),
            sa.Column("group_id", sa.String(), nullable=False),
            sa.Column("status", sa.String(), nullable=False),
            sa.Column("project_id", sa.String(), nullable=True),
            sa.Column("error_message", sa.String(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.UniqueConstraint("project_id", "name", name=f"uq_{GSNAPS}_project_name"),
        )
        for column in ("name", "project_id", "group_id"):
            op.create_index(f"ix_{GSNAPS}_{column}", GSNAPS, [column])
    for table, column, index in (("block_store_volumes", "group_id", True),
                                 ("block_store_snapshots", "group_snapshot_id", True)):
        if column not in _columns(table):
            op.add_column(table, sa.Column(column, sa.String(), nullable=True))
            if index:
                op.create_index(f"ix_{table}_{column}", table, [column])
    if "groups" not in _columns("block_store_volume_quotas"):
        op.add_column("block_store_volume_quotas", sa.Column("groups", sa.Integer(), nullable=False, server_default="10"))


def _type_ids(conn) -> dict:
    ids = dict(conn.execute(text(f"SELECT name, id FROM {TYPES}")).all())
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    for name, consistent, description in (
            ("default", False, "Volumes grouped together; each snapshot of the group is taken volume by volume"),
            ("consistency", True, "The snapshots of a group are taken at one moment for all its volumes")):
        if name not in ids:
            ids[name] = str(uuid.uuid4())
            conn.execute(text(f"INSERT INTO {TYPES} (id, name, description, specs, created_at) "
                              "VALUES (:id, :name, :d, :specs, :now)"),
                         {"id": ids[name], "name": name, "d": description,
                          "specs": json.dumps({"consistent_snapshot": consistent}), "now": now})
    return ids


def _move_old_data(conn, consistency_type: str) -> None:
    tables = _tables()
    if OLD_GROUPS in tables:
        in_use = sorted({t for (t,) in conn.execute(text(
            "SELECT DISTINCT volume_type FROM block_store_volumes WHERE volume_type IS NOT NULL")).all()})
        volumes = dict(conn.execute(text("SELECT id, volume_type FROM block_store_volumes")).all())
        taken: dict[str, str] = {}
        groups = conn.execute(text(f"SELECT id, name, description, status, project_id, volume_ids, created_at "
                                   f"FROM {OLD_GROUPS} ORDER BY created_at, id")).all()
        for gid, name, description, status, project, volume_ids, created in groups:
            members = []
            for vid in json.loads(volume_ids or "[]"):
                if vid not in volumes:
                    continue
                if vid in taken:
                    log.warning("volume %s was in groups %s and %s; it stays in %s", vid, taken[vid], gid, taken[vid])
                    continue
                taken[vid] = gid
                members.append(vid)
            allowed = sorted({volumes[v] for v in members if volumes[v]}) or in_use
            if conn.execute(text(f"SELECT 1 FROM {GROUPS} WHERE id = :id"), {"id": gid}).first() is None:
                conn.execute(text(f"INSERT INTO {GROUPS} (id, name, description, status, project_id, group_type_id, "
                                  "volume_types, created_at) VALUES (:id, :name, :d, :status, :p, :t, :vt, :c)"),
                             {"id": gid, "name": name, "d": description, "status": status or "available", "p": project,
                              "t": consistency_type, "vt": json.dumps(allowed),
                              "c": created or datetime.now(timezone.utc).replace(tzinfo=None)})
            for vid in members:
                conn.execute(text("UPDATE block_store_volumes SET group_id = :g WHERE id = :v AND group_id IS NULL"),
                             {"g": gid, "v": vid})
    if OLD_SNAPS in tables:
        snaps = conn.execute(text(f"SELECT id, name, description, consistency_group_id, status, project_id, created_at "
                                  f"FROM {OLD_SNAPS}")).all()
        for sid, name, description, gid, status, project, created in snaps:
            if conn.execute(text(f"SELECT 1 FROM {GSNAPS} WHERE id = :id"), {"id": sid}).first() is None:
                conn.execute(text(f"INSERT INTO {GSNAPS} (id, name, description, group_id, status, project_id, created_at) "
                                  "VALUES (:id, :name, :d, :g, :s, :p, :c)"),
                             {"id": sid, "name": name, "d": description, "g": gid, "s": status or "available", "p": project,
                              "c": created or datetime.now(timezone.utc).replace(tzinfo=None)})
            conn.execute(text("UPDATE block_store_snapshots SET group_snapshot_id = :gs "
                              "WHERE id LIKE :prefix AND group_snapshot_id IS NULL"), {"gs": sid, "prefix": f"{sid}-%"})


def upgrade() -> None:
    _create_new_tables()
    conn = op.get_bind()
    ids = _type_ids(conn)
    _move_old_data(conn, ids["consistency"])
    tables = _tables()
    for table in (OLD_SNAPS, OLD_GROUPS):
        if table in tables:
            op.drop_table(table)


def downgrade() -> None:
    op.create_table(
        OLD_GROUPS,
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("description", sa.String(), nullable=True),
        sa.Column("status", sa.String(), nullable=True),
        sa.Column("project_id", sa.String(), nullable=True),
        sa.Column("volume_ids", sa.String(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.UniqueConstraint("project_id", "name", name=f"uq_{OLD_GROUPS}_project_name"),
    )
    op.create_index(f"ix_{OLD_GROUPS}_name", OLD_GROUPS, ["name"])
    op.create_index(f"ix_{OLD_GROUPS}_project_id", OLD_GROUPS, ["project_id"])
    op.create_table(
        OLD_SNAPS,
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("description", sa.String(), nullable=True),
        sa.Column("consistency_group_id", sa.String(), nullable=False),
        sa.Column("status", sa.String(), nullable=True),
        sa.Column("project_id", sa.String(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.UniqueConstraint("project_id", "name", name=f"uq_{OLD_SNAPS}_project_name"),
    )
    op.create_index(f"ix_{OLD_SNAPS}_name", OLD_SNAPS, ["name"])
    op.create_index(f"ix_{OLD_SNAPS}_consistency_group_id", OLD_SNAPS, ["consistency_group_id"])
    conn = op.get_bind()
    for gid, name, description, status, project, created in conn.execute(text(
            f"SELECT id, name, description, status, project_id, created_at FROM {GROUPS}")).all():
        members = [v for (v,) in conn.execute(text("SELECT id FROM block_store_volumes WHERE group_id = :g"), {"g": gid}).all()]
        conn.execute(text(f"INSERT INTO {OLD_GROUPS} (id, name, description, status, project_id, volume_ids, created_at) "
                          "VALUES (:id, :n, :d, :s, :p, :v, :c)"),
                     {"id": gid, "n": name, "d": description, "s": status, "p": project, "v": json.dumps(members), "c": created})
    conn.execute(text(f"INSERT INTO {OLD_SNAPS} (id, name, description, consistency_group_id, status, project_id, created_at) "
                      f"SELECT id, name, description, group_id, status, project_id, created_at FROM {GSNAPS}"))
    op.drop_column("block_store_volume_quotas", "groups")
    op.drop_index("ix_block_store_snapshots_group_snapshot_id", table_name="block_store_snapshots")
    op.drop_column("block_store_snapshots", "group_snapshot_id")
    op.drop_index("ix_block_store_volumes_group_id", table_name="block_store_volumes")
    op.drop_column("block_store_volumes", "group_id")
    op.drop_table(GSNAPS)
    op.drop_table(GROUPS)
    op.drop_table(TYPES)
