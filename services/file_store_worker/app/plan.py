"""What a share needs: what the API wants against the disk this node has (pure). It goes by the disk and not by the status, so what
an earlier round left half done is finished, and what was done already is not done again."""
import re

GB = 1024   # disks are measured in MB


def plan(s: dict, disk: dict | None) -> str | None:
    """delete, create, gone, reopen, revert, shrink, extend, open, or None. `disk`: {"mb", "pool", "tags"}, None without one; one in
    Ceph also has a "state"."""
    if s["status"] == "deleting":
        return "delete"
    fresh = not s["ready"] and s["status"] in ("creating", "error")   # nobody has had it yet: an empty disk in its place loses nothing
    if disk is None:
        return "create" if fresh else "gone"
    if fresh and s["status"] == "error" and not disk["pool"]:
        return "create"   # by a worker of 1.0, which named the disk before it had a file system
    if disk.get("state") == "broken":
        return "reopen"
    if s["task"] and tag(s["task"]) not in disk["tags"]:
        return "revert"
    if disk["mb"] > s["size_gb"] * GB:
        return "shrink"
    if disk["mb"] < s["size_gb"] * GB or s["status"] in ("extending", "error"):   # also a disk that grew without its file system
        return "extend"
    return "open" if disk.get("state") == "closed" else None


def tag(task: str) -> str:
    """The mark on a disk that came from this revert."""
    return f"cx_{task}"


def pool_mb(size_gb: int, snapshots: list[dict]) -> int:
    """Room for the share and for every snapshot at its full size: then nothing that is written fails for want of room."""
    return (size_gb + sum(x["size_gb"] for x in snapshots if x["status"] != "deleting")) * GB


def meta_mb(mb: int) -> int:
    """Metadata of a thin pool: 64 bytes for each chunk of 256 KB, twice."""
    return 8 + mb // 2048


def no_room(exc: Exception) -> bool:
    return bool(re.search(r"insufficient (free space|suitable)|not enough (free )?space", str(exc), re.I))


def why(exc: Exception) -> str:
    """For the owner of a share, who may not see how the node is made; the log has the rest."""
    text = str(exc)
    if no_room(exc):
        return "the storage node has no room for it"
    return f"the storage node could not do it ({text.split()[0] if text else type(exc).__name__}); its log says why, and it is tried again"
