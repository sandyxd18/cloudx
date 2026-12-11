"""The node's image cache: an image is downloaded once per node and checked against its checksum; the cache stays under
its size limit by dropping the images used longest ago, never one in use; a limit of 0 turns it off."""
import hashlib
import os
import threading
import time

import pytest

from services.block_store_worker.app.image_cache import ImageCache

DATA = {"a": b"a" * 6, "b": b"b" * 6, "c": b"c" * 3}


def image(name, data=None, **over):
    data = DATA[name] if data is None else data
    return {"id": f"id-{name}", "size": len(data), "checksum": hashlib.sha256(data).hexdigest(), **over}


class Fetcher:
    def __init__(self, data=None, delay=0.0):
        self.calls, self.data, self.delay = 0, data, delay

    def __call__(self, img):
        def write(fh):
            self.calls += 1
            time.sleep(self.delay)
            fh.write(self.data if self.data is not None else DATA[img["id"].removeprefix("id-")])
        return write


def read(path):
    with open(path, "rb") as fh:
        return fh.read()


def cached(tmp_path):
    return sorted(p.name for p in tmp_path.iterdir() if p.suffix == ".img")


def test_an_image_is_downloaded_once(tmp_path):
    cache, fetch = ImageCache(str(tmp_path), 100), Fetcher()
    for _ in range(2):
        with cache.open(image("a"), fetch(image("a"))) as path:
            assert read(path) == DATA["a"]
    assert fetch.calls == 1 and cached(tmp_path) == ["id-a.img"]


def test_a_download_that_does_not_match_the_checksum_is_refused_and_not_kept(tmp_path):
    cache = ImageCache(str(tmp_path), 100)
    with pytest.raises(RuntimeError, match="checksum"):
        with cache.open(image("a"), Fetcher(b"tampered")(image("a"))):
            pytest.fail("no path for a bad download")
    assert cached(tmp_path) == [] and not [p for p in tmp_path.iterdir() if ".part" in p.name]


def test_an_image_whose_checksum_changed_is_downloaded_again(tmp_path):
    cache, fetch = ImageCache(str(tmp_path), 100), Fetcher()
    with cache.open(image("a"), fetch(image("a"))):
        pass
    new = image("a", b"A" * 6)
    with cache.open(new, Fetcher(b"A" * 6)(new)) as path:
        assert read(path) == b"A" * 6


def test_a_checksum_that_is_not_sha256_is_not_checked(tmp_path):
    cache = ImageCache(str(tmp_path), 100)
    with cache.open(image("a", checksum=""), Fetcher()(image("a"))) as path:
        assert read(path) == DATA["a"]


def test_a_limit_of_zero_downloads_each_time_and_keeps_nothing(tmp_path):
    cache, fetch = ImageCache(str(tmp_path / "cache"), 0), Fetcher()
    paths = []
    for _ in range(2):
        with cache.open(image("a"), fetch(image("a"))) as path:
            assert read(path) == DATA["a"]
            paths.append(path)
    assert fetch.calls == 2 and not any(os.path.exists(p) for p in paths)
    assert not (tmp_path / "cache").exists() or cached(tmp_path / "cache") == []


def test_an_image_larger_than_the_limit_is_not_kept(tmp_path):
    cache, fetch = ImageCache(str(tmp_path), 5), Fetcher()
    with cache.open(image("a"), fetch(image("a"))) as path:
        assert read(path) == DATA["a"]
    assert cached(tmp_path) == [] and not os.path.exists(path)


def test_the_image_used_longest_ago_goes_first(tmp_path):
    cache, fetch = ImageCache(str(tmp_path), 13), Fetcher()
    for name in ("a", "c"):
        with cache.open(image(name), fetch(image(name))):
            pass
    os.utime(tmp_path / "id-a.img", (1, 1))   # used long ago
    with cache.open(image("b"), fetch(image("b"))):
        pass
    assert cached(tmp_path) == ["id-b.img", "id-c.img"]


def test_an_image_in_use_is_not_dropped(tmp_path):
    cache, fetch = ImageCache(str(tmp_path), 10), Fetcher()
    with cache.open(image("a"), fetch(image("a"))) as path_a:
        os.utime(path_a, (1, 1))
        with cache.open(image("b"), fetch(image("b"))):
            assert read(path_a) == DATA["a"]
    assert "id-a.img" in cached(tmp_path)


def test_two_workers_asking_for_one_image_download_it_once(tmp_path):
    cache, fetch = ImageCache(str(tmp_path), 100), Fetcher(delay=0.3)
    got = []

    def use():
        with cache.open(image("a"), fetch(image("a"))) as path:
            got.append(read(path))

    threads = [threading.Thread(target=use) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert got == [DATA["a"]] * 2 and fetch.calls == 1


def test_an_id_that_is_not_a_plain_name_is_not_kept(tmp_path):
    cache, fetch = ImageCache(str(tmp_path / "c"), 100), Fetcher()
    bad = image("a", id="../escape")
    with cache.open(bad, fetch(image("a"))) as path:
        assert read(path) == DATA["a"]
    assert not (tmp_path / "escape.img").exists() and not os.path.exists(path)


def test_images_that_are_gone_are_forgotten(tmp_path):
    cache, fetch = ImageCache(str(tmp_path), 100), Fetcher()
    for name in ("a", "b"):
        with cache.open(image(name), fetch(image(name))):
            pass
    assert cache.forget(lambda image_id: image_id == "id-a") == ["id-a"]
    assert cached(tmp_path) == ["id-b.img"]


def test_the_cache_directory_is_private(tmp_path):
    cache = ImageCache(str(tmp_path / "cache"), 100)
    with cache.open(image("a"), Fetcher()(image("a"))):
        pass
    assert (tmp_path / "cache").stat().st_mode & 0o077 == 0
