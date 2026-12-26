"""Volumes and shares of containers on this node.

A volume (LVM here or on another node, Ceph) is mounted under STATE/<container>/vol-<id> and the container gets the directory `data` in it.
A share is mounted under STATE/<container>/fs-<id>, in the network of the container: the node itself need not reach the network of a
tenant. That network has to be there before the container starts, so a small container of its own holds it.
Everything is named after the volume or share, so that a new worker, or one after a reboot, finds what there is."""
import json
import logging
import os
import tempfile
import time
from pathlib import Path

import requests
from shared import catalog, iscsi_initiator, key_client
from shared.internal import internal_headers
from shared.proc import run

HOLDER = "cloudx/netns-holder:1"
BUSYBOX = "/usr/bin/busybox"   # of the package busybox-static
SHARE_WAIT = 45   # seconds until the share lets a new address in
CGROUPS = Path("/sys/fs/cgroup")
log = logging.getLogger("container-worker")


class NotYet(RuntimeError):
    """Something that may work later: the storage or the share does not answer."""


def _run(*cmd: str, timeout: int = 60, data: str | None = None) -> str:
    p = run(list(cmd), check=False, timeout=timeout, input=data)   # a passphrase goes only through the pipe
    if p.returncode:
        raise NotYet(f"{Path(cmd[0]).name}: {(p.stderr or p.stdout or f'exit {p.returncode}').strip()[:250]}")
    return p.stdout


def _api(method: str, volume_id: str, what: str, body: dict | None = None) -> dict:
    try:
        r = requests.request(method, f"{catalog.url('volume').rstrip('/')}/internal/volumes/{volume_id}/{what}", json=body, headers=internal_headers(), timeout=70)
        if r.status_code >= 400:
            raise NotYet(f"volume {volume_id}: {r.text[:200]}")
        return r.json()
    except (requests.RequestException, catalog.CatalogError, ValueError) as exc:
        raise NotYet(f"block-store: {exc}"[:250]) from None


def shares(c: dict) -> list[dict]:
    return [m for m in c.get("mounts") or [] if "share_id" in m]


def holder(cid: str) -> str:
    return f"ctnet-{cid}"


def point(state: Path, cid: str, m: dict) -> Path:
    return state / cid / (f"vol-{m['volume_id']}" if "volume_id" in m else f"fs-{m['share_id']}")


def mounted(path: Path) -> bool:
    return any(line.split()[1] == str(path) for line in Path("/proc/mounts").read_text().splitlines())


def docker_args(state: Path, c: dict) -> list[str]:
    out: list[str] = []
    for m in c.get("mounts") or []:
        where = point(state, c["id"], m)
        out += ["--mount", f"type=bind,source={where / 'data' if 'volume_id' in m else where},target={m['path']}" + (",readonly" if m["read_only"] else "")]
    return out


# --- volumes ---

def _rbd(*args: str) -> str:
    return _run("rbd", "--conf", os.getenv("CEPH_CONF", "/etc/ceph/ceph.conf"), "--id", os.getenv("CEPH_USER") or "cloudx", *args)


def _mapped(volume_id: str) -> str | None:
    """The device of a Ceph volume that is mapped here."""
    p = run(["rbd", "showmapped", "--format", "json"], check=False)
    maps = json.loads(p.stdout or "[]") if p.returncode == 0 else []
    for x in maps.values() if isinstance(maps, dict) else maps:
        if x["name"] == iscsi_initiator.lv_name(volume_id):
            return x["device"]
    return None


def _connect(v: dict, cid: str, node: str) -> str:
    if v["backend"] == "ceph":
        return _mapped(v["id"]) or _rbd("map", v["path"].removeprefix("rbd:")).strip()
    if v["host"] and v["host"] != node:
        x = _api("POST", v["id"], "export-container", {"container_id": cid, "initiator_iqn": iscsi_initiator.initiator_iqn()})
        return str(iscsi_initiator.login(x["portal"], x["target_iqn"], x.get("lun", 0)))
    return v["path"]


