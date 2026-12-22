from shared.config import load_service_config

load_service_config("object-store-api")

"""
cloudx Object Store API: buckets and objects (docs/object-store.md)
==================================================================
"""
import logging
import os

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from shared.cors import cors_origins
from shared.request_id_middleware import RequestIDMiddleware
from shared.schema import require_schema
from sqlalchemy import text

from . import sweeper
from .db import DB, engine
from .drivers.filesystem import PathEscape
from .routers import bucket_types, buckets, objects, signed, uploads, versions

logging.basicConfig(
    level=getattr(logging, os.getenv("LOG_LEVEL", "INFO").upper(), logging.INFO),
    format="%(asctime)s [%(name)s] %(levelname)s  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)

app = FastAPI(title="cloudx object-store-api", version="1.0.0")


@app.exception_handler(PathEscape)
async def _bad_name(_: Request, exc: PathEscape):
    return JSONResponse(status_code=400, content={"detail": str(exc)})

app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins(),
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(RequestIDMiddleware)


@app.on_event("startup")
def startup():
    require_schema(engine, "object_store")
    sweeper.start()


try:
    from shared.metrics import setup_metrics
    setup_metrics(app, "object-store-api")
except Exception:  # best-effort: /metrics is optional, the API must still start
    pass


@app.get("/health")
def health():
    return {"status": "ok", "service": "object-store-api"}


@app.get("/healthcheck")
def healthcheck(db: DB):
    try:
        db.execute(text("SELECT 1"))
        return {"status": "ok", "checks": {"db": True}}
    except Exception as exc:
        return {"status": "error", "checks": {"db": False, "error": str(exc)}}


app.include_router(bucket_types.router)
app.include_router(buckets.router)
app.include_router(signed.router)
app.include_router(uploads.router)
app.include_router(versions.router)
app.include_router(objects.router)
