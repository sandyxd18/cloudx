"""Engine, sessions and locks of load-balancer-api."""
import os
from contextlib import contextmanager
from typing import Annotated

from fastapi import Depends
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

DATABASE_URL = os.getenv("DATABASE_URL", "postgresql+psycopg://cloudx:cloudx@127.0.0.1:5432/cloudx")
CONTROLLER, TURN = 80_240_001, 80_240_002   # advisory locks: the one controller, and one load balancer at a time
WAIT = "10s"

engine = create_engine(DATABASE_URL, pool_pre_ping=True, pool_size=5, max_overflow=15)
SessionLocal = sessionmaker(bind=engine)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


DB = Annotated[Session, Depends(get_db)]


@contextmanager
def _held(take: str, give_back: str, key: dict, before: str | None = None):
    """An advisory lock belongs to a connection, so that connection is kept until the lock is given back."""
    if engine.dialect.name != "postgresql":
        yield True
        return
    with engine.connect() as c:
        try:
            if before:
                c.execute(text(before))
            got = c.scalar(text(take), key) is not False
        except OperationalError:   # lock_timeout
            got = False
            c.rollback()
        else:
            c.commit()
        try:
            yield got
        finally:
            if got:
                c.execute(text(give_back), key)
                c.commit()


def controller():
    """Whether this process does the regular work now; False when a process of any controller is at it."""
    return _held("SELECT pg_try_advisory_lock(:k)", "SELECT pg_advisory_unlock(:k)", {"k": CONTROLLER})


def turn(lb_id: str):
    """One process at a time brings a load balancer to its nodes. False after 10 s of waiting: the controller comes back to it."""
    return _held("SELECT pg_advisory_lock(:k, hashtext(:id))", "SELECT pg_advisory_unlock(:k, hashtext(:id))", {"k": TURN, "id": lb_id},
                 f"SET LOCAL lock_timeout = '{WAIT}'")
