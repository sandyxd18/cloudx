from shared.config import load_service_config

load_service_config("dns-api")

"""cloudx DNS API (Designate-like): zones, records, transfers and the platform's automatic names (docs/dns.md). BIND is driven by dns-worker."""

import logging
import os
import time

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from shared.cors import cors_origins
from shared.request_id_middleware import RequestIDMiddleware
from shared.schema import require_schema
from sqlalchemy import select
from sqlalchemy.orm import Session

from .access import bump
from .db import ADMIN_EMAIL, BASE, PUBLIC_ADDRESSES, SessionLocal, engine
from .models import RecordSet, Zone
from .routers import dnssec, files, internal, recordsets, transfers, zones

logging.basicConfig(level=getattr(logging, os.getenv("LOG_LEVEL", "INFO").upper(), logging.INFO),
                    format="%(asctime)s [%(name)s] %(levelname)s  %(message)s", datefmt="%Y-%m-%d %H:%M:%S")

app = FastAPI(title="cloudx dns-api", version="1.0.0")
app.add_middleware(CORSMiddleware, allow_origins=cors_origins(), allow_methods=["*"], allow_headers=["*"])
app.add_middleware(RequestIDMiddleware)
for part in (zones, dnssec, recordsets, transfers, internal, files):
    app.include_router(part.router)


def seed(db: Session) -> None:
    """The platform zones. Idempotent."""
    for sub, scope in (("", "public"), ("compute.", "public"), ("elb.", "public"), ("s3.", "public"), ("internal.", "internal")):
        if not db.scalar(select(Zone).where(Zone.name == sub + BASE)):
            db.add(Zone(name=sub + BASE, kind="platform", scope=scope, email=ADMIN_EMAIL, serial=int(time.time())))
    db.flush()
    base = db.scalar(select(Zone).where(Zone.name == BASE).with_for_update())   # one process at a time
    want = {f"ns{i}": [a] for i, a in enumerate(PUBLIC_ADDRESSES, 1)}
    have = {r.name: r for r in db.scalars(select(RecordSet).where(RecordSet.zone_id == base.id, RecordSet.managed_by.like("platform:ns%")).execution_options(populate_existing=True))}
    if {n: r.records for n, r in have.items()} != want:
        for name in have.keys() - want.keys():
            db.delete(have[name])
        for name, records in want.items():
            if name in have:
                have[name].records = records
            else:
                db.add(RecordSet(zone_id=base.id, name=name, type="A", records=records, managed_by=f"platform:{name}"))
        for z in db.scalars(select(Zone).where(Zone.type == "primary").with_for_update()):   # each of them names all name servers
            bump(z)
    db.commit()


@app.on_event("startup")
def startup():
    require_schema(engine, "dns")
    with SessionLocal() as db:
        seed(db)


@app.get("/health")
def health():
    return {"status": "ok"}
