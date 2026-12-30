from typing import Annotated
from urllib.parse import urlencode
import requests
from fastapi import APIRouter, Depends, HTTPException
from shared import policy
from shared.auth_middleware import AdminOrInternal, CurrentUser, require_user_or_internal
from shared.catalog import CatalogError
from shared.events import about
from shared.internal import internal_headers
from shared.refs import path_ref
from sqlalchemy import select

from .. import clients
from ..config import (
    block_store_api_url,
    image_api_url,
    networking_api_url,
    placement_api_url,
    log,
)
from ..db import DB
from ..lookups import get_flavor, refuse_encrypted_root, refuse_while_root_moves, require_flavor, require_server, require_settled_server, require_unlocked_server
from ..models import Server, ServerGroup
from ..schemas import (
    ServerPasswordIn,
    ServerPortIn,
    ServerRebootIn,
    ServerRebuildIn,
    ServerRescueIn,
    ServerResizeIn,
    ServerSnapshotIn,
    ServerStopIn,
    VolumeAttachIn,
)
from ..serializers import obj_to_dict
from ..service import (check_resize_quota, claim_size, comma_list, format_comma_list, release_allocation, require_reach, segment_hosts, server_worker_payload,
                       trusted_certificates)

router = APIRouter()


@router.post("/servers/{ref}/start")
def start_server(ref: str, current: Annotated[dict, Depends(policy.require("compute:server:start"))], db: DB):
    server = require_settled_server(db, ref, current)
    server.status = "STARTING"
    db.commit()
    clients.cast_to_worker("start", server_worker_payload(server))
    db.refresh(server)
    return obj_to_dict(server)


@router.post("/servers/{ref}/stop")
def stop_server(ref: str, current: Annotated[dict, Depends(policy.require("compute:server:stop"))], db: DB, payload: ServerStopIn | None = None):
    server = require_settled_server(db, ref, current)
    server.status = "STOPPING"
    db.commit()
    clients.cast_to_worker("stop", {**server_worker_payload(server), "force": bool(payload and payload.force)})
    db.refresh(server)
    return obj_to_dict(server)


@router.post("/servers/{ref}/reboot")
def reboot_server(ref: str, current: Annotated[dict, Depends(policy.require("compute:server:reboot"))], db: DB, payload: ServerRebootIn = None):
    server = require_settled_server(db, ref, current)
    rtype = payload.type if payload else "soft"
    server.status = "REBOOT"
    db.commit()
    clients.cast_to_worker("reboot", {**server_worker_payload(server), "reboot_type": rtype})
    db.refresh(server)
    return obj_to_dict(server)


@router.post("/servers/{ref}/pause")
def pause_server(ref: str, current: CurrentUser, db: DB):
    server = require_settled_server(db, ref, current)
    server.status = "PAUSING"
    db.commit()
    clients.cast_to_worker("pause", server_worker_payload(server))
    db.refresh(server)
    return obj_to_dict(server)


@router.post("/servers/{ref}/trigger-crash-dump", status_code=202)
def trigger_crash_dump(ref: str, current: Annotated[dict, Depends(policy.require("compute:server:trigger-crash-dump"))], db: DB):
    """NMI to the guest. What it does with it is its own matter (a dump needs kdump), so the status stays."""
    server = require_unlocked_server(db, ref, current)
    if server.status not in ("ACTIVE", "PAUSED", "RESCUE"):
        raise HTTPException(status_code=409, detail=f"server must be ACTIVE, PAUSED or RESCUE for a crash dump; current status is {server.status}")
    clients.cast_to_worker("trigger_crash_dump", server_worker_payload(server))
    return obj_to_dict(server)


@router.post("/servers/{ref}/resume")
def resume_server(ref: str, current: CurrentUser, db: DB):
    server = require_settled_server(db, ref, current)
    server.status = "RESUMING"
    db.commit()
    clients.cast_to_worker("resume", server_worker_payload(server))
    db.refresh(server)
    return obj_to_dict(server)


