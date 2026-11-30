"""A volume type's limits follow a change to the volumes of that type that are attached now.

LVM and NFS disks are throttled by libvirt on the compute node, so the compute worker of the server's host is told; a Ceph volume's limit lives on the RBD
image, so the block-store worker is told. Both are casts: when the broker is down or a volume cannot be reached, the type
still holds the new limits and the volume takes them at its next attach, which is how it worked before.
"""
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from . import clients
from .config import log
from .models import Volume, VolumeType

LIMITS = ("max_iops", "max_throughput")


def propagate(db: Session, vtype: VolumeType) -> int:
    """Send the type's current limits for every attached volume of the type; the number of volumes a message was sent for."""
    sent = 0
    volumes = db.scalars(select(Volume).where(Volume.volume_type == vtype.name, Volume.status == "in-use",
                                              Volume.attached_to_server_id.is_not(None))).all()
    for volume in volumes:
        try:
            sent += _send(db, vtype, volume)
        except Exception as exc:  # best-effort: the volume takes the type's limits at its next attach
            log.warning("limits of %s not sent for volume %s: %s", vtype.name, volume.id, exc)
    return sent


def _send(db: Session, vtype: VolumeType, volume: Volume) -> int:
    if volume.backend == "ceph":
        clients.cast_to_worker("set_volume_qos", {"volume_id": volume.id, "host": volume.host,
                                                  "max_iops": vtype.max_iops, "max_throughput": vtype.max_throughput})
        return 1
    server = db.execute(text("SELECT host, libvirt_domain_name, root_volume_id FROM compute_servers WHERE id = :id"),
                        {"id": volume.attached_to_server_id}).mappings().first()
    if not server or not server["host"] or not server["libvirt_domain_name"]:
        return 0
    clients.cast_to_compute(server["host"], "set_disk_qos", {
        "id": volume.attached_to_server_id, "libvirt_domain_name": server["libvirt_domain_name"], "volume_id": volume.id,
        "target_dev": "sda" if server["root_volume_id"] == volume.id else volume.target_device,
        "max_iops": vtype.max_iops, "max_throughput": vtype.max_throughput})
    return 1
