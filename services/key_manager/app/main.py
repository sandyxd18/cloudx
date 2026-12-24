from shared.config import load_service_config

load_service_config("key-manager-api")

"""
cloudx Key Manager API — Barbican-like secret management service
================================================================

Key management for LUKS encryption keys, TLS certificates and other secrets (docs/key-manager.md).
"""
import logging

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from shared.cors import cors_origins
from shared.request_id_middleware import RequestIDMiddleware
from shared.schema import require_schema

from .db import engine
from .routers import acls, consumers, containers, internal, internal_containers, orders, secrets

log = logging.getLogger("key-manager-api")

app = FastAPI(title="cloudx Key Manager API", version="1.0.0")

app.add_middleware(RequestIDMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins(),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.on_event("startup")
def startup():
    require_schema(engine, "key_manager")


try:
    from shared.metrics import setup_metrics
    setup_metrics(app, "key-manager-api")
except Exception:  # best-effort: /metrics is optional, the API must still start
    pass


@app.get("/health")
def health():
    return {"status": "ok", "service": "key-manager-api"}


app.include_router(secrets.router)
app.include_router(internal.router)
app.include_router(internal_containers.router)
app.include_router(containers.router)
app.include_router(orders.router)
app.include_router(acls.router)
app.include_router(consumers.router)
