"""A volume from a signed image: block-store-worker checks the signature against the bytes it uses (SHA-256 is the
checksum the node cache already matched; another hash method reads the cached file) before it makes a base or a
volume, and the trusted certificates of the server the volume is for."""
import hashlib

import pytest

from services.block_store_worker.app import images, main as worker
from shared import image_trust
from tests.block_store_worker.test_volume_from_image import DATA, IMAGE, BASE, env, lv  # noqa: F401  (fixture)

SIGNED = {**IMAGE, "properties": {"img_signature": "c2ln", "img_signature_hash_method": "SHA-256",
                                  "img_signature_key_type": "RSA-PSS", "img_signature_certificate_uuid": "c1"}}


@pytest.fixture
def trust(monkeypatch, env):  # noqa: F811
    seen = {"checks": [], "refuse": None}

    def check(image, digest_of, trusted, require_signed=None):
        method = (image.get("properties") or {}).get("img_signature_hash_method", "SHA-256")
        seen["checks"].append((image["id"], digest_of(method), trusted))
        if seen["refuse"]:
            raise image_trust.ImageTrustError(seen["refuse"])

    monkeypatch.setattr(images.image_trust, "check", check)
    return seen


def make(record, monkeypatch, volume_id="v1", backend="ceph", **args):
    monkeypatch.setattr(images, "record", lambda ref, url: dict(record))
    worker.handle_create_volume({"volume_id": volume_id, "backend": backend, "size_gb": 1, "image_ref": "cirros", **args})


def test_the_check_gets_the_checksum_as_the_sha256_digest(env, trust, monkeypatch):  # noqa: F811
    rbd, state = env
    make(SIGNED, monkeypatch, trusted_image_certificates=["root"])

    assert state["errors"] == []
    assert trust["checks"] == [(IMAGE["id"], hashlib.sha256(DATA).digest(), ["root"])]


def test_another_hash_reads_the_cached_file(env, trust, monkeypatch):  # noqa: F811
    rbd, state = env
    record = {**SIGNED, "properties": {**SIGNED["properties"], "img_signature_hash_method": "SHA-384"}}
    make(record, monkeypatch)

    assert trust["checks"][0][1] == hashlib.sha384(DATA).digest()
    assert state["downloads"] == 1   # the file read for the digest is the one the volume is made from


def test_a_refused_image_makes_no_base_and_no_volume(env, trust, monkeypatch):  # noqa: F811
    rbd, state = env
    trust["refuse"] = "image signature verification failed: the signature does not match the image data"
    make(SIGNED, monkeypatch)

    assert state["errors"] and "signature verification failed" in state["errors"][0][1]
    assert BASE not in rbd.images and lv("v1") not in rbd.images


def test_a_clone_from_an_existing_base_is_checked_too(env, trust, monkeypatch):  # noqa: F811
    rbd, state = env
    make(SIGNED, monkeypatch, volume_id="v1")
    trust["refuse"] = "image cirros is not signed, but trusted certificates were asked for"
    make(SIGNED, monkeypatch, volume_id="v2", trusted_image_certificates=["other"])

    assert len(trust["checks"]) == 2
    assert lv("v2") not in rbd.images and state["errors"][-1][0] == "v2"


@pytest.mark.parametrize("backend", ["lvm", "nfs"])
def test_every_backend_checks(env, trust, monkeypatch, backend):  # noqa: F811
    rbd, state = env
    trust["refuse"] = "no"
    monkeypatch.setattr(images, "lvm", None)   # never reached
    monkeypatch.setattr(images, "nfs", None)
    make(SIGNED, monkeypatch, backend=backend)

    assert len(trust["checks"]) == 1 and state["errors"]


def test_an_unsigned_image_still_goes_through_the_check(env, trust, monkeypatch):  # noqa: F811
    """require_signed_images is the check's to apply: the worker asks for every image."""
    rbd, state = env
    make(IMAGE, monkeypatch)

    assert len(trust["checks"]) == 1 and state["errors"] == []
