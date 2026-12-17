from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from shared.domain import can_see, owns, sees_all
from . import clients
from .config import log
from .models import Flavor, Keypair, Server, ServerGroup


def get_server(db: Session, ref: str, current: dict | None = None):
    """By id, else by name among the servers `current` may see (None: an internal caller, who sees them all). Names are
    unique per project: the caller's own project first, then the others it may see; a server not yet deleted beats a
    deleted one. Two candidates left is a 409 (the id is needed)."""
    server = db.get(Server, ref)
    if server:
        return server
    rows = [s for s in db.scalars(select(Server).where(Server.name == ref)).all() if current is None or can_see(current, s.project_id)]
    rows = [s for s in rows if s.status != "DELETED"] or rows
    own = current.get("project_id") if current else None
    pick = [s for s in rows if own and s.project_id == own] or rows
    if len(pick) > 1:
        raise HTTPException(status_code=409, detail=f"several servers are named '{ref}'; use the id")
    return pick[0] if pick else None


def get_active_server_by_name(db: Session, name: str, project_id: str | None):
    """The server of `project_id` (the scope of a name) that is named `name` and not deleted."""
    return db.scalar(select(Server).where(Server.name == name, Server.status != "DELETED", _same_project(project_id)))


def free_deleted_server_name(db: Session, name: str, project_id: str | None) -> None:
    deleted = db.scalar(select(Server).where(Server.name == name, Server.status == "DELETED", _same_project(project_id)))
    if deleted:
        deleted.name = f"{deleted.name}-deleted-{deleted.id[:8]}"
        db.commit()


def _same_project(project_id: str | None):
    return Server.project_id.is_(None) if project_id is None else Server.project_id == project_id


def server_port_name(server_name: str, server_id: str) -> str:
    return f"{server_name}-{server_id[:8]}-port"


def require_server(db: Session, ref: str, current: dict | None = None):
    """current=None skips the project check (internal callers). Other projects' servers look like 404."""
    server = get_server(db, ref, current)
    if server and current and not can_see(current, server.project_id):
        server = None
    if not server:
        raise HTTPException(status_code=404, detail=f"server '{ref}' not found")
    return server


def require_unlocked_server(db: Session, ref: str, current: dict):
    """require_server for an action that changes the server: a locked server refuses a member. Admins pass (the internal
    token acts as admin), so does an owner who unlocks first."""
    server = require_server(db, ref, current)
    if server.locked and current.get("role") != "admin":
        raise HTTPException(status_code=409, detail="server is locked; unlock it first")
    return server


def require_settled_server(db: Session, ref: str, current: dict):
    """require_unlocked_server for a lifecycle action, which a MIGRATING server refuses: its domain may run on two
    nodes and the source worker drives it until the migration ends (the finish hook, worker-start recovery or an
    evacuate of a forced-down source settle it)."""
    server = require_unlocked_server(db, ref, current)
    if server.status == "MIGRATING":
        raise HTTPException(status_code=409,
                            detail="server is MIGRATING (a migration is in progress); retry when it has finished")
    return server


def refuse_while_root_moves(server) -> None:
    """409 while the server's root volume is migrating (copied to another backend or storage node under the running guest):
    rebuild, rescue, resize, shelve and the migrations would replace, stop or move the disk the copy follows, and the copy
    ends by deleting one of the two volumes. When block-store does not answer, the action goes on as before."""
    if not server.root_volume_id:
        return
    try:
        volume = clients.block_get(f"/volumes/{server.root_volume_id}")
    except Exception as exc:
        log.warning("could not read root volume %s of server %s: %s", server.root_volume_id, server.id, exc)
        return
    if volume.get("status") == "migrating":
        raise HTTPException(status_code=409, detail="the server's root volume is migrating; retry when the move has finished")


def require_server_group(db: Session, ref: str, current: dict) -> ServerGroup:
    """A server group by id, when it has no project or the caller may see its project (the project, the domain admin of
    its domain, the system admin); else by name in the caller's project. 404 otherwise, the same for both."""
    group = db.get(ServerGroup, ref)
    if group:
        if group.project_id and not can_see(current, group.project_id):
            group = None
    else:
        group = db.scalar(select(ServerGroup).where(ServerGroup.name == ref, ServerGroup.project_id == current["project_id"]))
    if not group:
        raise HTTPException(status_code=404, detail="server group not found")
    return group


