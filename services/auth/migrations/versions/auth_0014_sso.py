"""SSO with OpenID Connect: identity providers, group mappings, pending logins, and the provider of a user

Revision ID: auth_0014
Revises: auth_0013
Create Date: 2026-12-10
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "auth_0014"
down_revision = "auth_0013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    insp = inspect(op.get_bind())
    present = set(insp.get_table_names())
    if "auth_identity_providers" not in present:
        op.create_table(
            "auth_identity_providers",
            sa.Column("id", sa.String(), primary_key=True),
            sa.Column("name", sa.String(), nullable=False),
            sa.Column("display_name", sa.String(), nullable=True),
            sa.Column("domain_id", sa.String(), sa.ForeignKey("auth_domains.id"), nullable=False),
            sa.Column("protocol", sa.String(), nullable=False),
            sa.Column("issuer", sa.String(), nullable=False),
            sa.Column("discovery_url", sa.String(), nullable=True),
            sa.Column("client_id", sa.String(), nullable=False),
            sa.Column("client_secret_id", sa.String(), nullable=True),
            sa.Column("scopes", sa.String(), nullable=False),
            sa.Column("username_claim", sa.String(), nullable=False),
            sa.Column("groups_claim", sa.String(), nullable=False),
            sa.Column("redirect_uris", sa.Text(), nullable=False),
            sa.Column("mfa_trusted", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("created_at", sa.DateTime(), nullable=False),
        )
        op.create_index("ix_auth_identity_providers_name", "auth_identity_providers", ["name"], unique=True)
    if "auth_idp_mappings" not in present:
        op.create_table(
            "auth_idp_mappings",
            sa.Column("id", sa.String(), primary_key=True),
            sa.Column("idp_id", sa.String(), sa.ForeignKey("auth_identity_providers.id", ondelete="CASCADE"), nullable=False),
            sa.Column("group", sa.String(), nullable=False),
            sa.Column("project_id", sa.String(), sa.ForeignKey("auth_projects.id", ondelete="CASCADE"), nullable=False),
            sa.Column("role", sa.String(), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.UniqueConstraint("idp_id", "group", "project_id", name="uq_auth_idp_mappings"),
        )
        op.create_index("ix_auth_idp_mappings_idp_id", "auth_idp_mappings", ["idp_id"])
    if "auth_sso_requests" not in present:
        op.create_table(
            "auth_sso_requests",
            sa.Column("id", sa.String(), primary_key=True),
            sa.Column("idp_id", sa.String(), sa.ForeignKey("auth_identity_providers.id", ondelete="CASCADE"), nullable=False),
            sa.Column("kind", sa.String(), nullable=False),
            sa.Column("code_verifier", sa.String(), nullable=True),
            sa.Column("nonce", sa.String(), nullable=True),
            sa.Column("redirect_uri", sa.String(), nullable=True),
            sa.Column("project", sa.String(), nullable=True),
            sa.Column("device_code", sa.Text(), nullable=True),
            sa.Column("interval", sa.Integer(), nullable=True),
            sa.Column("next_poll_at", sa.DateTime(), nullable=True),
            sa.Column("expires_at", sa.DateTime(), nullable=False),
        )
    columns = {c["name"] for c in insp.get_columns("auth_users")}
    with op.batch_alter_table("auth_users") as batch:
        if "idp_id" not in columns:
            batch.add_column(sa.Column("idp_id", sa.String(), sa.ForeignKey("auth_identity_providers.id",
                                       name="fk_auth_users_idp_id"), nullable=True))
            batch.create_index("ix_auth_users_idp_id", ["idp_id"])
        if "idp_subject" not in columns:
            batch.add_column(sa.Column("idp_subject", sa.String(), nullable=True))
            batch.create_unique_constraint("uq_auth_users_idp_subject", ["idp_id", "idp_subject"])


def downgrade() -> None:
    insp = inspect(op.get_bind())
    columns = {c["name"] for c in insp.get_columns("auth_users")}
    with op.batch_alter_table("auth_users") as batch:
        if "idp_subject" in columns:
            batch.drop_constraint("uq_auth_users_idp_subject", type_="unique")
            batch.drop_column("idp_subject")
        if "idp_id" in columns:
            batch.drop_index("ix_auth_users_idp_id")
            batch.drop_constraint("fk_auth_users_idp_id", type_="foreignkey")
            batch.drop_column("idp_id")
    present = set(insp.get_table_names())
    for table in ("auth_sso_requests", "auth_idp_mappings", "auth_identity_providers"):
        if table in present:
            op.drop_table(table)
