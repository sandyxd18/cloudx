"""Rebuild and rescue read their image on the compute node: the download is matched against the image's SHA-256
checksum (a cached file counts only for the checksum it was downloaded for), and the image must pass the signature
check with the server's trusted certificates before a disk is made from it."""
import hashlib

import pytest

from services.compute_worker.app import image_manager, worker
from shared import catalog, image_trust

DATA = b"rescue image " * 64


class Resp:
    def __init__(self, body=None, data=DATA):
        self._body, self._data = body or {}, data

    def raise_for_status(self):
        pass

    def json(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def iter_content(self, chunk_size=0):
        return iter([self._data[:100], self._data[100:]])


@pytest.fixture
def node(monkeypatch, tmp_path):
    monkeypatch.setattr(catalog, "url", lambda service, interface="internal": "http://img:8002")
    monkeypatch.setattr(image_manager, "IMAGE_CACHE_DIR", tmp_path / "cache")
    state = {"record": {"id": "img1", "size": len(DATA), "checksum": hashlib.sha256(DATA).hexdigest(),
                        "filename": "cirros.qcow2"},
             "data": DATA, "downloads": 0, "checks": [], "refuse": None, "converted": []}

    def get(url, **kw):
        if url.endswith("/download"):
            state["downloads"] += 1
            return Resp(data=state["data"])
        return Resp(dict(state["record"]))

    def check(image, digest_of, trusted, require_signed=None):
        method = (image.get("properties") or {}).get("img_signature_hash_method", "SHA-256")
        state["checks"].append((image["id"], digest_of(method), trusted))
        if state["refuse"]:
            raise image_trust.ImageTrustError(state["refuse"])

    monkeypatch.setattr(image_manager.requests, "get", get)
    monkeypatch.setattr(image_manager.image_trust, "check", check)
    monkeypatch.setattr(image_manager, "run", lambda cmd, **kw: state["converted"].append(cmd))
    monkeypatch.setattr(image_manager.disk_image, "check", lambda path, **kw: {"format": "qcow2"})   # not a real image, and CI has no qemu-img
    return state, tmp_path


def test_a_download_that_does_not_match_the_checksum_is_refused_and_not_kept(node):
    state, tmp = node
    state["data"] = DATA + b"tampered"

    with pytest.raises(RuntimeError, match="checksum"):
        image_manager.download_and_prepare_disk("img1", tmp / "disk.qcow2")
    assert list((tmp / "cache").iterdir()) == [] and state["converted"] == []


def test_a_cached_file_is_used_again_for_the_same_checksum(node):
    state, tmp = node
    image_manager.download_and_prepare_disk("img1", tmp / "a.qcow2")
    image_manager.download_and_prepare_disk("img1", tmp / "b.qcow2")

    assert state["downloads"] == 1


def test_a_record_with_another_checksum_downloads_again(node):
    state, tmp = node
    image_manager.download_and_prepare_disk("img1", tmp / "a.qcow2")
    state["data"] = b"new version"
    state["record"].update(checksum=hashlib.sha256(b"new version").hexdigest(), size=len(b"new version"))
    image_manager.download_and_prepare_disk("img1", tmp / "b.qcow2")

    assert state["downloads"] == 2


def test_the_check_gets_the_checksum_and_the_trusted_list(node):
    state, tmp = node
    image_manager.download_and_prepare_disk("img1", tmp / "disk.qcow2", trusted=["root"])

    assert state["checks"] == [("img1", hashlib.sha256(DATA).digest(), ["root"])]


def test_another_hash_method_reads_the_cached_file(node):
    state, tmp = node
    state["record"]["properties"] = {"img_signature_hash_method": "SHA-512"}
    image_manager.download_and_prepare_disk("img1", tmp / "disk.qcow2")

    assert state["checks"][0][1] == hashlib.sha512(DATA).digest()


def test_a_refused_image_makes_no_disk(node):
    state, tmp = node
    state["refuse"] = "image signature verification failed: the signature does not match the image data"

    with pytest.raises(image_trust.ImageTrustError):
        image_manager.download_and_prepare_disk("img1", tmp / "disk.qcow2")
    assert state["converted"] == []


@pytest.mark.parametrize("action", ["rebuild", "rescue"])
def test_rebuild_and_rescue_pass_the_servers_list(monkeypatch, tmp_path, action):
    seen = []
    monkeypatch.setattr(image_manager, "download_and_prepare_disk", lambda ref, path, trusted=None: seen.append((ref, trusted)))
    monkeypatch.setattr(worker, "expose_to_host_libvirt", lambda *p: None)
    monkeypatch.setattr(worker.cloudinit, "create_config_drive", lambda *a, **k: tmp_path / "seed.iso")
    monkeypatch.setattr(worker.libvirt_driver, "rebuild", lambda *a, **k: None)
    monkeypatch.setattr(worker, "_nics_of", lambda sid, payload: ({}, [], []))
    payload = {"libvirt_domain_name": "d", "instance_dir": str(tmp_path), "image": {"id": "img2"}, "rescue_image_id": "img2",
               "trusted_image_certificates": ["root"]}

    (worker.rebuild_server if action == "rebuild" else worker.rescue_server)("s1", payload)

    assert seen == [("img2", ["root"])]