def get_flavor(db: Session, ref: str):
    return db.get(Flavor, ref) or db.scalar(select(Flavor).where(Flavor.name == ref))


def require_flavor(db: Session, ref: str, current: dict | None = None):
    """current=None skips the visibility check (internal callers). A flavor that is not public is for admins only."""
    flavor = get_flavor(db, ref)
    if flavor and current is not None and current.get("role") != "admin" and not flavor.is_public:
        flavor = None
    if not flavor:
        raise HTTPException(status_code=404, detail=f"flavor '{ref}' not found")
    return flavor


def keypair_owner(current: dict, user_id: str | None = None) -> str | None:
    """Whose keypairs a call is about: the caller's own, or `user_id`, which only an admin or a domain admin may name."""
    if user_id is None or user_id == current.get("sub"):
        return current.get("sub")
    if current.get("role") != "admin" and not current.get("domain_admin"):
        raise HTTPException(status_code=403, detail="only an admin may name another user's keypairs")
    return user_id


def keypair_visible(current: dict, keypair: Keypair, owner: str | None) -> bool:
    """A keypair is its user's. An admin or domain admin naming a user reaches that user's keypairs (a domain admin only
    those made in a project of its domain); a keypair without an owner (from before owners existed) is for admins."""
    if keypair.user_id is None:
        return sees_all(current)
    if keypair.user_id != owner:
        return False
    return owner == current.get("sub") or owns(current, keypair.project_id)


def get_keypair(db: Session, ref: str, current: dict, user_id: str | None = None):
    """By id or by name among the keypairs of `user_id` (default: the caller). The synthetic internal caller (a service
    without a stated user) looks across every user, and two keypairs of one name are then a 409."""
    owner = keypair_owner(current, user_id)
    by_id = db.get(Keypair, ref)
    if current.get("sub") == "internal" and user_id is None:
        rows = [by_id] if by_id else db.scalars(select(Keypair).where(Keypair.name == ref)).all()
        if len(rows) > 1:
            raise HTTPException(status_code=409, detail=f"several keypairs are named '{ref}'; use the id")
        return rows[0] if rows else None
    if by_id and keypair_visible(current, by_id, owner):
        return by_id
    rows = db.scalars(select(Keypair).where(Keypair.name == ref, _keypair_of(owner))).all()
    for keypair in sorted(rows, key=lambda k: k.user_id is None):   # the user's own before an unowned one
        if keypair_visible(current, keypair, owner):
            return keypair
    return None


def _keypair_of(owner: str | None):
    """The rows a name lookup for `owner` considers: theirs, plus the unowned ones (kept only for an admin)."""
    return (Keypair.user_id == owner) | Keypair.user_id.is_(None)


def require_keypair(db: Session, ref: str, current: dict, user_id: str | None = None):
    keypair = get_keypair(db, ref, current, user_id)
    if not keypair:
        raise HTTPException(status_code=404, detail=f"keypair '{ref}' not found")
    return keypair


def refuse_encrypted_root(server, action: str, strict: bool = False) -> None:
    """409 for what a server with an encrypted root disk cannot do yet. With `strict` (rebuild, which would put a plain disk
    in place of the encrypted one) no answer from block-store stops the action (503); otherwise the action goes on, as with
    the check above (rescue cannot open the disk without its key, and block-store itself refuses to upload it)."""
    if not server.root_volume_id:
        return
    try:
        volume = clients.block_get(f"/volumes/{server.root_volume_id}")
    except Exception as exc:
        log.warning("could not read root volume %s of server %s: %s", server.root_volume_id, server.id, exc)
        if strict:
            raise HTTPException(status_code=503, detail="block-store did not answer; retry later") from exc
        return
    if volume.get("encrypted"):
        raise HTTPException(status_code=409, detail=f"{action} is not supported yet for a server whose root disk is encrypted")
