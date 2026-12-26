import requests
from fastapi import HTTPException
from shared.domain import can_see
from shared.rpc import RPCClient, host_queue
from sqlalchemy import text

from .config import log
from .db import SessionLocal

# ── RPC Client (initialized on startup) ───────────────────────────────────────
_rpc: RPCClient | None = None
LEGACY_COMPUTE_HOST = "single-node"  # what compute workers recorded as server.host before multi-node: the shared queue
# ── HTTP helpers ───────────────────────────────────────────────────────────────

def _response_detail(response: requests.Response) -> str:
    try:
        return response.json().get("detail", response.text)
    except ValueError:
        return response.text


def get_server(ref: str, current: dict | None = None) -> dict:
    """Resolve a server (id or name) for attach/detach flows.

    Queries the shared PostgreSQL compute_servers table directly instead of
    calling compute-api over HTTP — that endpoint requires an auth token this
    service-to-service call never had (the same silent-401 class of bug as the
    port-cleanup one). All CloudX services share one database.

    Server names are unique per project, so a name is looked up as compute-api does: the caller's own project first,
    then the projects it may see (`current` None: every project); two left is a 409. The caller still checks access.
    """
    with SessionLocal() as db:
        by_id = db.execute(text("SELECT id, name, status, project_id FROM compute_servers WHERE id = :ref AND status != 'DELETED'"),
                           {"ref": ref}).mappings().first()
        rows = [by_id] if by_id else db.execute(
            text("SELECT id, name, status, project_id FROM compute_servers WHERE name = :ref AND status != 'DELETED'"),
            {"ref": ref},
        ).mappings().all()
    rows = [dict(r) for r in rows if current is None or can_see(current, r["project_id"])]
    own = current.get("project_id") if current else None
    pick = [r for r in rows if own and r["project_id"] == own] or rows
    if len(pick) > 1:
        raise HTTPException(status_code=409, detail=f"several servers are named '{ref}'; use the id")
    if not pick:
        raise HTTPException(status_code=404, detail=f"server '{ref}' not found")
    return pick[0]


def server_placement(server_id: str) -> dict | None:
    """What an online volume migration needs to know about a server: its status, the compute host and libvirt domain it runs
    as, which volume is its root, and whether it is locked. None when the server is gone."""
    with SessionLocal() as db:
        row = db.execute(
            text("SELECT id, status, host, libvirt_domain_name, root_volume_id, locked FROM compute_servers"
                 " WHERE id = :id AND status != 'DELETED'"),
            {"id": server_id},
        ).mappings().first()
    return dict(row) if row else None


def server_locked(server_id: str) -> bool:
    """True when the server is locked (compute_servers.locked). A server that is gone is not locked."""
    with SessionLocal() as db:
        return bool(db.execute(text("SELECT locked FROM compute_servers WHERE id = :id"), {"id": server_id}).scalar())


# ── RPC helpers ────────────────────────────────────────────────────────────────

def worker_host(payload: dict) -> str | None:
    """Storage node that owns the volume/snapshot a message is about (None = any worker)."""
    from .lookups import snapshot_host
    from .models import Snapshot, Volume

    if payload.get("host"):
        return payload["host"]
    with SessionLocal() as db:
        volume_id = payload.get("volume_id")
        if not volume_id and payload.get("snapshot_id"):
            snapshot = db.get(Snapshot, payload["snapshot_id"])
            return snapshot_host(snapshot, db.get(Volume, snapshot.volume_id)) if snapshot else None
        volume = db.get(Volume, volume_id) if volume_id else None
    return volume.host if volume else None


def cast_to_worker(method: str, payload: dict) -> None:
    """Fire-and-forget to the block-store-worker that owns the volume (any worker if it has no host)."""
    global _rpc
    if _rpc is None:
        try:
            from .config import RABBITMQ_URL
            _rpc = RPCClient(RABBITMQ_URL)
        except Exception:  # best-effort: RPC broker unavailable, cast is dropped
            pass
    host = worker_host(payload)
    if _rpc is not None:
        _rpc.cast(host_queue("block-store", host), method, payload)
    log.info("CAST block-store.%s for %s (host=%s)", method,
             payload.get("volume_id") or payload.get("snapshot_id", "?"), host or "any")


def cast_to_compute(host: str, method: str, payload: dict) -> None:
    """Fire-and-forget to the compute worker of `host` (the node that runs the server a volume is attached to)."""
    global _rpc
    if _rpc is None:
        from .config import RABBITMQ_URL
        _rpc = RPCClient(RABBITMQ_URL)
    _rpc.cast(host_queue("compute", None if host == LEGACY_COMPUTE_HOST else host), method, payload)
    log.info("CAST compute.%s for server %s (host=%s)", method, payload.get("id", "?"), host)


def call_worker(host: str | None, method: str, payload: dict, timeout: int = 30) -> dict:
    """Synchronous RPC to the block-store-worker on *host*; raises when the broker is missing or the worker answers with an error."""
    if _rpc is None:
        raise RuntimeError("RPC broker not connected")
    reply = _rpc.call(host_queue("block-store", host), method, payload, timeout=timeout)
    if reply.get("error"):
        raise RuntimeError(reply["error"])
    return reply

def publish_event(event_type: str, payload: dict) -> None:
    """Never raises: what happened to the volume stands without a broker."""
    try:
        if _rpc is not None:
            _rpc.publish_event(event_type, payload)
    except Exception as exc:
        log.warning("event %s not sent: %s", event_type, exc)

def start_rpc(url: str) -> None:
    global _rpc
    _rpc = RPCClient(url)
