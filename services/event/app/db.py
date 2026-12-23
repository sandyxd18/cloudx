"""The database of event-api."""
from typing import Annotated

from fastapi import Depends
from shared.config import load_service_config
from shared.db import get_db_url
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

load_service_config("event-api")

DATABASE_URL = get_db_url("cloudx_events", "EVENT_DATABASE_URL")
engine = create_engine(DATABASE_URL, pool_pre_ping=True)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


DB = Annotated[Session, Depends(get_db)]