@router.post("/servers/{ref}/suspend")
def suspend_server(ref: str, current: CurrentUser, db: DB):
    server = require_settled_server(db, ref, current)
    server.status = "SUSPENDING"
    db.commit()
    clients.cast_to_worker("suspend", server_worker_payload(server))
    db.refresh(server)
    return obj_to_dict(server)


@router.post("/servers/{ref}/unsuspend")
def unsuspend_server(ref: str, current: CurrentUser, db: DB):
    server = require_unlocked_server(db, ref, current)
    if server.status != "SUSPENDED":
        raise HTTPException(status_code=409, detail=f"server must be SUSPENDED to unsuspend; current status is {server.status}")
    server.status = "RESUMING"
    db.commit()
    clients.cast_to_worker("unsuspend", server_worker_payload(server))
    db.refresh(server)
    return obj_to_dict(server)


@router.post("/servers/{ref}/resize")
def resize_server(ref: str, payload: ServerResizeIn, current: Annotated[dict, Depends(policy.require("compute:server:resize"))], db: DB):
    server = require_unlocked_server(db, ref, current)
    if server.status == "VERIFY_RESIZE":
        raise HTTPException(status_code=409, detail="server has a resize to confirm or revert (confirmResize or revertResize) before it can be resized again")
    if server.status not in ("ACTIVE", "SHUTOFF"):
        raise HTTPException(status_code=409, detail=f"server must be ACTIVE or SHUTOFF to resize; current status is {server.status}")
    refuse_while_root_moves(server)
    flavor = require_flavor(db, payload.flavor, current)
    check_resize_quota(db, server, flavor.vcpus, flavor.ram_mb)
    # the larger of both until it is confirmed, so that a revert always fits
    claim_size(server, max(flavor.vcpus, server.vcpus or 0), max(flavor.ram_mb, server.ram_mb or 0))
    # Snapshot original flavor for potential revert
    server.original_flavor = server.flavor
    server.original_vcpus = server.vcpus
    server.original_ram_mb = server.ram_mb
    server.original_status = server.status  # a stopped server must end stopped, or auto-recovery starts it
    server.flavor = flavor.name  # servers.py stores the name here too
    server.flavor_name = flavor.name
    server.vcpus = flavor.vcpus
    server.ram_mb = flavor.ram_mb
    server.disk_gb = flavor.disk_gb
    server.status = "RESIZE"
    db.commit()
    clients.cast_to_worker("resize", {**server_worker_payload(server),
        "new_vcpus": flavor.vcpus, "new_ram_mb": flavor.ram_mb})
    db.refresh(server)
    return {**obj_to_dict(server), "new_flavor": flavor.name}


@router.post("/servers/{ref}/confirmResize")
def confirm_resize(ref: str, current: CurrentUser, db: DB):
    """Accept the new size: the worker leaves a resized server in VERIFY_RESIZE until this (or revertResize) is called.
    A server that an older version left ACTIVE with its rollback snapshot can be confirmed too."""
    server = require_unlocked_server(db, ref, current)
    waiting = server.status == "VERIFY_RESIZE" or (server.status == "ACTIVE" and server.original_flavor)
    if not waiting:
        raise HTTPException(status_code=409, detail=f"server is not in VERIFY_RESIZE status (current: {server.status})")
    try:
        claim_size(server, server.vcpus, server.ram_mb)
    except (HTTPException, requests.RequestException) as exc:   # it keeps the larger place, which is safe
        log.warning("resize of %s confirmed, but placement did not change its place: %s", server.id, exc)
    if (server.vcpus, server.ram_mb) != (server.original_vcpus, server.original_ram_mb):
        server.lease_id = None   # a lease has places of one size
    server.status = server.original_status or "ACTIVE"
    server.original_flavor = None
    server.original_vcpus = None
    server.original_ram_mb = None
    server.original_status = None
    server.resize_pending_since = None
    db.commit()
    db.refresh(server)
    return obj_to_dict(server)


