"""scaling groups with a number that is wanted, templates with versions, zones and one holder at a time

Revision ID: orchestration_0006
Revises: orchestration_0005
Create Date: 2026-12-30
"""
import uuid
from datetime import datetime, timezone

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

revision = "orchestration_0006"
down_revision = "orchestration_0005"
branch_labels = None
depends_on = None

GROUPS, MEMBERS, TEMPLATES = "orchestration_scaling_groups", "orchestration_scaling_group_instances", "orchestration_group_templates"
TIME = sa.DateTime(timezone=True)
NEW = {
    GROUPS: [sa.Column("template_version", sa.Integer(), nullable=False, server_default="1"), sa.Column("zones", sa.JSON(), nullable=True),
             sa.Column("load_balancer_port", sa.Integer(), nullable=True), sa.Column("drain_seconds", sa.Integer(), nullable=False, server_default="30"),
             sa.Column("desired_instances", sa.Integer(), nullable=False, server_default="0"), sa.Column("scale_reason", sa.String(255), nullable=True),
             sa.Column("scale_cpu", sa.Float(), nullable=True), sa.Column("problem", sa.String(255), nullable=True),
             sa.Column("tries", sa.Integer(), nullable=False, server_default="0"), sa.Column("retry_at", TIME, nullable=True),
             sa.Column("held_by", sa.String(36), nullable=True), sa.Column("held_until", TIME, nullable=True)],
    MEMBERS: [sa.Column("template_version", sa.Integer(), nullable=False, server_default="1"), sa.Column("zone", sa.String(255), nullable=True),
              sa.Column("leaves_at", TIME, nullable=True), sa.Column("leave_reason", sa.String(255), nullable=True), sa.Column("leave_cpu", sa.Float(), nullable=True)]}
REQUESTS = ("requested_action", "requested_reason", "requested_at")   # an alarm changes the number at once; these were never in a release


def upgrade() -> None:
    db, insp = op.get_bind(), inspect(op.get_bind())
    had = {table: {c["name"] for c in insp.get_columns(table)} for table in NEW}
    for table, columns in NEW.items():
        with op.batch_alter_table(table) as t:
            for c in columns:
                if c.name not in had[table]:
                    t.add_column(c.copy())
            for name in REQUESTS:
                if name in had[table]:
                    t.drop_column(name)
    if TEMPLATES not in insp.get_table_names():
        op.create_table(
            TEMPLATES,
            sa.Column("id", sa.String(64), primary_key=True),
            sa.Column("group_id", sa.String(64), sa.ForeignKey(f"{GROUPS}.id"), nullable=False),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("image_id", sa.String(64), nullable=False),
            sa.Column("flavor_id", sa.String(64), nullable=False),
            sa.Column("network_id", sa.String(64), nullable=False),
            sa.Column("extra_network_ids", sa.JSON(), nullable=False),
            sa.Column("security_group_ids", sa.JSON(), nullable=False),
            sa.Column("key_name", sa.String(255), nullable=True),
            sa.Column("public_key", sa.Text(), nullable=True),
            sa.Column("user_data", sa.Text(), nullable=True),
            sa.Column("volume_size", sa.Integer(), nullable=True),
            sa.Column("volume_type", sa.String(255), nullable=True),
            sa.Column("created_at", TIME, nullable=False),
            sa.UniqueConstraint("group_id", "version", name="uq_orchestration_group_templates_version"))
        op.create_index("ix_orchestration_group_templates_group_id", TEMPLATES, ["group_id"])

    # the groups that are there want the servers that they have, inside their limits
    now = sa.MetaData()
    groups, members, templates = (sa.Table(name, now, autoload_with=db) for name in (GROUPS, MEMBERS, TEMPLATES))
    for g in db.execute(sa.select(groups)).mappings().all():
        if db.scalar(sa.select(templates.c.id).where(templates.c.group_id == g["id"]).limit(1)):
            continue
        here = db.scalar(sa.select(sa.func.count()).select_from(members).where(members.c.group_id == g["id"], members.c.status != "deleting"))
        db.execute(groups.update().where(groups.c.id == g["id"]).values(desired_instances=min(max(here, g["min_instances"]), g["max_instances"])))
        db.execute(templates.insert().values(id=str(uuid.uuid4()), group_id=g["id"], version=1, image_id=g["image_id"], flavor_id=g["flavor_id"], network_id=g["network_id"],
                                             extra_network_ids=[], security_group_ids=[], created_at=datetime.now(timezone.utc)))


def downgrade() -> None:
    pass
