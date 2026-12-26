"""Images from private registries, and when an image may be used or removed."""
import base64
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from shared.ct_validate import check_image, check_registry, full_image, registry_of

from tests.container.test_container_api import ct  # noqa: F401
from tests.container.test_lifecycle import beat, m, mk
from tests.container.test_worker_loop import node, w  # noqa: F401

LOGIN = {"name": "work", "domain": "reg.example.com", "username": "bob", "password": "s3cret"}
PRIVATE = "reg.example.com/shop/app:1"


@pytest.fixture
def keys(monkeypatch):
    """key-manager"""
    kept = {}

    def post(url, json=None, **k):
        assert url.endswith("/internal/secrets")
        kept[f"sec{len(kept) + 1}"] = json
        return SimpleNamespace(status_code=201, json=lambda: {"id": f"sec{len(kept)}"})
    monkeypatch.setattr(m().requests, "post", post)
    monkeypatch.setattr(m().catalog, "url", lambda *a, **k: "http://keys")
    monkeypatch.setattr(m().key_client, "delete_key", lambda i: bool(kept.pop(i, None)))
    return kept


def test_an_image_is_written_in_full():
    assert full_image("nginx") == "docker.io/library/nginx:latest" == full_image("index.docker.io/nginx:latest")
    assert full_image("a/b:1") == "docker.io/a/b:1"
    assert full_image("reg:5000/a") == "reg:5000/a:latest" and registry_of("reg:5000/a/b:1") == "reg:5000"
    digest = "ghcr.io/a@sha256:" + "a" * 64
    assert full_image(check_image(digest)) == digest
    for an_id in ("73aaf090f3d8", "sha256:73aaf090f3d8"):   # Docker would take these for an image that is on the node
        assert full_image(an_id).startswith(f"docker.io/library/{an_id}")
    for bad in ("reg:5000", "reg:x/a", "a@sha256:12", "a:1:2"):
        with pytest.raises(ValueError):
            full_image(check_image(bad)) and check_image("!")


def test_the_address_of_a_registry():
    assert [check_registry(r) for r in ("ghcr.io", " REG.example.com ", "reg:5000", "index.docker.io")] == ["ghcr.io", "reg.example.com", "reg:5000", "docker.io"]
    for bad in ("", "reg", "https://ghcr.io", "ghcr.io/a", "a b.c", None):
        with pytest.raises(ValueError):
            check_registry(bad)


def test_a_login_is_kept_without_its_password(ct, keys):  # noqa: F811
    r = ct.post("/registries", json=LOGIN)
    assert r.status_code == 201 and "s3cret" not in r.text and "secret_id" not in r.text
    assert keys["sec1"] == {"project_id": "service", "name": "registry-work", "payload": "s3cret"}   # not the project: its members could read it
    assert ct.post("/registries", json=LOGIN).status_code == 409 and len(keys) == 1
    for bad in ({"domain": "x"}, {"username": "a:b"}, {"password": ""}, {"name": "a b"}, {"extra": 1}):
        r = ct.post("/registries", json={**LOGIN, "name": "other", **bad})
        assert r.status_code == 422, bad
    assert ct.get("/registries/work").json()["domain"] == "reg.example.com" and len(ct.get("/registries").json()["items"]) == 1
    assert ct.put("/registries/work/login", json={"username": "eve", "password": "n3w"}).json()["username"] == "eve"
    assert [k["payload"] for k in keys.values()] == ["n3w"]
    ct.who.update(project_id="p2")
    assert ct.get("/registries").json()["items"] == [] and ct.get("/registries/work").status_code == 404 and ct.delete("/registries/work").status_code == 404


def test_a_container_with_a_login(ct, keys):  # noqa: F811
    beat(ct)
    rid = ct.post("/registries", json=LOGIN).json()["id"]
    assert mk(ct, registry="work", image="nginx").status_code == 422   # the login would go to another registry
    assert mk(ct, registry="nope", image=PRIVATE).status_code == 404
    c = mk(ct, registry="work", image=PRIVATE).json()
    assert c["registry_id"] == rid
    assert beat(ct)[0]["registry"] == {"id": rid, "domain": "reg.example.com", "username": "bob", "secret_id": "sec1"}
    assert ct.delete("/registries/work").status_code == 409
    ct.delete(f"/containers/{c['id']}")
    assert ct.delete("/registries/work").status_code == 204 and keys == {}
    assert beat(ct)[0]["registry"] == {"id": rid}
    mine = ct.post("/registries", json=LOGIN).json()["id"]
    ct.who.update(project_id="p2")
    assert mk(ct, "other", registry=mine, image=PRIVATE).status_code == 404   # the login of another project


