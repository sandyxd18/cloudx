"""Volumes in containers. The kernel of a node reads the filesystem of such a volume, and a user who has a server can write whatever
they like to a volume. So a volume is for servers or for containers, whoever had it first, unless the operator trusts all users."""
import os

from fastapi import HTTPException

from .models import Volume

MOUNTABLE = ("lvm", "ceph")


def _trusted() -> bool:
    return os.getenv("CONTAINER_MOUNT_SERVER_VOLUMES", "").strip().lower() in ("1", "true", "yes", "on")


def refuse_for_server(volume: Volume) -> None:
    if volume.attached_to_container_id:
        raise HTTPException(409, "volume is already attached to a container")
    if volume.used_by == "container" and not _trusted():
        raise HTTPException(409, "volume belongs to containers: a server cannot have it")


def refuse_for_container(volume: Volume) -> None:
    if (volume.backend or "lvm") not in MOUNTABLE:
        raise HTTPException(409, f"a container cannot mount a volume of the backend {volume.backend}; use one of {', '.join(MOUNTABLE)}")
    if volume.multiattach:
        raise HTTPException(409, "a container cannot mount a multiattach volume")
    if volume.bootable:
        raise HTTPException(409, "a container cannot mount a bootable volume")
    if volume.used_by == "server" and not _trusted():
        raise HTTPException(409, "volume was used by a server, or made from an image or from such a volume: a container cannot mount it")
