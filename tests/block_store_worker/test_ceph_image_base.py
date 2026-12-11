"""A boot volume from an image on Ceph is a clone of one base RBD per image: made once, from the image converted to
raw, with a protected snapshot `base`; removed only when no clone depends on it."""
import pytest

from services.block_store_worker.app.drivers import ceph
from shared.proc import CommandError
from tests.block_store_worker.fake_rbd import GB, Image, install

IMAGE_ID = "11111111-2222-3333-4444-555555555555"
BASE = "img-11111111222233334444555555555555"


@pytest.fixture
def rbd(monkeypatch):
    fake = install(monkeypatch)
    fake.sources["/cache/img"] = GB // 2
    return fake


def test_the_base_is_named_after_the_image():
    assert ceph.base_name(IMAGE_ID) == BASE


def test_a_base_is_made_once_with_a_protected_snapshot_and_the_images_checksum(rbd):
    assert ceph.base_checksum(BASE) is None
    ceph.create_base(BASE, IMAGE_ID, "c" * 64, "/cache/img")

    assert sorted(rbd.images) == [BASE]   # the temporary name is gone
    base = rbd.images[BASE]
    assert base.snaps == {"base": True}
    assert base.meta == {"cloudx.image_id": IMAGE_ID, "cloudx.checksum": "c" * 64}
    assert ceph.base_checksum(BASE) == "c" * 64 and ceph.base_image_id(BASE) == IMAGE_ID


def test_a_clone_depends_on_the_base_and_has_the_size_of_the_volume(rbd):
    ceph.create_base(BASE, IMAGE_ID, "c", "/cache/img")
    path = ceph.clone_base(BASE, "vol-a", 2)

    assert path == "rbd:volumes/vol-a"
    vol = rbd.images["vol-a"]
    assert vol.parent == (BASE, "base") and vol.size == 2 * GB
    assert ceph.parent_of("vol-a") == BASE
    clone = next(a for a in rbd.log if a and a[0] == "clone")
    assert "layering,exclusive-lock" in clone   # the features of a volume made by create()


def test_a_volume_smaller_than_the_image_is_refused_and_nothing_is_made(rbd):
    rbd.sources["/cache/big"] = 3 * GB
    ceph.create_base(BASE, IMAGE_ID, "c", "/cache/big")
    with pytest.raises(RuntimeError, match=r"smaller than the image"):
        ceph.clone_base(BASE, "vol-a", 2)
    assert "vol-a" not in rbd.images


def test_a_volume_of_exactly_the_image_size_is_not_resized(rbd):
    rbd.sources["/cache/two"] = 2 * GB
    ceph.create_base(BASE, IMAGE_ID, "c", "/cache/two")
    ceph.clone_base(BASE, "vol-a", 2)
    assert rbd.images["vol-a"].size == 2 * GB
    assert not [a for a in rbd.log if a and a[0] == "resize"]


def test_another_worker_making_the_base_first_wins_and_the_loser_cleans_up(rbd):
    def other_worker():
        rbd.before_rename = None
        rbd.images[BASE] = Image(size=GB // 2, meta={"cloudx.checksum": "c"}, snaps={"base": True})

    rbd.before_rename = other_worker
    ceph.create_base(BASE, IMAGE_ID, "c", "/cache/img")

    assert sorted(rbd.images) == [BASE]


def test_a_failed_conversion_leaves_no_temporary_image(rbd):
    with pytest.raises(RuntimeError):
        ceph.create_base(BASE, IMAGE_ID, "c", "/cache/missing")
    assert rbd.images == {}


def test_a_failure_after_the_conversion_removes_the_temporary_image(rbd, monkeypatch):
    real = rbd.rbd

    def protect_fails(cmd):
        if cmd[3:5] == ["snap", "protect"]:
            raise CommandError(cmd, 1, "", "rbd: permission denied")
        return real(cmd)

    monkeypatch.setattr(ceph, "output", lambda cmd, **kw: protect_fails(list(cmd)))
    with pytest.raises(RuntimeError, match="permission denied"):
        ceph.create_base(BASE, IMAGE_ID, "c", "/cache/img")
    assert rbd.images == {}


def test_a_base_with_clones_is_kept_and_one_without_is_removed(rbd):
    ceph.create_base(BASE, IMAGE_ID, "c", "/cache/img")
    ceph.clone_base(BASE, "vol-a", 1)

    assert ceph.remove_base(BASE) is False
    assert BASE in rbd.images and rbd.images[BASE].snaps == {"base": True}

    ceph.delete("vol-a")
    assert ceph.remove_base(BASE) is True
    assert rbd.images == {}


def test_a_plain_volume_has_no_base_parent(rbd):
    rbd.sources["/cache/img"] = GB
    ceph.create_from_source("vol-b", "/cache/img", 1)
    assert ceph.parent_of("vol-b") is None


def test_a_volume_restored_from_a_snapshot_has_no_base_parent(rbd):
    ceph.create("vol-c", 1)
    ceph.snapshot("vol-c", "s1")
    ceph.clone("vol-c", "s1", "vol-d")
    assert ceph.parent_of("vol-d") is None


def test_the_bases_are_listed(rbd):
    ceph.create_base(BASE, IMAGE_ID, "c", "/cache/img")
    ceph.create("vol-x", 1)
    assert ceph.list_bases() == [BASE]
