"""Secrets: expiry, deferred payload, /payload, metadata, validation, and 404 for another project (docs/superpowers/specs/2026-12-22-m4-barbican-design.md)."""
import base64
from datetime import datetime, timedelta, timezone

from tests.key_manager.conftest import INTERNAL, bearer

A, B = bearer(project="p1", user="u1"), bearer(project="p2", user="u2")


def make(km, headers=A, **fields):
    body = {"name": "k", "payload": "s3cret"} | fields
    return km.client.post("/secrets", json=body, headers=headers)


def future(days=1):
    return (datetime.now(timezone.utc) + timedelta(days=days)).isoformat()


def test_another_project_gets_404_not_403_for_a_secret_and_a_container(km):
    sid = make(km).json()["id"]
    cid = km.client.post("/containers", json={"name": "c"}, headers=A).json()["id"]

    for path in (f"/secrets/{sid}", f"/containers/{cid}"):
        assert km.client.get(path, headers=B).status_code == 404
        assert km.client.delete(path, headers=B).status_code == 404
    assert km.client.get(f"/secrets/{sid}", headers=A).status_code == 200


def test_has_payload_tells_a_hidden_payload_from_a_missing_one(km):
    sid = make(km).json()["id"]

    assert km.client.get(f"/secrets/{sid}", headers=A).json()["has_payload"] is True
    assert [s["has_payload"] for s in km.client.get("/secrets", headers=A).json()] == [True]   # the list has no payload but says there is one


def test_the_creator_and_the_status_are_recorded(km):
    body = make(km).json()

    assert body["creator_id"] == "u1" and body["status"] == "ACTIVE" and body["metadata"] == {}
    assert body["expiration"] is None and body["payload"] is None   # create never returns the payload


def test_a_secret_type_outside_the_list_is_refused_and_the_old_rsa_still_works(km):
    assert make(km, secret_type="banana").status_code == 400
    for ok in ("symmetric", "public", "private", "passphrase", "certificate", "opaque", "rsa"):
        if ok != "certificate":
            assert make(km, secret_type=ok).status_code == 201, ok


def test_expiration_must_be_in_the_future_and_an_expired_secret_disappears(km):
    assert make(km, expiration=future(-1)).status_code == 400
    sid = make(km, expiration=future(1)).json()["id"]
    assert km.client.get(f"/secrets/{sid}", headers=A).status_code == 200

    with km.db.SessionLocal() as db:   # time passes: the stored date is now in the past
        row = db.get(km.models.Secret, sid)
        row.expiration = datetime.now(timezone.utc) - timedelta(minutes=1)
        db.commit()

    assert km.client.get(f"/secrets/{sid}", headers=A).status_code == 404
    assert km.client.get(f"/secrets/{sid}/payload", headers=A).status_code == 404
    assert sid not in [s["id"] for s in km.client.get("/secrets", headers=A).json()]
    assert km.client.get(f"/internal/secrets/{sid}", headers=INTERNAL).status_code == 200   # services read keys without expiry


def test_an_expired_secret_can_still_be_deleted_by_its_project(km):
    """It is hidden, but its row and key must not stay for ever with no way to remove them."""
    sid = make(km, expiration=future(1)).json()["id"]
    with km.db.SessionLocal() as db:
        db.get(km.models.Secret, sid).expiration = datetime.now(timezone.utc) - timedelta(minutes=1)
        db.commit()

    assert km.client.delete(f"/secrets/{sid}", headers=bearer(project="p2")).status_code == 404
    assert km.client.delete(f"/secrets/{sid}", headers=A).status_code == 204
    assert km.client.get(f"/internal/secrets/{sid}", headers=INTERNAL).status_code == 404


def test_a_deferred_secret_gets_its_payload_once(km):
    sid = km.client.post("/secrets", json={"name": "later"}, headers=A).json()["id"]
    assert km.client.get(f"/secrets/{sid}", headers=A).json()["has_payload"] is False
    assert km.client.get(f"/secrets/{sid}", headers=A).json()["payload"] is None
    assert km.client.get(f"/secrets/{sid}/payload", headers=A).status_code == 404

    put = km.client.put(f"/secrets/{sid}", json={"payload": "now"}, headers=A)
    assert put.status_code == 204
    assert km.client.get(f"/secrets/{sid}", headers=A).json()["payload"] == "now"
    assert km.client.put(f"/secrets/{sid}", json={"payload": "again"}, headers=A).status_code == 409
    assert km.client.put(f"/secrets/{sid}", json={"payload": "x"}, headers=B).status_code == 404


def test_payload_is_returned_raw_with_its_content_type(km):
    text = make(km, payload="hello", payload_content_type="text/plain").json()["id"]
    binary = make(km, payload=base64.b64encode(b"\x00\x01\xff").decode(), payload_content_type="application/octet-stream",
                  payload_content_encoding="base64").json()["id"]

    r = km.client.get(f"/secrets/{text}/payload", headers=A)
    assert (r.status_code, r.content, r.headers["content-type"].split(";")[0]) == (200, b"hello", "text/plain")
    r = km.client.get(f"/secrets/{binary}/payload", headers=A)
    assert (r.content, r.headers["content-type"]) == (b"\x00\x01\xff", "application/octet-stream")


def test_a_base64_payload_must_be_base64(km):
    assert make(km, payload="not base64!", payload_content_encoding="base64").status_code == 400
    assert make(km, payload="aGk=", payload_content_encoding="rot13").status_code == 400
    assert make(km, payload="").status_code == 400


def test_a_certificate_secret_still_has_to_be_a_certificate(km):
    assert make(km, secret_type="certificate", payload="nope").status_code == 400


def test_metadata_is_listed_replaced_added_and_deleted(km):
    sid = make(km, metadata={"team": "a"}).json()["id"]
    url = f"/secrets/{sid}/metadata"

    assert km.client.get(url, headers=A).json() == {"metadata": {"team": "a"}}
    assert km.client.put(url, json={"metadata": {"x": "1", "y": "2"}}, headers=A).status_code == 200
    assert km.client.get(url, headers=A).json() == {"metadata": {"x": "1", "y": "2"}}
    assert km.client.post(url, json={"key": "z", "value": "3"}, headers=A).status_code == 201
    assert km.client.post(url, json={"key": "z", "value": "4"}, headers=A).status_code == 409
    assert km.client.get(f"{url}/z", headers=A).json() == {"key": "z", "value": "3"}
    assert km.client.put(f"{url}/z", json={"value": "5"}, headers=A).json() == {"key": "z", "value": "5"}
    assert km.client.delete(f"{url}/z", headers=A).status_code == 204
    assert km.client.get(f"{url}/z", headers=A).status_code == 404
    assert km.client.get(url, headers=B).status_code == 404


def test_metadata_limits(km):
    assert make(km, metadata={f"k{i}": "v" for i in range(65)}).status_code == 400
    assert make(km, metadata={"k": "v" * 257}).status_code == 400


def test_list_filters_by_name_and_type_and_pages(km):
    for i in range(3):
        make(km, name=f"n{i}", secret_type="opaque" if i else "symmetric")
    make(km, headers=B, name="n0")

    names = lambda **q: sorted(s["name"] for s in km.client.get("/secrets", params=q, headers=A).json())
    assert names() == ["n0", "n1", "n2"]
    assert names(name="n1") == ["n1"]
    assert names(secret_type="opaque") == ["n1", "n2"]
    assert len(names(limit=2)) == 2 and names(limit=2, offset=2) != names(limit=2)
