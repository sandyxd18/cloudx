"""event log: id of the message, actor and source; the resource of old events is put right

Revision ID: event_0003
Revises: event_0002
Create Date: 2026-12-23

Idempotent. An event-api of 1.0 goes on working on the new schema: the new columns are nullable or have a default.
Copies of one event (1.0 stored one per event-api process) are left alone; they go with the retention.
"""
import json

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

revision = "event_0003"
down_revision = "event_0002"
branch_labels = None
depends_on = None

TABLE = "event_logs"
SERVER = ("compute.instance.create.start", "compute.instance.create.end", "compute.instance.delete.start", "compute.instance.delete.end",
          "compute.instance.resize", "compute.instance.crashed", "server.update", "server.delete")
VOLUME = ("volume.create.start", "volume.create.end", "volume.update", "volume.delete", "volume.delete.end")
# events of 1.0 whose resource id is missing or of another resource: the field of the payload that has it
FROM_PAYLOAD = {
    "volume.attach": ("volume", "volume_id"), "volume.detach": ("volume", "volume_id"),
    "backup.update": ("backup", "volume_id"),   # 1.0 sent the id of the backup under this name
    "network.create.end": ("network", "network_id"), "port.create.end": ("port", "port_id"),
    "network.router.create": ("router", "router_id"), "network.router.delete": ("router", "router_id"),
    "network.floating_ip.create": ("floating_ip", "floating_ip_id"), "network.floating_ip.associate": ("floating_ip", "floating_ip_id"),
    "network.floating_ip.disassociate": ("floating_ip", "floating_ip_id"), "network.floating_ip.delete": ("floating_ip", "floating_ip_id"),
    "image.upload.end": ("image", "image_id"),
    "telemetry.alarm.state_changed": ("alarm", "alarm_id"),
}
SENT_BY_CLOUDX = (*SERVER, *VOLUME, *FROM_PAYLOAD, "load_balancer.failover", "load_balancer.delete")
BATCH = 1000

logs = sa.table(TABLE, sa.column("id", sa.Integer), sa.column("event_type", sa.String), sa.column("resource_type", sa.String),
                sa.column("resource_id", sa.String), sa.column("payload", sa.Text), sa.column("source", sa.String))


def _resource_ids(bind) -> None:
    last = 0
    while rows := bind.execute(sa.select(logs.c.id, logs.c.event_type, logs.c.payload).where(
            logs.c.id > last, logs.c.event_type.in_(FROM_PAYLOAD)).order_by(logs.c.id).limit(BATCH)).all():
        last = rows[-1].id
        fixed = []
        for r in rows:
            kind, key = FROM_PAYLOAD[r.event_type]
            try:
                rid = json.loads(r.payload or "{}").get(key)
            except (ValueError, AttributeError):   # an event of this name that a user sent
                continue
            if rid is not None:
                fixed.append({"i": r.id, "kind": kind, "rid": str(rid)[:64]})
        if fixed:
            bind.execute(logs.update().where(logs.c.id == sa.bindparam("i")).values(
                resource_type=sa.bindparam("kind"), resource_id=sa.bindparam("rid")), fixed)


def upgrade() -> None:
    bind = op.get_bind()
    have = {c["name"] for c in inspect(bind).get_columns(TABLE)}
    for column in (sa.Column("event_uid", sa.String(36), nullable=True), sa.Column("actor_project_id", sa.String(64), nullable=True),
                   sa.Column("source", sa.String(8), nullable=False, server_default="system")):
        if column.name not in have:
            op.add_column(TABLE, column)
    indexes = {i["name"] for i in inspect(bind).get_indexes(TABLE)}
    if "uq_event_logs_event_uid" not in indexes:
        op.create_index("uq_event_logs_event_uid", TABLE, ["event_uid"], unique=True)
    if "ix_event_logs_project_timestamp" not in indexes:
        op.create_index("ix_event_logs_project_timestamp", TABLE, ["project_id", "timestamp"])
    if "source" in have:
        return
    bind.execute(logs.update().where(logs.c.event_type.not_in(SENT_BY_CLOUDX)).values(source="user"))
    bind.execute(logs.update().where(logs.c.event_type.in_(SERVER)).values(resource_type="server"))
    _resource_ids(bind)


def downgrade() -> None:
    op.drop_index("ix_event_logs_project_timestamp", TABLE)
    op.drop_index("uq_event_logs_event_uid", TABLE)
    for column in ("source", "actor_project_id", "event_uid"):
        op.drop_column(TABLE, column)
