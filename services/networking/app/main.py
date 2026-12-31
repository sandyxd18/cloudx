from shared.config import load_service_config

load_service_config("networking-api")

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from shared.request_id_middleware import RequestIDMiddleware
from shared.cors import cors_origins
from shared.schema import require_schema
from sqlalchemy import text

from . import qos_ovn, reconciler
from .bootstrap import (bootstrap_announcements, bootstrap_default_security_group, bootstrap_metadata_nat_exemption, bootstrap_metadata_ports,
                        bootstrap_orphan_snat, bootstrap_port_forwardings, bootstrap_router_advertisements,
                        report_misplaced_floating_ips)
from .config import log
from .db import DB, SessionLocal, engine
from .routers import (
    discovery,
    floating_ips,
    l3,
    lb_ports,
    metadata,
    networks,
    port_forwarding,
    ports,
    qos,
    rbac,
    routing,
    segments,
    security_groups,
    subnet_pools,
    address_scopes,
    subnets,
    trunks,
    vpn,
    bgp_agent,
)

app = FastAPI(title="cloudx networking-api", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins(),
    allow_methods=["*"],
    allow_headers=["*"],
)

if RequestIDMiddleware:
    app.add_middleware(RequestIDMiddleware)

try:
    from shared.metrics import setup_metrics
    setup_metrics(app, "networking-api")
except Exception as exc:
    log.warning("metrics endpoint disabled: %s", exc)

@app.on_event("startup")
def startup():
    require_schema(engine, "networking")
    try:
        bootstrap_default_security_group()
    except Exception as exc:
        print(f"default security group bootstrap skipped: {exc}", flush=True)
    try:
        bootstrap_router_advertisements()
    except Exception as exc:
        print(f"router advertisements bootstrap skipped: {exc}", flush=True)
    try:
        bootstrap_metadata_nat_exemption()
    except Exception as exc:
        print(f"metadata NAT exemption bootstrap skipped: {exc}", flush=True)
    try:
        bootstrap_orphan_snat()
    except Exception as exc:
        print(f"orphan SNAT cleanup skipped: {exc}", flush=True)
    try:
        bootstrap_announcements()
    except Exception as exc:
        print(f"floating IP announcement skipped: {exc}", flush=True)
    try:
        bootstrap_port_forwardings()
    except Exception as exc:
        print(f"port forwarding repair skipped: {exc}", flush=True)
    try:
        report_misplaced_floating_ips()
    except Exception as exc:
        print(f"floating IP check skipped: {exc}", flush=True)
    try:
        bootstrap_metadata_ports()
    except Exception as exc:
        print(f"metadata ports bootstrap skipped: {exc}", flush=True)
    try:
        with SessionLocal() as db:
            qos_ovn.restore_all(db)
    except Exception as exc:
        print(f"port QoS restore skipped: {exc}", flush=True)
    try:
        reconciler.start_port_security_thread()
    except Exception as exc:
        print(f"port security pass skipped: {exc}", flush=True)

@app.get("/health")
def health():
    return {"status": "ok", "service": "networking-api"}

@app.get("/healthcheck")
def healthcheck(db: DB):
    """Standard CloudX health check endpoint.
    Checks: database connectivity.
    Returns: {status, checks: {db}} compatible with OpenStack-style health format.
    """
    checks = {}
    overall = "up"
    # DB check
    try:
        db.execute(text("SELECT 1"))
        checks["db"] = "ok"
    except Exception as exc:
        checks["db"] = f"error: {exc}"
        overall = "degraded"
    return {"status": overall, "checks": checks}


app.include_router(networks.router)
app.include_router(subnets.router)
app.include_router(l3.router)
app.include_router(routing.router)
app.include_router(vpn.router)
app.include_router(ports.router)
app.include_router(lb_ports.router)
app.include_router(floating_ips.router)
app.include_router(security_groups.router)
app.include_router(qos.router)
app.include_router(subnet_pools.router)
app.include_router(address_scopes.router)
app.include_router(segments.router)
app.include_router(rbac.router)
app.include_router(port_forwarding.router)
app.include_router(discovery.router)
app.include_router(trunks.router)
app.include_router(bgp_agent.router)
app.include_router(metadata.router)
