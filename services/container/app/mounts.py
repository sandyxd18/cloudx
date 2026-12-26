"""Volumes and shares in a container: found as the caller, taken for the container, and given back when it goes."""
import logging
import posixpath

import requests
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, field_validator, model_validator
from shared import catalog, policy
from shared.ct_validate import check_data_path
from shared.internal import internal_headers, on_behalf_headers

MOST = 8
log = logging.getLogger("container-api")
AWAY = (requests.RequestException, catalog.CatalogError, ValueError)


class MountIn(BaseModel):
    """One volume or one share, by id or name, and where the container sees it."""
    model_config = ConfigDict(extra="forbid")
    volume: str | None = None
    share: str | None = None
    path: str
    read_only: bool = False

    @field_validator("path")
    @classmethod
    def _path(cls, v):
        path = posixpath.normpath(check_data_path(v)).replace("//", "/")
        if path == "/":
            raise ValueError("path: a directory below /")
        return path

    @model_validator(mode="after")
    def _one(self):
        if bool(self.volume) == bool(self.share):
            raise ValueError("a mount is of a volume or of a share")
        return self


def check(mounts: list[MountIn], data_path: str | None) -> None:
    if len(mounts) > MOST:
        raise ValueError(f"mounts: at most {MOST}")
    paths = [m.path for m in mounts] + ([posixpath.normpath(data_path)] if data_path else [])
    if len(set(paths)) < len(paths):
        raise ValueError("mounts: each path only once")


def call(service: str, method: str, path: str, caller: dict | None = None, **kw) -> dict:
    """Ask another service, as the caller when there is one. What it refuses is refused with its words."""
    try:
        headers = on_behalf_headers(caller) if caller is not None else internal_headers()
        r = requests.request(method, f"{catalog.url(service).rstrip('/')}{path}", headers=headers, timeout=70, **kw)
    except AWAY as exc:
        raise HTTPException(502, f"{service}: {exc}"[:300]) from None
    if r.status_code >= 400:
        try:
            detail = r.json().get("detail")
        except ValueError:
            detail = None
        raise HTTPException(r.status_code if r.status_code in (400, 403, 404, 409) else 502, detail or f"{service} answered {r.status_code}")
    return r.json() if r.content else {}


def find(mounts: list[MountIn], project_id: str, current: dict) -> tuple[list[dict], str | None]:
    """What the caller named, and the node that has the first LVM volume."""
    found, near = [], None
    for m in mounts:
        ref = requests.utils.quote(m.volume or m.share, safe="")
        if m.volume:
            policy.check("block-store:volume:attach", current)
            v = call("volume", "GET", f"/volumes/{ref}", caller=current)
            if v["os-vol-tenant-attr:tenant_id"] != project_id:
                raise HTTPException(404, f"volume '{m.volume}' not found")
            found.append({"volume_id": v["id"], "path": m.path, "read_only": m.read_only})
            node, _, backend = v.get("os-vol-host-attr:host", "").partition("@")
            near = near or (node if backend.startswith("lvm") else None)
        else:
            s = call("file-store", "GET", f"/shares/{ref}", caller=current)
            if s["project_id"] != project_id:
                raise HTTPException(404, f"share '{m.share}' not found")
            if s["protocol"] != "NFS":
                raise HTTPException(409, f"share '{s['name']}' speaks {s['protocol']}: a container mounts only NFS shares")
            if s["status"] != "available":
                raise HTTPException(409, f"share '{s['name']}' is {s['status']}, not available")
            found.append({"share_id": s["id"], "source": s["export_location"], "path": m.path, "read_only": m.read_only})
    ids = [m.get("volume_id") or m["share_id"] for m in found]
    if len(set(ids)) < len(ids):
        raise HTTPException(422, "mounts: each volume and share only once")
    return found, near


def take(mounts: list[dict], container_id: str, ip: str, current: dict) -> None:
    """Take the volumes, and let the address of the container into the shares. All of them, or none."""
    try:
        for m in mounts:
            if "volume_id" in m:
                call("volume", "POST", f"/internal/volumes/{m['volume_id']}/attach-container", json={"container_id": container_id})
                m["taken"] = True
            else:
                m["rule_id"] = _let_in(m, ip, current)
    except HTTPException:
        give_back(mounts, container_id)
        raise


def _let_in(m: dict, ip: str, current: dict) -> str | None:
    """The rule made for it; None when the user has made one."""
    level = "ro" if m["read_only"] else "rw"
    path = f"/shares/{m['share_id']}/access"
    for r in call("file-store", "GET", path, caller=current)["items"]:
        if r["to"] == f"{ip}/32":
            if r["level"] not in (level, "rw"):
                raise HTTPException(409, f"the share lets {ip} only read")
            return None
    return call("file-store", "POST", path, caller=current, json={"to": ip, "level": level})["id"]


def give_back(mounts: list[dict] | None, container_id: str) -> bool:
    """Whether everything is free again; a second time does no harm. Its node must have let go of the volumes."""
    done = True
    for m in mounts or []:
        try:
            if m.get("taken"):
                call("volume", "POST", f"/internal/volumes/{m['volume_id']}/detach-container", json={"container_id": container_id})
            elif m.get("rule_id"):
                call("file-store", "DELETE", f"/shares/{m['share_id']}/access/{m['rule_id']}")
        except HTTPException as exc:
            if exc.status_code != 404:
                log.warning("container %s still has %s: %s", container_id, m.get("volume_id") or m["share_id"], exc.detail)
                done = False
    return done


def held(mounts: list[dict] | None, container_id: str) -> list[str]:
    """The volumes that the container still has."""
    out = []
    for m in mounts or []:
        if m.get("taken"):
            try:
                call("volume", "GET", f"/internal/volumes/{m['volume_id']}/for-container/{container_id}")
                out.append(m["volume_id"])
            except HTTPException as exc:
                if exc.status_code not in (404, 409):
                    raise
    return out


def shown(mounts: list[dict] | None) -> list[dict]:
    return [{k: m[k] for k in ("volume_id", "share_id", "path", "read_only") if k in m} for m in mounts or []]


def for_node(mounts: list[dict] | None) -> list[dict]:
    return [{k: m[k] for k in ("volume_id", "share_id", "source", "path", "read_only") if k in m} for m in mounts or []]
