"""Image names are unique per project. A name is looked up among the images the caller may use: its own project's
first, then public, then the ones shared with it; two candidates of the same rank -> 409 (use the id). Changing an
image by name only looks at images the caller may change."""
import io


from tests.image.test_read_access import ACCEPTED, ADMIN, OTHER, OWNER, add_members, img  # noqa: F401


def upload(m, name="base", visibility="private", as_=OWNER):
    m.as_(as_)
    r = m.client.post("/images", data={"name": name, "disk_format": "raw", "visibility": visibility},
                      files={"file": ("f.img", io.BytesIO(b"hello"))})
    m.as_(OWNER)
    return r


def get_as(m, who, ref="base"):
    m.as_(who)
    r = m.client.get(f"/images/{ref}")
    m.as_(OWNER)
    return r.json()["id"] if r.status_code == 200 else r.status_code


def test_two_projects_may_upload_the_same_name_but_one_project_may_not(img):  # noqa: F811
    assert upload(img).status_code == 201
    assert upload(img, as_=OTHER).status_code == 201
    r = upload(img)
    assert r.status_code == 409 and "already exists" in r.json()["detail"]


def test_each_project_finds_its_own_and_an_admin_needs_the_id(img):  # noqa: F811
    mine, theirs = upload(img).json()["id"], upload(img, as_=OTHER).json()["id"]
    assert get_as(img, OWNER) == mine and get_as(img, OTHER) == theirs
    assert get_as(img, ADMIN) == 409
    assert get_as(img, ADMIN, mine) == mine


def test_two_public_images_of_one_name_are_ambiguous_for_a_third_project(img):  # noqa: F811
    upload(img, visibility="public")
    upload(img, visibility="public", as_=OTHER)
    assert get_as(img, ACCEPTED) == 409


def test_an_own_private_image_comes_before_a_public_one_of_that_name(img):  # noqa: F811
    mine = upload(img).json()["id"]
    public = upload(img, visibility="public", as_=OTHER).json()["id"]
    assert get_as(img, OWNER) == mine and get_as(img, ACCEPTED) == public


def test_deleting_by_name_deletes_the_callers_own_image(img):  # noqa: F811
    mine, theirs = upload(img).json()["id"], upload(img, as_=OTHER).json()["id"]
    img.as_(ADMIN)
    assert img.client.delete("/images/base").status_code == 409
    img.as_(OWNER)
    assert img.client.delete("/images/base").status_code == 200
    assert get_as(img, OWNER, mine) == 404 and get_as(img, OTHER) == theirs


def test_changing_an_image_of_another_project_by_its_name_is_still_refused(img):  # noqa: F811
    upload(img, visibility="public", as_=OTHER)
    img.as_(OWNER)
    assert img.client.patch("/images/base", json={"min_ram_mb": 1}).status_code == 403


def test_a_rename_is_refused_only_onto_a_name_of_the_same_project(img):  # noqa: F811
    upload(img)
    other = upload(img, name="other").json()["id"]
    upload(img, name="theirs", as_=OTHER)
    r = img.client.patch(f"/images/{other}", json={"name": "base"})
    assert r.status_code == 409, r.text
    assert img.client.patch(f"/images/{other}", json={"name": "theirs"}).status_code == 200


def test_an_import_task_refuses_a_name_of_the_same_project(img):  # noqa: F811
    upload(img)
    body = {"type": "import", "input": {"import_from": "http://example.test/x.qcow2", "import_from_format": "qcow2",
                                        "image_properties": {"name": "base"}}}
    r = img.client.post("/v2/tasks", json=body)
    assert r.status_code == 409, r.text


def test_a_member_accepts_a_shared_image_by_name(img):  # noqa: F811
    upload(img, as_=OTHER)   # the same name, in the member's own project
    shared = upload(img).json()
    add_members(img, shared["id"])
    img.as_(ACCEPTED)
    assert img.client.get("/images/base").json()["id"] == shared["id"]


def test_the_list_filters_by_owner(img):  # noqa: F811
    upload(img, visibility="public")
    theirs = upload(img, visibility="public", as_=OTHER).json()["id"]
    img.as_(ADMIN)
    rows = img.client.get("/images", params={"owner": "p2", "name": "base"}).json()["items"]
    assert [i["id"] for i in rows] == [theirs]