@router.post("/servers/{ref}/revertResize")
def revert_resize(ref: str, current: CurrentUser, db: DB):
    """Go back to the size before the resize: from VERIFY_RESIZE, from a resize that failed (ERROR), or from one that an
    older version left ACTIVE. The worker does the change and sets ACTIVE."""
    server = require_unlocked_server(db, ref, current)
    if not server.original_flavor:
        raise HTTPException(status_code=409, detail="no resize snapshot found for this server")
    if server.status not in ("VERIFY_RESIZE", "ACTIVE", "ERROR"):
        raise HTTPException(status_code=409, detail=f"server must be in VERIFY_RESIZE status to revert a resize (current: {server.status})")
    vcpus, ram_mb = server.original_vcpus or server.vcpus, server.original_ram_mb or server.ram_mb
    check_resize_quota(db, server, vcpus, ram_mb)
    claim_size(server, vcpus, ram_mb)
    # original_flavor is a name, or an id on a server resized before the name was stored
    original_flavor = get_flavor(db, server.original_flavor)
    server.flavor = server.original_flavor
    server.flavor_name = original_flavor.name if original_flavor else server.original_flavor
    server.vcpus = server.original_vcpus
    server.ram_mb = server.original_ram_mb
    target_status = server.original_status or "ACTIVE"
    server.original_flavor = None
    server.original_vcpus = None
    server.original_ram_mb = None
    server.original_status = None
    server.resize_pending_since = None
    server.status = "RESIZE"
    db.commit()
    clients.cast_to_worker("resize", {**server_worker_payload(server), "new_vcpus": server.vcpus,
        "new_ram_mb": server.ram_mb, "_revert": True, "_target_status": target_status})
    db.refresh(server)
    return obj_to_dict(server)


def ports_of(server) -> tuple[dict, list[dict]]:
    """The primary port and every port of the server, primary first. The worker makes one NIC per port and describes
    each in the config drive, so an action that builds the domain again needs the ports, not only their ids."""
    url = networking_api_url()
    port = clients.api_get(f"{url}/ports/{server.port_id}")
    return port, [port] + [clients.api_get(f"{url}/ports/{p}") for p in comma_list(server.extra_port_ids)]


@router.post("/servers/{ref}/rebuild")
def rebuild_server(ref: str, payload: ServerRebuildIn, current: Annotated[dict, Depends(policy.require("compute:server:rebuild"))], db: DB):
    server = require_settled_server(db, ref, current)
    image = clients.api_get(f"{image_api_url()}/images/{path_ref(payload.image)}", caller=current)
    refuse_encrypted_root(server, "rebuild", strict=True)
    refuse_while_root_moves(server)
    # as Nova: no field keeps the server's list, a new one replaces it, null (or []) goes back to the cloud's default
    replace = "trusted_image_certificates" in payload.model_fields_set
    trusted = trusted_certificates(payload.trusted_image_certificates, current) if replace else None
    port, ports = ports_of(server)
    if replace:
        server.trusted_image_certificates = trusted
    server.image_id = image["id"]
    server.status = "REBUILD"
    db.commit()
    clients.cast_to_worker("rebuild", {**server_worker_payload(server, port, ports), "image": image})
    db.refresh(server)
    return obj_to_dict(server)


@router.post("/servers/{ref}/rescue")
def rescue_server(ref: str, payload: ServerRescueIn, current: Annotated[dict, Depends(policy.require("compute:server:rescue"))], db: DB):
    server = require_settled_server(db, ref, current)
    rescue_image_id = server.image_id
    if payload.image:
        rescue_img = clients.api_get(f"{image_api_url()}/images/{path_ref(payload.image)}", caller=current)
        rescue_image_id = rescue_img["id"]
    refuse_encrypted_root(server, "rescue")
    refuse_while_root_moves(server)
    port, ports = ports_of(server)
    server.status = "RESCUE"
    db.commit()
    clients.cast_to_worker("rescue", {**server_worker_payload(server, port, ports), "rescue_image_id": rescue_image_id})
    db.refresh(server)
    return obj_to_dict(server)


@router.post("/servers/{ref}/unrescue")
def unrescue_server(ref: str, current: CurrentUser, db: DB):
    server = require_settled_server(db, ref, current)
    port, ports = ports_of(server)
    server.status = "UNRESCUING"
    db.commit()
    clients.cast_to_worker("unrescue", server_worker_payload(server, port, ports))
    db.refresh(server)
    return obj_to_dict(server)


