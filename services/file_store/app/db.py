"""Settings, engine, sessions and the lock of file-store-api."""
import os
from contextlib import contextmanager
from typing import Annotated

from fastapi import Depends
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker

DATABASE_URL = os.getenv("DATABASE_URL", "postgresql+psycopg://cloudx:cloudx@127.0.0.1:5432/cloudx")
HOST = os.getenv("FILE_STORE_HOST", "")   # the node of new share networks until a worker has spoken
TYPES = ("lvm", "ceph")
DEFAULT_TYPE = os.getenv("FILE_STORE_DEFAULT_TYPE", "").strip() or "lvm"
CONTROLLER = 80_170_001   # advisory lock

engine = create_engine(DATABASE_URL, pool_pre_ping=True)
SessionLocal = sessionmaker(bind=engine)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


DB = Annotated[Session, Depends(get_db)]


@contextmanager
def controller():
    """Whether this process does the regular work now; False when a process of any controller is at it."""
    if engine.dialect.name != "postgresql":
        yield True
        return
    with engine.connect() as c:   # the lock belongs to the connection
        got = c.scalar(text("SELECT pg_try_advisory_lock(:k)"), {"k": CONTROLLER})
        c.commit()
        try:
            yield got
        finally:
            if got:
                c.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": CONTROLLER})
                c.commit()
