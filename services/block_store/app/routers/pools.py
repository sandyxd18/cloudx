"""GET /scheduler-stats/get_pools (admin): the LVM storage nodes with their size and free space, as Cinder's pools.

Each node's block-store worker answers for its volume group; one that does not answer is listed with `error` and no
capacity. `allocated_capacity_gb` is what block-store has placed on the node (volume sizes)."""
from fastapi import APIRouter, HTTPException
from shared.auth_middleware import CurrentUser
from sqlalchemy import func, select

from .. import clients
from ..db import DB
from ..models import Volume
from ..service import lvm_hosts

router = APIRouter()


@router.get("/scheduler-stats/get_pools")
def get_pools(current: CurrentUser, db: DB):
    if current.get("role") != "admin":   # node names and their free space are for operators (as `node` in os-migrate_volume)
        raise HTTPException(status_code=403, detail="admin role required")
    hosts = lvm_hosts()
    allocated = dict(db.execute(
        select(Volume.host, func.coalesce(func.sum(Volume.size_gb), 0))
        .where(Volume.host.in_(hosts), Volume.backend == "lvm", Volume.status != "deleting")
        .group_by(Volume.host)
    ).all()) if hosts else {}
    pools = []
    for host in hosts:
        caps = {"host": host, "volume_backend_name": "lvm", "allocated_capacity_gb": int(allocated.get(host, 0)),
                "total_capacity_gb": None, "free_capacity_gb": None}
        try:
            stats = clients.call_worker(host, "pool_stats", {}, timeout=10)
            caps.update(total_capacity_gb=stats["total_gb"], free_capacity_gb=stats["free_gb"])
        except Exception as exc:   # a node that does not answer is still listed, without capacity
            caps["error"] = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
        pools.append({"name": f"{host}@lvm#lvm", "capabilities": caps})
    return {"pools": pools}
