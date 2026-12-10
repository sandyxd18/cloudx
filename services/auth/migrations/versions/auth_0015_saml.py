"""SSO with SAML: the checked identity of a SAML login waits on its pending login until the dashboard callback

Revision ID: auth_0015
Revises: auth_0014
Create Date: 2026-12-11
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "auth_0015"
down_revision = "auth_0014"
branch_labels = None
depends_on = None


def upgrade() -> None:
    cols = {c["name"] for c in inspect(op.get_bind()).get_columns("auth_sso_requests")}
    if "claims" not in cols:
        with op.batch_alter_table("auth_sso_requests") as batch:
            batch.add_column(sa.Column("claims", sa.Text(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("auth_sso_requests") as batch:
        batch.drop_column("claims")
