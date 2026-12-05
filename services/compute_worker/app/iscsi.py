"""
iSCSI initiator side of cross-node LVM volumes (open-iscsi; the target side is block_store_worker/drivers/iscsi.py).

A volume whose LV lives on another storage node is logged in here, and the resulting block device is handed to libvirt
exactly like a local LV. Requires ``open-iscsi`` on the compute node (``apt install open-iscsi``).
"""
import re
from pathlib import Path

from shared.proc import run

from shared.iscsi_initiator import (  # noqa: F401  (the initiator side, shared with block-store-worker)
    DEVICE_WAIT_SECONDS, INITIATOR_FILE, ISCSIADM_TIMEOUT, device_path, initiator_iqn, login, logout,
)


def lv_name(volume_id: str) -> str:
    """LV (and target) name of a volume; must stay identical to block_store_worker's _lv_name."""
    return f"vol-{volume_id.replace('-', '')[:24]}"


def session_of(path: str | Path) -> tuple[str, str] | None:
    """(portal, target iqn) named by a by-path device (see device_path), else None. Tells apart two sessions whose targets
    have the same name: two storage nodes export a volume under one IQN while it moves between them."""
    match = re.fullmatch(r"ip-(.+?)-iscsi-(.+)-lun-\d+", Path(path).name)
    return (match.group(1), match.group(2)) if match else None


def find_session(volume_id: str) -> tuple[str, str] | None:
    """(portal, target iqn) of the active session of a volume, if any."""
    name = lv_name(volume_id)
    listing = run(["iscsiadm", "-m", "session"], check=False, timeout=ISCSIADM_TIMEOUT).stdout or ""
    for line in listing.splitlines():
        # tcp: [3] 192.168.10.12:3260,1 iqn.2026-10.io.cloudx:vol-abc (non-flash)
        match = re.search(r"\s(\S+?:\d+),\d+\s+(\S+:" + re.escape(name) + r")\b", line)
        if match:
            return match.group(1), match.group(2)
    return None