# --- on the node ---

REG = {"id": "r1", "domain": "reg.example.com", "username": "bob", "secret_id": "sec1"}


def test_the_login_is_only_there_for_the_pull(monkeypatch):
    monkeypatch.setattr(w.images.key_client, "fetch_passphrase", lambda i: {"sec1": "s3cret"}[i])
    with w.images.login(REG) as env:
        f = Path(env["DOCKER_CONFIG"]) / "config.json"
        assert f.parent.stat().st_mode & 0o077 == 0
        assert json.loads(f.read_text()) == {"auths": {"reg.example.com": {"auth": base64.b64encode(b"bob:s3cret").decode()}}}
    assert not f.parent.exists()
    with w.images.login({**REG, "domain": "docker.io"}) as env:
        assert "https://index.docker.io/v1/" in (Path(env["DOCKER_CONFIG"]) / "config.json").read_text()
    with pytest.raises(RuntimeError, match="does not exist any more"), w.images.login({"id": "r1"}):
        pass


def test_a_private_image_on_the_node_is_not_for_others(node, monkeypatch):  # noqa: F811
    monkeypatch.setattr(w.images.key_client, "fetch_passphrase", lambda i: "s3cret")
    node.private.add(PRIVATE)
    node.add("mine", image=PRIVATE, registry=REG)
    node.tick(3)
    assert node.reports[-1]["mine"]["state"] == "running" and len(node.did("docker pull")) == 1
    node.add("theirs", image=PRIVATE)
    node.tick(3)
    assert node.reports[-1]["theirs"] == {"state": "error", "error": "docker pull failed: denied", "restarted": False}
    node.add("again", image=PRIVATE, registry=REG)
    node.tick(3)
    assert node.reports[-1]["again"]["state"] == "running" and len(node.did("docker pull")) == 3   # the registry is asked each time


def test_an_image_that_the_operator_put_there_is_asked_for_and_never_removed(node):  # noqa: F811
    node.images.add("docker.io/library/tool:latest")
    node.private.add("docker.io/library/tool:latest")
    node.add("a", image="tool")
    node.tick(3)
    assert node.reports[-1]["a"]["state"] == "error" and node.did("docker create") == []
    node.private.clear()
    node.add("b", image="tool")
    node.tick(3)
    assert node.reports[-1]["b"]["state"] == "running"
    age(node, 100)
    w.clean_images({})
    assert "docker.io/library/tool:latest" in node.images


def age(node, hours):  # noqa: F811
    f = w.STATE / "images.json"
    f.write_text(json.dumps({i: {**k, "used": time.time() - hours * 3600} for i, k in json.loads(f.read_text()).items()}))


def test_images_that_nobody_uses_go_after_a_day(node, monkeypatch):  # noqa: F811
    node.add("web")
    node.add("job", image="busybox:1")
    node.tick(3)
    age(node, 25)
    w.clean_images(node.want)
    assert len(node.images) == 2
    age(node, 23)
    w.clean_images({"web": node.want["web"]})
    assert len(node.images) == 2
    age(node, 25)
    monkeypatch.setattr(w, "KEEP_HOURS", 0)
    w.clean_images({"web": node.want["web"]})
    assert len(node.images) == 2
    monkeypatch.setattr(w, "KEEP_HOURS", 24)
    node.nope = "docker image rm"   # a container has it
    w.clean_images({"web": node.want["web"]})
    assert len(node.images) == 2
    node.nope = None
    w.clean_images({"web": node.want["web"]})
    assert node.images == {"docker.io/library/nginx:1.27"} and "busybox" not in (w.STATE / "images.json").read_text()


@pytest.mark.parametrize("address,fine", [("10.0.0.5", False), ("127.0.0.1", False), ("169.254.169.254", False), ("8.8.8.8", True)])
def test_a_registry_is_not_a_way_into_the_network_of_the_node(monkeypatch, address, fine):
    from services.container_worker.app import images
    monkeypatch.setattr(images.socket, "getaddrinfo", lambda *a, **k: [(2, 1, 6, "", (address, 443))])
    monkeypatch.delenv("OUTBOUND_ALLOWED_NETWORKS", raising=False)
    images.check_address("nginx")
    if fine:
        return images.check_address("reg.example.com/a")
    with pytest.raises(RuntimeError, match="outbound_allowed_networks"):
        images.check_address("reg.example.com:5000/a")
    monkeypatch.setenv("OUTBOUND_ALLOWED_NETWORKS", f"{address}/32")
    images.check_address("reg.example.com:5000/a")
