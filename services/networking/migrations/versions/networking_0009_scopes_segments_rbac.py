"""address scopes, subnet pool allocation, network segments, RBAC policies

Revision ID: networking_0009
Revises: networking_0008
Create Date: 2026-12-01
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "networking_0009"
down_revision = "networking_0008"
branch_labels = None
depends_on = None


def _add_column(insp, table, column, index=None):
    if table in insp.get_table_names() and column.name not in {c["name"] for c in insp.get_columns(table)}:
        op.add_column(table, column)
        if index:
            op.create_index(index, table, [column.name])


def upgrade() -> None:
    insp = inspect(op.get_bind())
    tables = insp.get_table_names()

    if "networking_address_scopes" not in tables:
        op.create_table(
            "networking_address_scopes",
            sa.Column("id", sa.String(), primary_key=True),
            sa.Column("name", sa.String(), nullable=False, index=True),
            sa.Column("ip_version", sa.Integer(), nullable=False, server_default="4"),
            sa.Column("shared", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("project_id", sa.String(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.UniqueConstraint("project_id", "name", name="uq_networking_address_scopes_project_id_name"),
        )

    _add_column(insp, "networking_subnet_pools", sa.Column("address_scope_id", sa.String(), nullable=True), "ix_networking_subnet_pools_address_scope_id")
    _add_column(insp, "networking_subnets", sa.Column("subnetpool_id", sa.String(), nullable=True), "ix_networking_subnets_subnetpool_id")

    if "networking_network_segments" not in tables:
        op.create_table(
            "networking_network_segments",
            sa.Column("id", sa.String(), primary_key=True),
            sa.Column("name", sa.String(), nullable=True),
            sa.Column("network_id", sa.String(), sa.ForeignKey("networking_networks.id", ondelete="CASCADE"), nullable=False, index=True),
            sa.Column("network_type", sa.String(), nullable=False),
            sa.Column("physical_network", sa.String(), nullable=True),
            sa.Column("segmentation_id", sa.Integer(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.UniqueConstraint("network_type", "physical_network", "segmentation_id", name="uq_networking_segments_physical"),
        )

    if "networking_rbac_policies" not in tables:
        op.create_table(
            "networking_rbac_policies",
            sa.Column("id", sa.String(), primary_key=True),
            sa.Column("object_type", sa.String(), nullable=False, server_default="network"),
            sa.Column("object_id", sa.String(), nullable=False, index=True),
            sa.Column("action", sa.String(), nullable=False),
            sa.Column("target_project", sa.String(), nullable=False, index=True),
            sa.Column("project_id", sa.String(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.UniqueConstraint("object_type", "object_id", "action", "target_project", name="uq_networking_rbac_entry"),
        )


def downgrade() -> None:
    insp = inspect(op.get_bind())
    for table in ("networking_rbac_policies", "networking_network_segments", "networking_address_scopes"):
        if table in insp.get_table_names():
            op.drop_table(table)
