"""
iSCSI initiator side of cross-node LVM volumes (open-iscsi; the target side is block_store_worker/drivers/iscsi.py).

A volume whose LV lives on another storage node is logged in here, and the resulting block device is handed to libvirt
exactly like a local LV. Requires ``open-iscsi`` on the compute node (``apt install open-iscsi``).
"""
import re
from pathlib import Path

from shared.iscsi_initiator import (  # noqa: F401  (the initiator side, shared with block-store-worker)
    DEVICE_WAIT_SECONDS, INITIATOR_FILE, ISCSIADM_TIMEOUT, device_path, find_session, initiator_iqn, login, logout, lv_name,
)


def session_of(path: str | Path) -> tuple[str, str] | None:
    """(portal, target iqn) named by a by-path device (see device_path), else None. Tells apart two sessions whose targets
    have the same name: two storage nodes export a volume under one IQN while it moves between them."""
    match = re.fullmatch(r"ip-(.+?)-iscsi-(.+)-lun-\d+", Path(path).name)
    return (match.group(1), match.group(2)) if match else None