def _unlock(v: dict, dev: str) -> str:
    name = f"ct-{v['id']}"
    if not Path(f"/dev/mapper/{name}").exists():
        _run("cryptsetup", "open", "--type", "luks", "--key-file", "-", dev, name, data=key_client.fetch_passphrase(v["encryption_key_id"]))
    return f"/dev/mapper/{name}"


def _readable(dev: str) -> None:
    try:
        with open(dev, "rb") as f:
            f.read(2 ** 20)
    except OSError as exc:
        raise NotYet(f"{dev} cannot be read: {exc}") from None


def _filesystem(v: dict, cid: str, dev: str) -> None:
    """There is ext4 on it, made now when it has never held anything."""
    _readable(dev)   # blkid says "nothing found" for this as well
    p = run(["blkid", "-p", "-o", "value", "-s", "TYPE", "-s", "PTTYPE", dev], check=False)
    kind = (p.stdout or "").strip()
    if kind == "ext4":
        if not v["filesystem"]:   # or the node could not say so last time
            _api("POST", v["id"], "formatted", {"container_id": cid})
        return
    if kind or p.returncode != 2:
        raise RuntimeError(f"volume {v['id']} holds {kind or 'something that blkid does not understand'}, not ext4")
    if v["filesystem"] or v["used_by"] == "server":   # making a new one could destroy data
        raise RuntimeError(f"volume {v['id']} should hold data, but no filesystem was found on it")
    _run("mkfs.ext4", "-q", dev, timeout=600)
    _api("POST", v["id"], "formatted", {"container_id": cid})


def _volume(state: Path, c: dict, m: dict, node: str) -> tuple[str, dict]:
    where, v = point(state, c["id"], m), _api("GET", m["volume_id"], f"for-container/{c['id']}")
    if mounted(where):
        dev = next(line.split()[0] for line in Path("/proc/mounts").read_text().splitlines() if line.split()[1] == str(where))
        return dev, v
    where.mkdir(parents=True, exist_ok=True)   # first: it says that there is something to let go of
    dev = _connect(v, c["id"], node)
    if v["encryption_key_id"]:
        dev = _unlock(v, dev)
    _filesystem(v, c["id"], dev)
    _run("mount", "-t", "ext4", "-o", "nosuid,nodev,errors=remount-ro,_netdev", dev, str(where))
    if p := run(["resize2fs", dev], check=False, timeout=600).returncode:   # the volume may have grown
        log.warning("volume %s: resize2fs ended with %s", v["id"], p)
    data = where / "data"
    if not data.exists():
        data.mkdir()
        data.chmod(0o777)   # like the root of a share: the image may run as any user
    return dev, v


# --- shares ---

def hold_network(state: Path, c: dict) -> None:
    """Have the holder running. In a new network the shares are mounted again."""
    name = holder(c["id"])
    running = run(["docker", "inspect", "-f", "{{.State.Running}}", name], check=False).stdout
    if (running or "").strip() == "true":
        return
    for m in shares(c):
        _unmount(point(state, c["id"], m))
    if (running or "").strip() == "false":
        _run("docker", "start", name)
        return
    if run(["docker", "image", "inspect", HOLDER], check=False).returncode:
        with tempfile.TemporaryDirectory() as d:
            _run("tar", "cf", f"{d}/holder.tar", "-C", str(Path(BUSYBOX).parent), Path(BUSYBOX).name)
            _run("docker", "import", "-c", 'ENTRYPOINT ["/busybox","tail","-f","/dev/null"]', f"{d}/holder.tar", HOLDER)
    _run("docker", "run", "-d", "--name", name, "--network", "none", "--pull", "never", "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
         "--memory", "16m", "--pids-limit", "8", "--log-driver", "none", HOLDER)


