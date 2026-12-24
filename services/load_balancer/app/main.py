from shared.config import load_service_config

load_service_config("load-balancer-api")

"""cloudx load-balancer API (Octavia-like): NLBs (L4) in OVN on every node, ALBs (L7) as HAProxy on a compute node (docs/load-balancer.md)."""

import logging
import os

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from shared.catalog_http import install_catalog_error_handler
from shared.cors import cors_origins
from shared.request_id_middleware import RequestIDMiddleware
from shared.schema import require_schema
from sqlalchemy import text

from . import controller
from .db import DB, engine
from .routers import agent, certificates, listeners, load_balancers, pools

logging.basicConfig(level=getattr(logging, os.getenv("LOG_LEVEL", "INFO").upper(), logging.INFO),
                    format="%(asctime)s [%(name)s] %(levelname)s  %(message)s", datefmt="%Y-%m-%d %H:%M:%S")

app = FastAPI(title="cloudx load-balancer-api", version="1.0.0")
app.add_middleware(CORSMiddleware, allow_origins=cors_origins(), allow_methods=["*"], allow_headers=["*"])
app.add_middleware(RequestIDMiddleware)
install_catalog_error_handler(app)
for part in (load_balancers, listeners, pools, agent, certificates):
    app.include_router(part.router)


@app.on_event("startup")
def startup():
    require_schema(engine, "load_balancer")
    controller.start()


try:
    from shared.metrics import setup_metrics
    setup_metrics(app, "load-balancer-api")
except Exception:  # best-effort: /metrics is optional, the API must still start
    pass


@app.get("/health")
def health():
    return {"status": "ok", "service": "load-balancer-api"}


@app.get("/healthcheck")
def healthcheck(db: DB):
    try:
        db.execute(text("SELECT 1"))
        return {"status": "ok", "checks": {"db": True}}
    except Exception as exc:
        return {"status": "error", "checks": {"db": False, "error": str(exc)}}
