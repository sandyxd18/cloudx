"""Runs as root on every node of a CloudX Kubernetes cluster: the CSI driver, which makes a claim (PVC) a volume of CloudX.

kubelet asks it to mount the disks of its node, and needs no credentials for that: a disk has the id of its volume as serial number. On a
master it also answers the helpers of Kubernetes (provisioner, attacher, resizer), with the token of the agent. It has python3-grpcio
beside the standard library; the messages are few and small, so they are read and written here."""
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

NAME = "csi.cloudx.io"
CONF = "/etc/cloudx-k8s-agent.json"   # on masters
KUBELET = "/var/lib/kubelet"
SOCKET = f"{KUBELET}/plugins/{NAME}/csi.sock"
REGISTER = f"{KUBELET}/plugins_registry/{NAME}-reg.sock"
SYS = "/sys/block"
SHARE = "/usr/local/share/cloudx"   # of the image of the node: csi.yaml with the objects for Kubernetes, and the helpers that it names, *.tar
MANIFEST = "/var/lib/rancher/k3s/server/manifests/cloudx-csi.yaml"   # K3s applies what is there
GIB = 1024 ** 3
WAIT = 50          # seconds; the helpers and kubelet ask again after a minute or two
MOST = 20          # volumes on a node: a server has 25 names for disks, and some can be of the user
FILESYSTEMS = ("ext4", "xfs")
ONE_NODE = (1, 2, 6, 7)   # access modes: SINGLE_NODE_*


# --- protobuf ---

def varint(n):
    out, n = bytearray(), n & (1 << 64) - 1
    while n > 127:
        out.append(n & 127 | 128)
        n >>= 7
    return bytes([*out, n])


def pack(*fields):
    """A message of (number, value): int and bool, str, bytes (also a message), dict of str. What is empty is left out, except a message."""
    out = b""
    for number, value in fields:
        if isinstance(value, dict):
            out += b"".join(pack((number, pack((1, k), (2, v)))) for k, v in value.items())
        elif isinstance(value, int):
            out += varint(number << 3) + varint(value) if value else b""
        elif isinstance(value, bytes) or value:
            value = value.encode() if isinstance(value, str) else value
            out += varint(number << 3 | 2) + varint(len(value)) + value
    return out


class Message:
    def __init__(self, data=b""):
        self.fields, i = {}, 0

        def number():
            nonlocal i
            n = shift = 0
            while True:
                byte = data[i]
                i, n, shift = i + 1, n | (byte & 127) << shift, shift + 7
                if byte < 128:
                    return n
        while i < len(data):
            tag = number()
            kind = tag & 7
            if kind == 0:
                value = number()
            else:
                size = {1: 8, 5: 4}.get(kind) or number()
                value, i = data[i:i + size], i + size
                if kind not in (1, 2, 5) or len(value) != size:
                    raise ValueError("not a message")
            self.fields.setdefault(tag >> 3, []).append(value)

    def has(self, n): return n in self.fields
    def num(self, n): return self.fields.get(n, [0])[-1]
    def text(self, n): return self.fields.get(n, [b""])[-1].decode()
    def texts(self, n): return [v.decode() for v in self.fields.get(n, [])]
    def sub(self, n): return Message(self.fields.get(n, [b""])[-1])
    def subs(self, n): return [Message(v) for v in self.fields.get(n, [])]
    def map(self, n): return {m.text(1): m.text(2) for m in self.subs(n)}


class Failed(Exception):
    """`code` is the name of a gRPC status."""
    def __init__(self, code, why):
        super().__init__(why)
        self.code = code


# --- the volumes in CloudX, on a master ---

CODES = {400: "INVALID_ARGUMENT", 404: "NOT_FOUND", 409: "FAILED_PRECONDITION", 413: "RESOURCE_EXHAUSTED", 422: "INVALID_ARGUMENT"}


