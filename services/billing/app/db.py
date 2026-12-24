"""The database of billing-api."""
import os
from typing import Annotated

from fastapi import Depends
from shared.config import load_service_config
from shared.db import get_db_url
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker

load_service_config("billing-api")
os.environ.setdefault("ACCEPT_DOMAIN_SCOPE", "true")   # billing handles domain-scoped tokens (no project_id)

engine = create_engine(get_db_url("cloudx_billing", "BILLING_DATABASE_URL"), pool_pre_ping=True)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)

SEED, INVOICES, COLLECT, PRICES, BUDGETS = 5011, 724017, 724018, 724019, 724020   # what lock() keeps to one process at a time


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


DB = Annotated[Session, Depends(get_db)]


def lock(db: Session, key: int) -> None:
    """One process of any controller at a time, until the commit."""
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": key})
