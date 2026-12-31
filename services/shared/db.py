from __future__ import annotations

import os

from sqlalchemy import Engine, create_engine
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError


def get_db_url(default_db_name: str = "cloudx", env_var: str = "DATABASE_URL") -> str:
    """
    Get database URL from environment variable (`DATABASE_URL` or `env_var`).
    If unset or empty, fails with RuntimeError unless CLOUDX_ALLOW_DEFAULT_DB=1 is set,
    in which case it returns postgresql+psycopg://cloudx:cloudx@127.0.0.1:5432/{default_db_name}.
    """
    url = os.getenv(env_var) or (os.getenv("DATABASE_URL") if env_var != "DATABASE_URL" else None)
    if url:
        return url
    if os.getenv("CLOUDX_ALLOW_DEFAULT_DB") == "1":
        return f"postgresql+psycopg://cloudx:cloudx@127.0.0.1:5432/{default_db_name}"
    raise RuntimeError(
        f"Database configuration error: {env_var} and DATABASE_URL are unset. "
        "Set DATABASE_URL in environment/cloudx.conf, or set CLOUDX_ALLOW_DEFAULT_DB=1 to allow default credentials."
    )


def database_away(exc: Exception) -> bool:
    """PostgreSQL does not answer, or has just become a standby: a restart, or a cluster that changes its primary. The same works in a moment."""
    if not isinstance(exc, DBAPIError):
        return False
    state = getattr(exc.orig, "sqlstate", None) or getattr(exc.orig, "pgcode", None)
    return isinstance(exc, (OperationalError, InterfaceError)) or state == "25006"   # read_only_sql_transaction


def make_engine(url: str, most: int = 15) -> Engine:
    """The engine of one process of a service, with at most `most` connections at a time.

    One of them is kept while there is nothing to do, the others are closed after use. Some 50 processes run on a controller, and
    PostgreSQL counts what they all keep: with the 5 of SQLAlchemy that were up to 250 connections for each controller.
    """
    if url.startswith("sqlite"):
        return create_engine(url, pool_pre_ping=True)
    return create_engine(url, pool_pre_ping=True, pool_size=1, max_overflow=most - 1)
