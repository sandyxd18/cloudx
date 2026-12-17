"""keypairs belong to a user

Revision ID: compute_0006
Revises: compute_0005
Create Date: 2026-12-17

Keypairs had no owner: any member could list, use and delete every keypair in the cloud. They get `user_id` and
`project_id`, and (user_id, name) is unique instead of name. An existing keypair goes to the one user who created
servers with it (the `create` rows of compute_server_actions), with the project of those servers when there is one;
a keypair nobody or several users used keeps no owner, which makes it visible to admins only.

The same revision ships in 1.0.28 (a security fix), so a cloud upgraded to 1.0.28 does not run it again; server names
come in compute_0007.

The downgrade puts the cloud-wide unique index back; it fails while two users share a keypair name.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "compute_0006"
down_revision = "compute_0005"
branch_labels = None
depends_on = None

KEYPAIRS_UQ = "uq_compute_keypairs_user_name"


def _swap_unique(table: str, constraint: str, columns: list[str]) -> None:
    insp = inspect(op.get_bind())
    index = f"ix_{table}_name"
    if any(i["name"] == index and i["unique"] for i in insp.get_indexes(table)):
        op.drop_index(index, table_name=table)
        op.create_index(index, table, ["name"])
    if not any(u["name"] == constraint for u in insp.get_unique_constraints(table)):
        with op.batch_alter_table(table) as batch:
            batch.create_unique_constraint(constraint, columns)


def _owners(conn) -> dict[str, tuple[str, str | None]]:
    """keypair name -> (user, project) for the names exactly one user created servers with."""
    rows = conn.execute(sa.text(
        "SELECT DISTINCT s.keypair_name, a.user_id, s.project_id FROM compute_server_actions a "
        "JOIN compute_servers s ON s.id = a.server_id "
        "WHERE a.action = 'create' AND s.keypair_name IS NOT NULL AND a.user_id IS NOT NULL AND a.user_id != 'internal'"
    )).all()
    users: dict[str, set] = {}
    projects: dict[str, set] = {}
    for name, user, project in rows:
        users.setdefault(name, set()).add(user)
        projects.setdefault(name, set()).add(project)
    return {name: (next(iter(u)), next(iter(projects[name])) if len(projects[name]) == 1 else None)
            for name, u in users.items() if len(u) == 1}


def upgrade() -> None:
    tables = inspect(op.get_bind()).get_table_names()
    if "compute_keypairs" not in tables:
        return
    cols = {c["name"] for c in inspect(op.get_bind()).get_columns("compute_keypairs")}
    if "user_id" not in cols:
        with op.batch_alter_table("compute_keypairs") as batch:
            batch.add_column(sa.Column("user_id", sa.String(), nullable=True))
            batch.add_column(sa.Column("project_id", sa.String(), nullable=True))
        op.create_index("ix_compute_keypairs_user_id", "compute_keypairs", ["user_id"])
        op.create_index("ix_compute_keypairs_project_id", "compute_keypairs", ["project_id"])
        conn = op.get_bind()
        if {"compute_servers", "compute_server_actions"} <= set(tables):
            for name, (user, project) in _owners(conn).items():
                conn.execute(sa.text("UPDATE compute_keypairs SET user_id = :u, project_id = :p WHERE name = :n AND user_id IS NULL"),
                             {"u": user, "p": project, "n": name})
    _swap_unique("compute_keypairs", KEYPAIRS_UQ, ["user_id", "name"])


def downgrade() -> None:
    with op.batch_alter_table("compute_keypairs") as batch:
        batch.drop_constraint(KEYPAIRS_UQ, type_="unique")
    op.drop_index("ix_compute_keypairs_name", table_name="compute_keypairs")
    op.create_index("ix_compute_keypairs_name", "compute_keypairs", ["name"], unique=True)
    op.drop_index("ix_compute_keypairs_project_id", table_name="compute_keypairs")
    op.drop_index("ix_compute_keypairs_user_id", table_name="compute_keypairs")
    with op.batch_alter_table("compute_keypairs") as batch:
        batch.drop_column("project_id")
        batch.drop_column("user_id")
