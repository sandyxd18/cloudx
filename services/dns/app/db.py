"""Settings, engine and sessions of dns-api."""
import os
from typing import Annotated

from fastapi import Depends
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

DATABASE_URL = os.getenv("DATABASE_URL", "postgresql+psycopg://cloudx:cloudx@127.0.0.1:5432/cloudx")
BASE = os.getenv("DNS_PLATFORM_DOMAIN", "cloud.lab").strip().lower().rstrip(".")
PUBLIC_ADDRESS = os.getenv("DNS_PUBLIC_ADDRESS", "172.20.0.120")
ADMIN_EMAIL = os.getenv("DNS_ADMIN_EMAIL", f"hostmaster@{BASE}")
NAME_SERVER = f"ns1.{BASE}"

engine = create_engine(DATABASE_URL, pool_pre_ping=True)
SessionLocal = sessionmaker(bind=engine)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


DB = Annotated[Session, Depends(get_db)]
