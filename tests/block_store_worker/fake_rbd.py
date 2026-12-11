"""An in-memory Ceph pool for the RBD driver: the rbd and qemu-img commands the driver runs change `images` the way
Ceph would, and refuse what Ceph refuses (with its messages). Use `install(monkeypatch)`; `sources` maps a local file
to the bytes its image needs."""
import json
from dataclasses import dataclass, field

from services.block_store_worker.app.drivers import ceph
from shared.proc import CommandError

GB = 1024 ** 3


@dataclass
class Image:
    size: int
    meta: dict = field(default_factory=dict)
    snaps: dict = field(default_factory=dict)   # name -> protected
    parent: tuple | None = None                 # (image, snap)


class FakeRbd:
    def __init__(self, pool="volumes"):
        self.pool, self.images, self.sources, self.log = pool, {}, {}, []
        self.before_rename = None   # a hook: another worker wins the race

    # helpers
    def _fail(self, cmd, code, message):
        raise CommandError(cmd, code, "", message)

    def _name(self, spec):
        image = spec.split("/", 1)[1]
        return image.split("@", 1) if "@" in image else (image, None)

    def _get(self, cmd, spec):
        name, _ = self._name(spec)
        if name not in self.images:
            self._fail(cmd, 2, f"rbd: error opening image {name}: (2) No such file or directory")
        return name, self.images[name]

    def children(self, name, snap):
        return [n for n, i in self.images.items() if i.parent == (name, snap)]

    # commands
    def rbd(self, cmd):
        args = [a for a in cmd[3:] if a not in ("--format", "json")]
        self.log.append(args)
        op = args[0]
        if op == "create":
            name = self._name(args[1])[0]
            if name in self.images:
                self._fail(cmd, 17, "rbd: create error: (17) File exists")
            self.images[name] = Image(size=int(args[args.index("--size") + 1].rstrip("M")) * 1024 ** 2)
            return ""
        if op == "info":
            name, img = self._get(cmd, args[1])
            out = {"name": name, "size": img.size}
            if img.parent:
                out["parent"] = {"pool": self.pool, "image": img.parent[0], "snapshot": img.parent[1]}
            snap = self._name(args[1])[1]
            if snap:
                if snap not in img.snaps:
                    self._fail(cmd, 2, "rbd: error setting snapshot context: (2) No such file or directory")
                out["protected"] = "true" if img.snaps[snap] else "false"
            return json.dumps(out)
        if op == "image-meta":
            name, img = self._get(cmd, args[2])
            if args[1] == "set":
                img.meta[args[3]] = args[4]
                return ""
            if args[3] not in img.meta:
                self._fail(cmd, 2, f"failed to get metadata {args[3]} of image : (2) No such file or directory")
            return img.meta[args[3]]
        if op == "snap":
            name, img = self._get(cmd, args[2])
            snap = self._name(args[2])[1]
            if args[1] == "create":
                img.snaps[snap] = False
            elif args[1] == "protect":
                if img.snaps[snap]:
                    self._fail(cmd, 16, "rbd: protecting snap failed: (16) Device or resource busy: already protected")
                img.snaps[snap] = True
            elif args[1] == "unprotect":
                if self.children(name, snap):
                    self._fail(cmd, 16, "rbd: unprotecting snap failed: (16) Device or resource busy")
                img.snaps[snap] = False
            elif args[1] == "rm":
                if img.snaps[snap]:
                    self._fail(cmd, 16, "rbd: snapshot is protected")
                del img.snaps[snap]
            elif args[1] == "ls":
                return json.dumps([{"name": s} for s in img.snaps])
            return ""
        if op == "children":
            name, snap = self._name(args[1])
            return json.dumps([{"pool": self.pool, "image": c} for c in self.children(name, snap)])
        if op == "clone":
            name, img = self._get(cmd, args[1])
            snap = self._name(args[1])[1]
            if not img.snaps.get(snap):
                self._fail(cmd, 22, "rbd: clone error: (22) Invalid argument: parent snapshot must be protected")
            dest = self._name(args[2])[0]
            self.images[dest] = Image(size=img.size, parent=(name, snap))
            return ""
        if op == "resize":
            name, img = self._get(cmd, args[1])
            new = int(args[args.index("--size") + 1].rstrip("M")) * 1024 ** 2
            if new < img.size and "--allow-shrink" not in args:
                self._fail(cmd, 22, "rbd: shrinking an image is only allowed with the --allow-shrink flag")
            if new == img.size:
                self._fail(cmd, 22, "rbd: new size is equal to original size")
            img.size = new
            return ""
        if op == "rename":
            if self.before_rename:
                self.before_rename()
            src, dest = self._name(args[1])[0], self._name(args[2])[0]
            if dest in self.images:
                self._fail(cmd, 17, "rbd: rename error: (17) File exists")
            self.images[dest] = self.images.pop(src)
            return ""
        if op == "rm":
            name, img = self._get(cmd, args[1])
            if img.snaps:
                self._fail(cmd, 39, "rbd: image has snapshots - these must be deleted with 'rbd snap purge'")
            del self.images[name]
            return ""
        if op == "ls":
            return json.dumps(sorted(self.images))
        raise AssertionError(f"unexpected rbd command {args}")

    def qemu_img(self, cmd):
        self.log.append(cmd)
        assert cmd[:2] == ["qemu-img", "convert"], cmd
        source, target = cmd[-2], cmd[-1]
        if source not in self.sources:
            raise CommandError(cmd, 1, "", f"qemu-img: Could not open '{source}'")
        name = target.split(":", 2)[1].split("/", 1)[1]
        self.images[name] = Image(size=self.sources[source])


def install(monkeypatch, pool="volumes") -> FakeRbd:
    fake = FakeRbd(pool)
    monkeypatch.setattr(ceph, "CEPH_POOL", pool)
    monkeypatch.setattr(ceph, "CEPH_CONF", "/etc/ceph/ceph.conf")
    monkeypatch.setattr(ceph, "CEPH_KEYRING", "")
    monkeypatch.setattr(ceph, "CEPH_USER", "")
    monkeypatch.setattr(ceph, "output", lambda cmd, **kw: fake.rbd(list(cmd)))
    monkeypatch.setattr(ceph, "run", lambda cmd, **kw: fake.qemu_img(list(cmd)))
    return fake
