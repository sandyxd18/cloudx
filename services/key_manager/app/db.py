"""Engine and session of key-manager-api."""
from typing import Annotated

from fastapi import Depends
from shared.db import get_db_url, make_engine
from sqlalchemy.orm import Session, sessionmaker

DATABASE_URL = get_db_url("cloudx_key_manager", "KEY_MANAGER_DATABASE_URL")

engine = make_engine(DATABASE_URL)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


DB = Annotated[Session, Depends(get_db)]