class Cloud:
    def __init__(self, conf):
        self.conf = conf

    def ask(self, method, path="", body=None):
        """(HTTP status, answer)"""
        if not self.conf:
            raise Failed("UNIMPLEMENTED", "this node is not a master")
        req = urllib.request.Request(f"{self.conf['url']}/volumes{path}", None if body is None else json.dumps(body).encode(), {
            "Content-Type": "application/json", "X-Cluster-Agent": self.conf["token"]}, method=method)
        try:
            with urllib.request.urlopen(req, timeout=90) as r:
                return r.status, json.loads(r.read() or b"null")
        except urllib.error.HTTPError as exc:
            try:
                why = json.loads(exc.read())["detail"]
            except (ValueError, KeyError, TypeError):
                why = exc.reason
            raise Failed(CODES.get(exc.code, "UNAVAILABLE"), f"CloudX: {why}") from None
        except OSError as exc:
            raise Failed("UNAVAILABLE", f"CloudX is not reachable: {exc}") from None


def volume_id(m, n=1):
    if not re.fullmatch(r"[A-Za-z0-9-]{1,64}", ref := m.text(n)):
        raise Failed("INVALID_ARGUMENT", "a volume id is missing")
    return ref


def size_of(wish):
    """GB for a CapacityRange, in whole numbers."""
    size, limit = max(1, -(-wish.num(1) // GIB)), wish.num(2)
    if limit and size * GIB > limit:
        raise Failed("OUT_OF_RANGE", "volumes have whole GiB, and the limit is below the next one")
    return size


def usable(capabilities):
    for c in capabilities:
        if c.sub(3).num(1) not in ONE_NODE:
            return "a volume is on one node at a time: ReadWriteOnce or ReadWriteOncePod"
        if not c.has(1) and (c.sub(2).text(1) or "ext4") not in FILESYSTEMS:
            return f"the file system is one of {', '.join(FILESYSTEMS)}"
    return None


class Controller:
    def __init__(self, cloud):
        self.cloud = cloud

    def until(self, done, step):
        """`step` again and again until `done` says so of its answer."""
        end = time.monotonic() + WAIT
        while not done(got := step()):
            if time.monotonic() > end:
                raise Failed("DEADLINE_EXCEEDED", "CloudX is not ready with it yet")
            time.sleep(1)
        return got

    def create(self, m):
        if not m.text(1):
            raise Failed("INVALID_ARGUMENT", "a name is missing")
        if why := usable(m.subs(3)):
            raise Failed("INVALID_ARGUMENT", why)
        if m.has(6):
            raise Failed("INVALID_ARGUMENT", "a volume is made empty: no snapshot or other claim as source")
        says = m.map(4)
        if unknown := [k for k in says if k != "type" and not k.startswith("csi.storage.k8s.io/")]:
            raise Failed("INVALID_ARGUMENT", f"the storage class has unknown parameters: {', '.join(sorted(unknown))}")
        claim = "/".join(says.get(f"csi.storage.k8s.io/pvc/{k}", "") for k in ("namespace", "name"))
        body = {"name": m.text(1), "size_gb": size_of(m.sub(2)), "volume_type": says.get("type") or None, "claim": claim if claim != "/" else None}
        v = self.until(lambda v: v["status"] == "available" or v["node"], lambda: self.cloud.ask("POST", "", body)[1])
        return pack((1, pack((1, v["size_gb"] * GIB), (2, v["id"]))))

    def delete(self, m):
        self.until(lambda code: code == 204, lambda ref=volume_id(m): self.cloud.ask("DELETE", f"/{ref}")[0])
        return b""

    def publish(self, m):
        ref = volume_id(m)
        if not m.has(3) or not m.text(2):
            raise Failed("INVALID_ARGUMENT", "a node or a capability is missing")
        if why := usable([m.sub(3)]):
            raise Failed("INVALID_ARGUMENT", why)
        self.cloud.ask("POST", f"/{ref}/attach", {"node": m.text(2)})
        return b""

    def unpublish(self, m):
        try:
            self.cloud.ask("POST", f"/{volume_id(m)}/detach", {"node": m.text(2)})
        except Failed as exc:
            if exc.code != "NOT_FOUND":
                raise
        return b""

    def validate(self, m):
        self.cloud.ask("GET", f"/{volume_id(m)}")
        if why := usable(m.subs(3)):
            return pack((2, why))
        return pack((1, pack(*[(2, raw) for raw in m.fields.get(3, [])])))

    def expand(self, m):
        ref, size = volume_id(m), size_of(m.sub(2))
        self.cloud.ask("POST", f"/{ref}/extend", {"size_gb": size})
        v = self.until(lambda v: v["status"] != "extending", lambda: self.cloud.ask("GET", f"/{ref}")[1])
        if v["size_gb"] < size:
            raise Failed("INTERNAL", "CloudX could not make the volume larger")
        return pack((1, v["size_gb"] * GIB), (2, not m.sub(4).has(1)))


# --- the disks of this node ---

def run(*cmd, ok=(0,)):
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=100)
    if p.returncode not in ok:
        raise Failed("INTERNAL", f"{cmd[0]}: {(p.stderr or p.stdout).strip()[-400:] or p.returncode}")
    return p


def disk_of(ref):
    """The disk with this serial number, or None."""
    for name in sorted(os.listdir(SYS)):
        try:
            with open(f"{SYS}/{name}/device/vpd_pg80", "rb") as f:
                if f.read()[4:].decode("ascii", "replace").strip("\0 ") == ref:
                    return f"/dev/{name}"
        except OSError:   # not a SCSI disk, or one that goes at this moment
            continue
    return None


def mounted(path):
    path = os.path.realpath(path)
    with open("/proc/self/mountinfo") as f:
        return any(re.sub(r"\\([0-7]{3})", lambda o: chr(int(o[1], 8)), line.split()[4]) == path for line in f)


def empty(disk):
    """Nothing is on it. When that is not sure, it fails: what comes next is a new file system."""
    p = run("blkid", "-p", "-o", "export", disk, ok=(0, 2))
    if p.returncode == 0:
        return False
    with open(disk, "rb") as f:
        start = f.read(1024 ** 2)
    if len(start) != 1024 ** 2 or any(start):
        raise Failed("INTERNAL", f"{disk} has data that is no known file system: it is left alone")
    return True


class Node:
    def __init__(self, name):
        self.name = name

    def info(self, m):
        return pack((1, self.name), (2, MOST))

    def wait_for(self, ref):
        end = time.monotonic() + WAIT
        while not (disk := disk_of(ref)):
            if time.monotonic() > end:
                raise Failed("UNAVAILABLE", f"the disk of volume {ref} is not on this server yet")
            time.sleep(.5)
        return disk

    def stage(self, m):
        ref, path, how = volume_id(m), m.text(3), m.sub(4)
        if not path or not m.has(4):
            raise Failed("INVALID_ARGUMENT", "a path or a capability is missing")
        if why := usable([how]):
            raise Failed("INVALID_ARGUMENT", why)
        disk = self.wait_for(ref)
        if how.has(1) or mounted(path):
            return b""
        kind = how.sub(2).text(1) or "ext4"
        if empty(disk):
            print("new", kind, "on", disk, "for", ref, flush=True)
            run(f"mkfs.{kind}", *(("-F", "-m0") if kind == "ext4" else ()), disk)
        elif kind == "ext4":
            run("fsck.ext4", "-p", disk, ok=(0, 1))
        os.makedirs(path, exist_ok=True)
        run("mount", "-t", kind, "-o", ",".join(["defaults", *how.sub(2).texts(2)]), disk, path)
        return b""

    def unstage(self, m):
        volume_id(m)
        if mounted(m.text(2)):
            run("umount", m.text(2))
        return b""

    def publish(self, m):
        ref, stage, path, how = volume_id(m), m.text(3), m.text(4), m.sub(5)
        if not path or not stage or not m.has(5):
            raise Failed("INVALID_ARGUMENT", "a path or a capability is missing")
        if how.has(1):
            source = self.wait_for(ref)
        elif mounted(stage):
            source = stage
        else:   # its directory would be on the disk of the node
            raise Failed("FAILED_PRECONDITION", f"volume {ref} is not mounted at {stage}")
        if mounted(path):
            return b""
        os.makedirs(os.path.dirname(path) if how.has(1) else path, exist_ok=True)
        if how.has(1):
            open(path, "a").close()
        run("mount", "--bind", source, path)
        if m.num(6):
            try:
                run("mount", "-o", "remount,bind,ro", path)
            except Failed:
                run("umount", path)   # else the next try takes it as done, and it can be written to
                raise
        return b""

    def unpublish(self, m):
        volume_id(m)
        path = m.text(2)
        if not path:
            raise Failed("INVALID_ARGUMENT", "a path is missing")
        if mounted(path):
            run("umount", path)
        if os.path.isdir(path):
            os.rmdir(path)   # not empty: that is no mount of ours, and it fails
        elif os.path.exists(path):
            os.remove(path)
        return b""

    def stats(self, m):
        volume_id(m)
        path = m.text(2)
        if not path or not mounted(path):
            raise Failed("NOT_FOUND", f"nothing is mounted at {path}")
        if not os.path.isdir(path):
            return pack((1, pack((2, int(run("blockdev", "--getsize64", path).stdout)), (4, 1))))
        s = os.statvfs(path)
        return pack((1, pack((1, s.f_bavail * s.f_frsize), (2, s.f_blocks * s.f_frsize), (3, (s.f_blocks - s.f_bfree) * s.f_frsize), (4, 1))),
                    (1, pack((1, s.f_favail), (2, s.f_files), (3, s.f_files - s.f_ffree), (4, 2))))

    def expand(self, m):
        disk, path = self.wait_for(volume_id(m)), m.text(2)
        if not m.sub(5).has(1):
            kind = run("blkid", "-p", "-s", "TYPE", "-o", "value", disk).stdout.strip()
            run("resize2fs", disk) if kind == "ext4" else run("xfs_growfs", path)
        return pack((1, int(run("blockdev", "--getsize64", disk).stdout)))


# --- gRPC ---

def kinds(*numbers):
    """A list of capabilities, each {rpc: {type: number}}."""
    return pack(*[(1, pack((1, pack((1, n))))) for n in numbers])


class Busy:
    """One thing at a time for a volume."""
    def __init__(self):
        self.now, self.lock = set(), threading.Lock()

    def __call__(self, does, field=1):
        def call(m):
            with self.lock:
                if (key := m.text(field)) in self.now:
                    raise Failed("ABORTED", f"{key}: the last request is not done yet")
                self.now.add(key)
            try:
                return does(m)
            finally:
                with self.lock:
                    self.now.discard(key)
        return call


def methods(cloud, name):
    c, n, one = Controller(cloud), Node(name), Busy()
    here = Busy()   # on a master both sides can work for the same volume
    identity = {"GetPluginInfo": lambda m: pack((1, NAME), (2, "1")), "Probe": lambda m: pack((1, pack((1, True)))),
                # it has a controller; a volume grows when no pod has it (OFFLINE)
                "GetPluginCapabilities": lambda m: pack((1, pack((1, pack((1, 1))))), (1, pack((2, pack((1, 2))))))}
    controller = {"ControllerGetCapabilities": lambda m: kinds(1, 2, 9), "CreateVolume": one(c.create), "DeleteVolume": one(c.delete),
                  "ControllerPublishVolume": one(c.publish), "ControllerUnpublishVolume": one(c.unpublish),
                  "ValidateVolumeCapabilities": c.validate, "ControllerExpandVolume": one(c.expand)}
    node = {"NodeGetInfo": n.info, "NodeGetCapabilities": lambda m: kinds(1, 2, 3), "NodeStageVolume": here(n.stage), "NodeUnstageVolume": here(n.unstage),
            "NodePublishVolume": here(n.publish), "NodeUnpublishVolume": here(n.unpublish), "NodeGetVolumeStats": n.stats, "NodeExpandVolume": here(n.expand)}
    return {f"/csi.v1.{service}/{k}": f for service, of in (("Identity", identity), ("Controller", controller), ("Node", node)) for k, f in of.items()}


def registration(failed):
    """kubelet finds the socket of the driver through this one."""
    def told(m):
        if not m.num(1):
            print("kubelet refused the driver:", m.text(2), flush=True)
            failed.set()
        return b""
    return {"/pluginregistration.Registration/GetInfo": lambda m: pack((1, "CSIPlugin"), (2, NAME), (3, SOCKET), (4, "1.0.0")),
            "/pluginregistration.Registration/NotifyRegistrationStatus": told}


def serve(path, table):
    import grpc

    def handler(does, name):
        def call(data, context):
            try:
                return does(Message(data))
            except Failed as exc:
                print(name, exc.code, exc, flush=True)
                context.abort(getattr(grpc.StatusCode, exc.code), str(exc))
            except Exception as exc:   # the next one is served all the same
                print(name, type(exc).__name__, exc, flush=True)
                context.abort(grpc.StatusCode.INTERNAL, f"{type(exc).__name__}: {exc}")
        return grpc.unary_unary_rpc_method_handler(call)
    ready = {name: handler(does, name.rsplit("/", 1)[1]) for name, does in table.items()}

    class Lookup(grpc.GenericRpcHandler):
        def service(self, details):
            return ready.get(details.method)
    os.makedirs(os.path.dirname(path), mode=0o750, exist_ok=True)
    if os.path.exists(path):   # of the last run
        os.remove(path)
    server = grpc.server(ThreadPoolExecutor(16), handlers=[Lookup()])
    if not server.add_insecure_port(f"unix:{path}"):
        sys.exit(f"cannot listen on {path}")
    server.start()
    return server


def tell_k3s():
    """The helpers first, or their pods look for them in the registry. K3s is not left to import them: it would do that on every node, before
    the node joins, and it takes a minute."""
    with open(f"{SHARE}/csi.yaml") as f:
        text = f.read()
    if os.path.exists(MANIFEST):
        with open(MANIFEST) as f:
            if f.read() == text:
                return
    for name in sorted(n for n in os.listdir(SHARE) if n.endswith(".tar")):
        while True:
            try:
                run("/usr/local/bin/k3s", "ctr", "-n", "k8s.io", "images", "import", f"{SHARE}/{name}")
                break
            except (Failed, OSError, subprocess.SubprocessError) as exc:   # K3s is still starting
                print(name, "is not imported yet:", str(exc)[-200:], flush=True)
                time.sleep(5)
    os.makedirs(os.path.dirname(MANIFEST), mode=0o700, exist_ok=True)
    new = f"{SHARE}/.csi.new"   # not beside it: K3s would apply half a file
    with open(os.open(new, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        f.write(text)
    os.replace(new, MANIFEST)


def main():
    conf = None
    if os.path.exists(CONF):
        with open(CONF) as f:
            conf = json.load(f)
        threading.Thread(target=tell_k3s, daemon=True).start()
    failed = threading.Event()
    keep = [serve(SOCKET, methods(Cloud(conf), socket.gethostname().lower())), serve(REGISTER, registration(failed))]
    print("ready,", "with" if conf else "without", "the part of a master", flush=True)
    failed.wait()
    for server in keep:
        server.stop(5)
    sys.exit(1)


if __name__ == "__main__":
    main()