@router.post("/servers/{ref}/password")
def set_server_password(ref: str, payload: ServerPasswordIn, current: Annotated[dict, Depends(policy.require("compute:server:set-password"))], db: DB):
    server = require_settled_server(db, ref, current)
    clients.cast_to_worker("set_password", {**server_worker_payload(server), "password": payload.password})
    return {"server": server.name, "status": "password injection requested"}


@router.delete("/servers/{ref}")
def delete_server(ref: str, current: Annotated[dict, Depends(policy.require("compute:server:delete", require_user_or_internal))], db: DB, keep_root_volume: bool = False):
    server = require_settled_server(db, ref, current)
    original_name = server.name
    try:
        block_store_url, networking_url = block_store_api_url(), networking_api_url()
    except CatalogError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    # Remove from server group if member
    if server.server_group_id:
        sg = db.get(ServerGroup, server.server_group_id)
        if sg:
            members = [m for m in (sg.members or "").split(",") if m and m != server.id]
            sg.members = ",".join(members) or None
    server.status = "DELETING"
    db.commit()
    release_allocation(server.id)
    # Cast delete to worker — worker will:
    # 1. Destroy libvirt domain
    # 2. Cleanup ports and volumes via HTTP
    # 3. Call conductor to mark DELETED or hard-delete
    clients.cast_to_worker("delete_instance", {
        **server_worker_payload(server),
        "_original_name": original_name,
        "_keep_root_volume": keep_root_volume,
        "_root_volume_id": server.root_volume_id,
        "_port_id": server.port_id,
        "_extra_port_ids": server.extra_port_ids,
        "_block_store_url": block_store_url,
        "_networking_url": networking_url,
    })
    try:
        clients._rpc.publish_event("compute.instance.delete.start", {
            "server_id":  server.id,
            "name":       original_name,
            "status":     "DELETING",
            **about(server.project_id, current),
        })
    except Exception as exc:
        log.warning("compute.instance.delete.start event not published: %s", exc)
    return {"status": "deleting", "id": server.id, "name": original_name}


@router.get("/servers/{ref}/migration-candidates")
def list_migration_candidates(ref: str, current: CurrentUser, db: DB):
    """List possible target hosts for live migration."""
    server = require_server(db, ref, current)
    try:
        r = requests.get(
            f"{placement_api_url()}/compute_nodes",
            headers=internal_headers(),
            timeout=10,
        )
        if r.status_code == 200:
            nodes = r.json().get("compute_nodes", [])
            # Exclude current host
            current_host = server.host or "single-node"
            candidates = [n for n in nodes if n.get("host") != current_host]
            return {"current_host": current_host, "candidates": candidates}
    except Exception as e:
        log.warning("Failed to get migration candidates: %s", e)
    return {"current_host": server.host or "single-node", "candidates": []}


@router.post("/servers/{ref}/snapshots", status_code=202)
def create_server_snapshot(ref: str, payload: ServerSnapshotIn, current: Annotated[dict, Depends(policy.require("compute:server:snapshot"))], db: DB):
    """Image of the server's root volume. Block-store snapshots the volume and its worker uploads the snapshot to
    image-api, so the image appears when that ends; a failure leaves the volume snapshot in `error` with the reason."""
    server = require_server(db, ref, current)
    if not server.root_volume_id:
        raise HTTPException(status_code=409, detail="server has no root volume")
    try:
        image_url = image_api_url()  # resolved before the first side effect: no orphan volume snapshot on failure
    except CatalogError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    path_ref(payload.name)   # a name that cannot be a path segment ('.', '..') could never be addressed: 404 as before
    # image names are unique per project: only an image of the server's project takes the name (the list's `name`
    # filter is a substring, so the match is checked here)
    query = urlencode({"owner": server.project_id or "", "name": payload.name, "limit": 1000})
    listed = clients.api_get(f"{image_url}/images?{query}").get("items", [])
    if any(i.get("name") == payload.name for i in listed):
        raise HTTPException(status_code=409, detail=f"image '{payload.name}' already exists")
    snap = clients.block_post(f"/volumes/{server.root_volume_id}/upload-image",
                              {"image_name": payload.name, "project_id": server.project_id})
    return {"server": server.name, "snapshot": snap, "image": {"name": payload.name, "status": "queued"}}


