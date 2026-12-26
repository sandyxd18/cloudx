"""The images of this node: which ones containers may use without asking their registry, with which login one is pulled, and
which ones go again.

An image that was pulled with a login stays on the node. Another project that knows its name must not get it from there, so it
is pulled for every new container, with the login of that container or without one: then the registry decides. The same goes for
an image that this worker did not pull (the operator's own). What is on the node already is not loaded again.
"""
from __future__ import annotations

import base64
import json
import os
import socket
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from shared import key_client, outbound
from shared.ct_validate import HUB, registry_of

_lock = threading.Lock()


def _file(state: Path) -> Path:
    return state / "images.json"


def _read(state: Path) -> dict[str, dict]:
    try:
        return json.loads(_file(state).read_text())
    except (FileNotFoundError, ValueError):   # nothing is known: every image is pulled once more, and none is removed
        return {}


def _write(state: Path, known: dict[str, dict]) -> None:
    new = _file(state).with_suffix(".new")
    new.write_text(json.dumps(known))
    new.replace(_file(state))


def open_to_all(state: Path, image: str) -> bool:
    """It was pulled here without a login."""
    return not _read(state).get(image, {"private": True})["private"]


def note(state: Path, image: str, private: bool, there: bool) -> None:
    """`there`: it was on the node before; one that we did not bring is never removed."""
    with _lock:
        known = _read(state)
        known[image] = {"ours": known.get(image, {}).get("ours", not there), "private": private, "used": time.time()}
        _write(state, known)


def unused(state: Path, wanted: set[str], hours: float) -> list[str]:
    """Those that we brought and that no container has used for so long. Says that the wanted ones are used now."""
    now = time.time()
    with _lock:
        known = _read(state)
        for image in wanted & set(known):
            known[image]["used"] = now
        _write(state, known)
    return [i for i, k in known.items() if hours and k["ours"] and i not in wanted and now - k["used"] > hours * 3600]


def forget(state: Path, image: str) -> None:
    with _lock:
        known = _read(state)
        known.pop(image, None)
        _write(state, known)


def check_address(image: str) -> None:
    """A registry that a user names must not lead the node to addresses that are not public, unless the operator allows them."""
    host, _, port = registry_of(image).partition(":")
    if host == HUB:
        return
    try:
        found = {a[4][0] for a in socket.getaddrinfo(host, int(port or 443), type=socket.SOCK_STREAM)}
    except OSError:
        return   # Docker says it better, and it may use a proxy
    if not all(outbound.allowed(a) for a in found):
        raise RuntimeError(f"registry {host} has an address that is not public; an operator can allow its network with outbound_allowed_networks on this node")


@contextmanager
def login(registry: dict | None) -> Iterator[dict | None]:
    """The environment for `docker pull`, with the login in a directory of its own that goes afterwards."""
    if not registry:
        yield None
        return
    if "secret_id" not in registry:
        raise RuntimeError("the registry login of this container does not exist any more")
    word = base64.b64encode(f"{registry['username']}:{key_client.fetch_passphrase(registry['secret_id'])}".encode()).decode()
    where = "https://index.docker.io/v1/" if registry["domain"] == HUB else registry["domain"]
    with tempfile.TemporaryDirectory(prefix=".docker-", dir="/dev/shm" if os.access("/dev/shm", os.W_OK) else None) as d:   # mode 0700
        (Path(d) / "config.json").write_text(json.dumps({"auths": {where: {"auth": word}}}))
        yield {**os.environ, "DOCKER_CONFIG": d}
