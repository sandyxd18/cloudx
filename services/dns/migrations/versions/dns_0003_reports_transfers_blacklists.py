"""What each name server serves, zones offered to other projects, names that only an admin can take, descriptions

Revision ID: dns_0003
Revises: dns_0002
Create Date: 2026-12-24
"""
import uuid

from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "dns_0003"
down_revision = "dns_0002"
branch_labels = None
depends_on = None

S = sa.String
COLUMNS = {"dns_zones": ("description", "error"), "dns_recordsets": ("description",)}
ZONE = lambda: sa.Column("zone_id", S(), sa.ForeignKey("dns_zones.id", ondelete="CASCADE"), nullable=False)   # noqa: E731

# Under these, domains are sold: a zone with the name itself would stand in the way of everybody who has one below it.
SUFFIXES = {
    "id": "ac biz co desa go mil my net or ponpes sch web", "au": "com net org edu gov id asn", "uk": "co org me ltd plc net ac gov nhs police sch",
    "nz": "co net org ac govt geek gen iwi kiwi maori school", "jp": "co ne or ac go ad ed gr lg", "kr": "co ne or go re pe ac hs ms es sc", "in": "co net org gen firm ind ac edu gov",
    "sg": "com net org edu gov per", "my": "com net org edu gov mil name", "th": "co ac go in mi net or", "ph": "com net org edu gov ngo mil", "vn": "com net org edu gov int ac biz info name pro health",
    "hk": "com net org edu gov idv", "tw": "com net org edu gov idv game ebiz club", "cn": "com net org edu gov ac mil", "br": "com net org edu gov blog eco art adv app dev",
    "ar": "com net org edu gob gov int mil tur", "mx": "com net org edu gob", "co": "com net org edu gov nom", "pe": "com net org edu gob nom", "za": "co net org ac gov web law",
    "ke": "co or ne go ac sc me", "ng": "com net org edu gov name", "eg": "com net org edu gov", "tr": "com net org edu gov biz info web gen av bel k12", "il": "co net org ac gov muni idf k12",
    "sa": "com net org edu gov med pub sch", "ae": "co net org ac gov mil sch", "pk": "com net org edu gov fam biz web", "bd": "com net org edu gov ac mil", "lk": "com org edu gov net sch ac",
    "ua": "com net org edu gov in kiev lviv", "pl": "com net org edu gov info biz waw", "ru": "com net org msk spb", "es": "com nom org gob edu", "pt": "com edu gov org", "gr": "com edu net org gov",
    "hu": "co org info", "at": "co or ac gv", "ve": "com net org co", "uy": "com net org edu gub",
    "com": "blogspot github herokuapp", "net": "cloudfront", "io": "github", "dev": "pages workers", "app": "web vercel netlify",
}


def _tables():
    return {
        "dns_nodes": [sa.Column("host", S(), primary_key=True), sa.Column("seen_at", sa.DateTime(), nullable=False)],
        "dns_served": [ZONE(), sa.Column("host", S(), nullable=False), sa.Column("serial", sa.Integer(), nullable=False), sa.Column("error", S()),
                       sa.PrimaryKeyConstraint("zone_id", "host")],
        "dns_transfers": [sa.Column("id", S(), primary_key=True), ZONE(), sa.Column("project_id", S()), sa.Column("target_project_id", S()),
                          sa.Column("key_hash", S(), nullable=False), sa.Column("expires_at", sa.DateTime(), nullable=False), sa.Column("created_at", sa.DateTime(), nullable=False)],
        "dns_blacklists": [sa.Column("id", S(), primary_key=True), sa.Column("pattern", S(), nullable=False, unique=True), sa.Column("description", S())],
    }


def upgrade() -> None:
    insp = inspect(op.get_bind())
    for table, names in COLUMNS.items():
        have = {c["name"] for c in insp.get_columns(table)}
        for name in names:
            if name not in have:
                op.add_column(table, sa.Column(name, S(), nullable=True))
    have = set(insp.get_table_names())
    for table, columns in _tables().items():
        if table in have:
            continue
        made = op.create_table(table, *columns)
        if table == "dns_transfers":
            for c in ("zone_id", "project_id", "target_project_id"):
                op.create_index(f"ix_dns_transfers_{c}", table, [c])
        if table == "dns_blacklists":   # only once: what an admin takes out does not come back
            op.bulk_insert(made, [{"id": str(uuid.uuid4()), "pattern": f"{part}.{top}", "description": "domains are sold below it"}
                                  for top, parts in SUFFIXES.items() for part in parts.split()])


def downgrade() -> None:
    for table in reversed(_tables()):
        op.drop_table(table)
    for table, names in COLUMNS.items():
        for name in names:
            op.drop_column(table, name)