@router.post("/servers/{ref}/ports")
def add_server_port(ref: str, payload: ServerPortIn, current: Annotated[dict, Depends(policy.require("compute:server:add-port"))], db: DB):
    server = require_unlocked_server(db, ref, current)
    if server.status != "ACTIVE":
        raise HTTPException(status_code=409, detail=f"server must be ACTIVE to add a port; current status is {server.status}")
    port = clients.api_get(f"{networking_api_url()}/ports/{path_ref(payload.port)}", caller=current)
    if port.get("device_id") and port["device_id"] != server.id:
        raise HTTPException(status_code=409, detail="port is in use")
    if port["id"] in [server.port_id, *comma_list(server.extra_port_ids)]:
        raise HTTPException(status_code=409, detail="port is already attached to server metadata")
    # A secondary port carries no device_id: look for it among the ports of the other live servers.
    for other in db.scalars(select(Server).where(Server.id != server.id, Server.status != "DELETED")):
        if port["id"] == other.port_id or port["id"] in comma_list(other.extra_port_ids):
            raise HTTPException(status_code=409, detail="port is in use")
    require_reach(segment_hosts(port_ids=[port["id"]]), server.host)
    # Update DB immediately, cast hotplug to worker
    server.extra_port_ids = format_comma_list([*comma_list(server.extra_port_ids), port["id"]])
    db.commit()
    clients.cast_to_worker("attach_port", {**server_worker_payload(server), "port": port})
    db.refresh(server)
    return {"status": "attaching", "server_id": server.id, "port_id": port["id"]}


@router.delete("/servers/{ref}/ports/{port_ref}")
def remove_server_port(ref: str, port_ref: str, current: Annotated[dict, Depends(policy.require("compute:server:remove-port"))], db: DB):
    server = require_settled_server(db, ref, current)
    extra = comma_list(server.extra_port_ids)
    port = clients.api_get(f"{networking_api_url()}/ports/{path_ref(port_ref)}")
    if port["id"] not in extra:
        raise HTTPException(status_code=404, detail="port is not an attached secondary port")
    server.extra_port_ids = format_comma_list([item for item in extra if item != port["id"]])
    db.commit()
    clients.cast_to_worker("detach_port", {**server_worker_payload(server), "port": port})
    db.refresh(server)
    return {"status": "detaching", "server_id": server.id, "port_id": port["id"]}


def _volume_for_worker(payload: VolumeAttachIn) -> dict:
    """The body as it came, without `max_iops` and `max_throughput` when the volume's type sets none."""
    return payload.model_dump(exclude={key for key in ("max_iops", "max_throughput", "encryption_key_id") if getattr(payload, key) is None})


# Service-to-service (an admin or the internal token, never open): block-store calls these after it has checked the
# volume, its project and the server lock.
@router.post("/servers/{ref}/volumes/attach")
def attach_volume(ref: str, payload: VolumeAttachIn, current: AdminOrInternal, db: DB):
    server = require_unlocked_server(db, ref, current)
    if server.status != "ACTIVE":
        raise HTTPException(status_code=409, detail=f"server must be ACTIVE to attach volume; current status is {server.status}")
    clients.cast_to_worker("attach_volume", {**server_worker_payload(server), "volume": _volume_for_worker(payload)})
    return {"status": "attaching", "server_id": server.id, "volume_id": payload.volume_id}


@router.post("/servers/{ref}/volumes/detach")
def detach_volume(ref: str, payload: VolumeAttachIn, current: AdminOrInternal, db: DB):
    server = require_unlocked_server(db, ref, current)
    if server.status not in {"ACTIVE", "SHUTOFF"}:
        raise HTTPException(status_code=409, detail=f"server must be ACTIVE or SHUTOFF to detach volume; current status is {server.status}")
    clients.cast_to_worker("detach_volume", {**server_worker_payload(server), "volume": _volume_for_worker(payload)})
    return {"status": "detaching", "server_id": server.id, "volume_id": payload.volume_id}
