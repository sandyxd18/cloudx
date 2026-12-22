"""Whether an image file from a user is one whole file.

Some formats can take their data from another file: a qcow2 with a backing file or an external data file, a VMDK that names its
extents. qemu-img, run by a service, would open whatever the image names on that node (a config file with passwords, say) and copy
it into the user's disk. Call `check` on the file itself, on the node that uses it, before any other qemu-img command."""
from __future__ import annotations

import json
from pathlib import Path

from shared.proc import output

FORMATS = frozenset({"raw", "qcow2", "qcow", "vmdk", "vdi", "vpc", "vhdx", "parallels", "luks"})   # as qemu-img names them
WHOLE_VMDK = frozenset({"monolithicSparse", "streamOptimized"})
MESSAGE = "the image takes its data from another file; upload it as one file"


class Refused(RuntimeError):
    pass


def check_header(path: str | Path) -> None:
    """Refuse by the first bytes of the file: qemu-img opens the other files even for `info`."""
    with open(path, "rb") as fh:
        head = fh.read(4096)
    if head[:4] == b"QFI\xfb":
        version, backing = int.from_bytes(head[4:8], "big"), int.from_bytes(head[8:16], "big")
        external_data = version >= 3 and int.from_bytes(head[72:80], "big") & 4
        if backing or external_data:
            raise Refused(MESSAGE)
    elif head[:4] == b"KDMV":
        if not int.from_bytes(head[12:20], "little"):   # no capacity: the extents are those of the descriptor in the file
            raise Refused(MESSAGE)
    else:   # a VMDK descriptor, as QEMU finds it: comments and empty lines, then the version
        for line in head.splitlines():
            line = line.strip()
            if line and not line.startswith(b"#"):
                if line.lower().replace(b" ", b"").startswith(b"version="):
                    raise Refused(MESSAGE)
                break


def check_info(info: dict) -> None:
    """Refuse by what `qemu-img info --output=json` says about the file."""
    if info.get("format") not in FORMATS:
        raise Refused(f"images of the format '{info.get('format')}' are not supported")
    data = (info.get("format-specific") or {}).get("data") or {}
    if (info.get("backing-filename") or info.get("full-backing-filename") or data.get("data-file")
            or (info["format"] == "vmdk" and data.get("create-type") not in WHOLE_VMDK)
            or any(child.get("name") != "file" for child in info.get("children") or [])):
        raise Refused(MESSAGE)


def check(path: str | Path, timeout: float = 120) -> dict:
    """The `qemu-img info` of the file. Refused when it takes data from another one; CommandError when it is no image."""
    check_header(path)
    info = json.loads(output(["qemu-img", "info", "--output=json", str(path)], timeout=timeout))
    check_info(info)
    return info
