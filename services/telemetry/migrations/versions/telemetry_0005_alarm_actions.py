"""alarms: targets, combined alarms, actions

Revision ID: telemetry_0005
Revises: telemetry_0004
Create Date: 2026-12-23

Idempotent. The alarms of before keep the average of the project, or their one resource.
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

revision = "telemetry_0005"
down_revision = "telemetry_0004"
branch_labels = None
depends_on = None

BIG = sa.BigInteger().with_variant(sa.Integer, "sqlite")
NEW = [sa.Column("target", sa.String(16), nullable=False, server_default="project"), sa.Column("group_id", sa.String(64), nullable=True),
       sa.Column("combine", sa.String(3), nullable=True), sa.Column("members", sa.JSON, nullable=True), sa.Column("value", sa.Float, nullable=True),
       sa.Column("resources", sa.JSON, nullable=True), sa.Column("evaluated_at", sa.DateTime(timezone=True), nullable=True)]
OPTIONAL = {"metric_type": sa.String(32), "comparison": sa.String(2), "threshold": sa.Float(), "period": sa.Integer()}   # a combined alarm has none


def upgrade() -> None:
    insp = inspect(op.get_bind())
    have = set(insp.get_table_names())
    columns = {c["name"]: c for c in insp.get_columns("telemetry_alarms")}
    with op.batch_alter_table("telemetry_alarms") as t:
        for c in NEW:
            if c.name not in columns:
                t.add_column(c.copy())
        for name, kind in OPTIONAL.items():
            if not columns[name]["nullable"]:
                t.alter_column(name, existing_type=kind, nullable=True)
    op.execute("UPDATE telemetry_alarms SET period = 60 WHERE period < 60")   # samples come every 30 seconds
    if "telemetry_alarm_actions" not in have:
        op.create_table("telemetry_alarm_actions", sa.Column("id", sa.String(36), primary_key=True),
                        sa.Column("alarm_id", sa.String(36), sa.ForeignKey("telemetry_alarms.id", ondelete="CASCADE"), nullable=False),
                        sa.Column("position", sa.Integer, nullable=False), sa.Column("on_state", sa.String(24), nullable=False),
                        sa.Column("type", sa.String(16), nullable=False), sa.Column("url", sa.String(512), nullable=True),
                        sa.Column("secret", sa.String(128), nullable=True), sa.Column("topic", sa.String(64), nullable=True),
                        sa.Column("topic_id", sa.String(64), nullable=True), sa.Column("group_id", sa.String(64), nullable=True),
                        sa.Column("change", sa.String(8), nullable=True), sa.Column("repeat", sa.Boolean, nullable=False),
                        sa.Column("last_at", sa.DateTime(timezone=True), nullable=True))
        op.create_index("ix_telemetry_alarm_actions_alarm_id", "telemetry_alarm_actions", ["alarm_id"])
    if "telemetry_alarm_deliveries" not in have:
        op.create_table("telemetry_alarm_deliveries", sa.Column("id", BIG, primary_key=True, autoincrement=True),
                        sa.Column("action_id", sa.String(36), sa.ForeignKey("telemetry_alarm_actions.id", ondelete="CASCADE"), nullable=False),
                        sa.Column("alarm_id", sa.String(36), nullable=False), sa.Column("project_id", sa.String(64), nullable=False),
                        sa.Column("body", sa.JSON, nullable=False), sa.Column("status", sa.String(16), nullable=False),
                        sa.Column("attempts", sa.Integer, nullable=False), sa.Column("response_code", sa.Integer, nullable=True),
                        sa.Column("last_error", sa.String(255), nullable=True), sa.Column("holder", sa.String(36), nullable=True),
                        sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=True), sa.Column("created_at", sa.DateTime(timezone=True), nullable=False))
        for name, columns in (("action_id", ["action_id"]), ("alarm_id", ["alarm_id"]), ("created_at", ["created_at"]), ("due", ["status", "next_retry_at"])):
            op.create_index(f"ix_telemetry_alarm_deliveries_{name}", "telemetry_alarm_deliveries", columns)


def downgrade() -> None:
    pass
