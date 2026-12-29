from typing import Annotated
from fastapi import APIRouter, Depends
from shared import policy
from shared.auth_middleware import CurrentUser, UserOrInternal, require_user_or_internal
from sqlalchemy import select

from ..db import DB
from ..lookups import require_server_group
from ..models import Server, ServerGroup
from ..schemas import ServerGroupIn
from ..serializers import obj_to_dict

router = APIRouter()


def _shown(db, *groups: ServerGroup) -> list[dict]:
    """With the ids of the servers that are in them."""
    rows = db.execute(select(Server.server_group_id, Server.id).where(Server.server_group_id.in_([g.id for g in groups]), Server.status != "DELETED").order_by(Server.created_at)).all()
    return [{**obj_to_dict(g), "members": [server for group, server in rows if group == g.id]} for g in groups]


# ── Server Groups ─────────────────────────────────────────────────────────────
@router.post("/server-groups", status_code=201)
def create_server_group(payload: ServerGroupIn, current: Annotated[dict, Depends(policy.require("compute:server-group:create", require_user_or_internal))], db: DB):
    sg = ServerGroup(
        name=payload.name,
        policy=payload.policy,
        project_id=current["project_id"],
    )
    db.add(sg)
    db.commit()
    db.refresh(sg)
    return _shown(db, sg)[0]


@router.get("/server-groups")
def list_server_groups(current: CurrentUser, db: DB):
    q = select(ServerGroup).where(ServerGroup.project_id == current["project_id"])
    groups = db.scalars(q).all()
    return {"items": _shown(db, *groups)}


@router.get("/server-groups/{ref}")
def show_server_group(ref: str, current: UserOrInternal, db: DB):
    sg = require_server_group(db, ref, current)
    return _shown(db, sg)[0]


@router.delete("/server-groups/{ref}", status_code=204)
def delete_server_group(ref: str, current: Annotated[dict, Depends(policy.require("compute:server-group:delete", require_user_or_internal))], db: DB):
    sg = require_server_group(db, ref, current)
    db.delete(sg)
    db.commit()
