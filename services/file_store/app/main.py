from shared.config import load_service_config

load_service_config("file-store-api")

"""cloudx file-store API (Manila-like): NFS shares on a tenant network, their snapshots and per-IP access rules (docs/file-store.md).
file-store-worker does the work: it asks for it with /internal/fs-agent and says how it went."""

import logging
import os

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from shared.cors import cors_origins
from shared.request_id_middleware import RequestIDMiddleware
from shared.schema import require_schema

from . import nodes
from .db import engine
from .routers import access_rules, internal, share_networks, shares, snapshots
from .routers import nodes as node_routes

logging.basicConfig(level=getattr(logging, os.getenv("LOG_LEVEL", "INFO").upper(), logging.INFO),
                    format="%(asctime)s [%(name)s] %(levelname)s  %(message)s", datefmt="%Y-%m-%d %H:%M:%S")

app = FastAPI(title="cloudx file-store-api", version="1.0.0")
app.add_middleware(CORSMiddleware, allow_origins=cors_origins(), allow_methods=["*"], allow_headers=["*"])
app.add_middleware(RequestIDMiddleware)
for part in (share_networks, shares, access_rules, snapshots, node_routes, internal):
    app.include_router(part.router)


@app.on_event("startup")
def startup():
    require_schema(engine, "file_store")
    nodes.start()


@app.get("/health")
def health():
    return {"status": "ok"}
