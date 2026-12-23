"""The database of telemetry-api."""
from contextlib import contextmanager
from typing import Annotated

from fastapi import Depends
from shared.config import load_service_config
from shared.db import get_db_url
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker

load_service_config("telemetry-api")

DATABASE_URL = get_db_url("cloudx")
engine = create_engine(DATABASE_URL, pool_pre_ping=True)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


DB = Annotated[Session, Depends(get_db)]


@contextmanager
def only_one(key: int):
    """Whether this process may do what `key` stands for; False when a process of any controller is at it.

    The lock belongs to a connection, so that connection is kept until it is given back."""
    if engine.dialect.name != "postgresql":
        yield True
        return
    with engine.connect() as c:
        got = c.scalar(text("SELECT pg_try_advisory_lock(:k)"), {"k": key})
        c.commit()
        try:
            yield got
        finally:
            if got:
                c.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": key})
                c.commit()
