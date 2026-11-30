"""GET /images pages with `marker`: the page after the image whose id is given, in the order of `sort`; `next_marker`
is there only when another page follows."""
import importlib
import io
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

OWNER = {"project_id": "p1", "role": "member", "sub": "u-owner"}
OTHER = {"project_id": "p2", "role": "member", "sub": "u-other"}


@pytest.fixture
def img(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'i.sqlite'}")
    monkeypatch.setenv("IMAGE_STORE_PATH", str(tmp_path / "store"))
    import services.image.app.main as m

    m = importlib.reload(m)
    m.Base.metadata.create_all(bind=m.engine)
    from shared.auth_middleware import require_auth, require_user_or_internal

    who: dict = dict(OWNER)
    for dep in (require_auth, require_user_or_internal):
        m.app.dependency_overrides[dep] = lambda: who
    monkeypatch.setattr("shared.domain.domain_projects", lambda d: [])
    m.client = TestClient(m.app)
    m.as_ = lambda identity: (who.clear(), who.update(identity))
    return m


def make_images(m, *names, visibility="public"):
    ids = []
    for name in names:
        r = m.client.post("/images", data={"name": name, "disk_format": "raw", "visibility": visibility},
                          files={"file": ("f.img", io.BytesIO(b"x"))})
        assert r.status_code == 201, r.text
        ids.append(r.json()["id"])
    return ids


def walk(m, limit, **params):
    """Every page of a listing in order; returns the item lists."""
    pages, marker = [], None
    while True:
        query = {"limit": limit, **params, **({"marker": marker} if marker else {})}
        r = m.client.get("/images", params=query)
        assert r.status_code == 200, r.text
        body = r.json()
        pages.append(body["items"])
        marker = body.get("next_marker")
        if not marker:
            return pages
        assert len(pages) < 20, "the pages do not end"


def test_a_full_page_with_more_behind_it_names_the_marker_of_the_next(img):
    ids = make_images(img, "a", "b", "c", "d", "e")

    body = img.client.get("/images", params={"limit": 2}).json()

    assert [i["id"] for i in body["items"]] == ids[:2]
    assert body["next_marker"] == ids[1]


def test_following_the_markers_lists_every_image_once_in_order(img):
    ids = make_images(img, "a", "b", "c", "d", "e")

    pages = walk(img, 2)

    assert [len(p) for p in pages] == [2, 2, 1]
    assert [i["id"] for p in pages for i in p] == ids


def test_a_last_page_that_is_exactly_full_has_no_next_marker(img):
    make_images(img, "a", "b", "c", "d")

    body = img.client.get("/images", params={"limit": 2, "marker": img.client.get("/images", params={"limit": 2}).json()["next_marker"]}).json()

    assert len(body["items"]) == 2
    assert "next_marker" not in body


def test_a_listing_that_fits_has_no_next_marker(img):
    make_images(img, "a", "b", "c")

    body = img.client.get("/images").json()

    assert len(body["items"]) == 3
    assert "next_marker" not in body


def test_images_with_the_same_created_at_are_neither_repeated_nor_skipped(img):
    ids = make_images(img, "a", "b", "c", "d", "e")
    with img.SessionLocal() as db:
        for image in db.query(img.Image).all():
            image.created_at = datetime(2026, 1, 1)
        db.commit()

    pages = walk(img, 2)

    seen = [i["id"] for p in pages for i in p]
    assert sorted(seen) == sorted(ids)
    assert len(seen) == len(set(seen))


def test_sort_and_filters_apply_to_every_page(img):
    make_images(img, "a", "b", "c", "d")
    make_images(img, "p", "q", visibility="private")

    pages = walk(img, 2, sort="name:desc", visibility="public")

    assert [i["name"] for p in pages for i in p] == ["d", "c", "b", "a"]


def test_an_unknown_marker_is_a_400(img):
    make_images(img, "a")

    r = img.client.get("/images", params={"marker": "no-such-image"})

    assert r.status_code == 400
    assert r.json() == {"detail": "marker not found"}


def test_the_marker_of_an_image_the_caller_cannot_see_gives_the_same_400(img):
    (private,) = make_images(img, "mine", visibility="private")
    img.as_(OTHER)

    r = img.client.get("/images", params={"marker": private})

    assert r.status_code == 400
    assert r.json() == {"detail": "marker not found"}


@pytest.mark.parametrize("limit", [0, -1])
def test_a_limit_below_one_gives_an_empty_page_and_no_marker(img, limit):
    make_images(img, "a", "b")

    r = img.client.get("/images", params={"limit": limit})

    assert r.status_code == 200
    assert r.json() == {"items": []}