def _share(state: Path, c: dict, m: dict) -> None:
    where = point(state, c["id"], m)
    if mounted(where):
        return
    where.mkdir(parents=True, exist_ok=True)
    pid = _run("docker", "inspect", "-f", "{{.State.Pid}}", holder(c["id"])).strip()
    options = "vers=4.1,hard,nosuid,nodev,_netdev" + (",ro" if m["read_only"] else "")
    until = time.monotonic() + SHARE_WAIT
    while True:   # with the host name of the holder too: a server tells its NFS clients apart by it
        try:
            _run("nsenter", "-t", pid, "-n", "-u", "mount", "-t", "nfs4", "-o", options, m["source"], str(where), timeout=30)
            return
        except NotYet as exc:
            if time.monotonic() > until:
                raise NotYet(f"share {m['share_id']}: {exc}") from None
            time.sleep(3)


# --- all of them ---

def ensure(state: Path, c: dict, node: str) -> list[tuple[str, dict]]:
    """Mount what is not mounted yet. Gives the devices of the volumes back, with what is known about each."""
    held = []
    for m in c.get("mounts") or []:
        if "volume_id" in m:
            held.append(_volume(state, c, m, node))
        else:
            _share(state, c, m)
    return held


def limit(pid: str, volumes: list[tuple[str, dict]]) -> None:
    """Hold the container to the limits of the volume types, for reading and for writing each."""
    for dev, v in volumes:
        iops, mbps = v.get("max_iops"), v.get("max_throughput")
        if not (iops or mbps):
            continue
        try:
            group = Path(f"/proc/{pid}/cgroup").read_text().split("::", 1)[1].strip()
            number = os.stat(dev).st_rdev
            words = [f"{k}iops={iops}" for k in "rw" if iops] + [f"{k}bps={mbps * 2 ** 20}" for k in "rw" if mbps]
            (CGROUPS / group.lstrip("/") / "io.max").write_text(f"{os.major(number)}:{os.minor(number)} {' '.join(words)}")
        except (OSError, IndexError) as exc:
            log.warning("volume %s has no limits in its container: %s", v["id"], exc)


def _unmount(path: Path) -> None:
    for _ in range(6):
        if not mounted(path):
            return
        if run(["umount", str(path)], check=False, timeout=20).returncode and mounted(path):
            if path.name.startswith("fs-"):   # its server may be gone
                run(["umount", "-f", "-l", str(path)], check=False, timeout=20)
            else:
                time.sleep(1)
    if mounted(path):
        raise NotYet(f"{path.name} is still in use")


def left(state: Path) -> set[str]:
    """The containers that have mounts here, or had them before the node went down."""
    return {p.parent.name for kind in ("vol-*", "fs-*") for p in state.glob(f"*/{kind}")}


def release(state: Path, cid: str) -> None:
    """Let go of everything the container has here. An error when something stays: the volume must not go to somebody else then."""
    for path in sorted((state / cid).glob("fs-*")):
        _unmount(path)
        path.rmdir()   # what a container writes is in the mount, so this is empty
    run(["docker", "rm", "-f", "-v", holder(cid)], check=False)
    for path in sorted((state / cid).glob("vol-*")):
        _unmount(path)
        _disconnect(path.name.removeprefix("vol-"), cid)
        path.rmdir()   # last: it says that there was something to let go of


def _disconnect(vid: str, cid: str) -> None:
    if Path(f"/dev/mapper/ct-{vid}").exists():
        _run("cryptsetup", "close", f"ct-{vid}")
    if dev := _mapped(vid):
        _rbd("unmap", dev)
    if session := iscsi_initiator.find_session(vid):
        iscsi_initiator.logout(*session)
        try:
            _api("POST", vid, "unexport-container", {"container_id": cid, "initiator_iqn": iscsi_initiator.initiator_iqn()})
        except NotYet as exc:   # this node has logged out, so nothing here writes to it
            log.warning("volume %s: %s", vid, exc)
