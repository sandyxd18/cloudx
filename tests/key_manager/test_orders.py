"""Orders: the service makes a key (symmetric) or a key pair (RSA) and stores it as secrets of the caller's project."""
import base64

from cryptography.hazmat.primitives import serialization

from tests.key_manager.conftest import bearer

A, B = bearer(project="p1", user="u1"), bearer(project="p2", user="u2")


def order(km, type="key", headers=A, **meta):
    return km.client.post("/orders", json={"type": type, "meta": meta}, headers=headers)


def raw(km, secret_id, headers=A) -> bytes:
    return km.client.get(f"/secrets/{secret_id}/payload", headers=headers).content


def test_a_key_order_makes_a_random_symmetric_secret(km):
    made = order(km, name="disk", bit_length=256)

    assert made.status_code == 202
    body = km.client.get(f"/orders/{made.json()['id']}", headers=A).json()
    assert made.json()["order_ref"] == body["id"]
    assert (body["type"], body["status"], body["container_ref"]) == ("key", "ACTIVE", None)
    secret = km.client.get(f"/secrets/{body['secret_ref']}", headers=A).json()
    assert (secret["name"], secret["secret_type"], secret["algorithm"], secret["bit_length"]) == ("disk", "symmetric", "aes", 256)
    assert (secret["payload_content_type"], secret["payload_content_encoding"]) == ("application/octet-stream", "base64")
    assert len(raw(km, body["secret_ref"])) == 32 and secret["creator_id"] == "u1" and secret["project_id"] == "p1"


def test_the_key_sizes_and_two_orders_that_differ(km):
    sizes = {}
    for bits in (128, 192, 256):
        sid = km.client.get(f"/orders/{order(km, bit_length=bits).json()['id']}", headers=A).json()["secret_ref"]
        sizes[bits] = len(raw(km, sid))
    assert sizes == {128: 16, 192: 24, 256: 32}
    first, second = (km.client.get(f"/orders/{order(km).json()['id']}", headers=A).json()["secret_ref"] for _ in range(2))
    assert raw(km, first) != raw(km, second)


def test_a_key_order_with_a_size_or_algorithm_it_cannot_make_is_refused_and_leaves_nothing(km):
    assert order(km, bit_length=100).status_code == 400
    assert order(km, algorithm="des").status_code == 400
    assert km.client.get("/orders", headers=A).json() == [] and km.client.get("/secrets", headers=A).json() == []


def test_an_asymmetric_order_makes_an_rsa_container(km):
    made = order(km, "asymmetric", name="pair", bit_length=2048)

    assert made.status_code == 202
    body = km.client.get(f"/orders/{made.json()['id']}", headers=A).json()
    assert body["secret_ref"] is None
    container = km.client.get(f"/containers/{body['container_ref']}", headers=A).json()
    assert container["container_type"] == "rsa" and container["name"] == "pair"
    parts = {r["name"]: r["secret_id"] for r in container["secret_refs"]}
    assert set(parts) == {"public_key", "private_key"}
    private = serialization.load_pem_private_key(raw(km, parts["private_key"]), password=None)
    public = serialization.load_pem_public_key(raw(km, parts["public_key"]))
    assert private.key_size == 2048 and private.public_key().public_numbers() == public.public_numbers()
    kinds = {n: km.client.get(f"/secrets/{i}", headers=A).json()["secret_type"] for n, i in parts.items()}
    assert kinds == {"public_key": "public", "private_key": "private"}


def test_a_pass_phrase_protects_the_private_key_and_is_kept_as_a_secret(km):
    body = km.client.get(f"/orders/{order(km, 'asymmetric', pass_phrase='open sesame').json()['id']}", headers=A).json()
    container = km.client.get(f"/containers/{body['container_ref']}", headers=A).json()
    parts = {r["name"]: r["secret_id"] for r in container["secret_refs"]}

    assert set(parts) == {"public_key", "private_key", "private_key_passphrase"}
    assert raw(km, parts["private_key_passphrase"]) == b"open sesame"
    pem = raw(km, parts["private_key"])
    serialization.load_pem_private_key(pem, password=b"open sesame")
    try:
        serialization.load_pem_private_key(pem, password=None)
    except TypeError:
        pass
    else:
        raise AssertionError("the private key was not encrypted")


def test_rsa_sizes_and_what_cannot_be_ordered(km):
    assert order(km, "asymmetric", bit_length=1024).status_code == 400
    assert order(km, "asymmetric", algorithm="dsa").status_code == 400
    cert = order(km, "certificate")
    assert cert.status_code == 400 and "certificate" in cert.json()["detail"]
    assert order(km, "banana").status_code == 400


def test_orders_are_listed_shown_and_deleted_in_the_own_project_only(km):
    mine = order(km, name="a").json()["id"]
    order(km, name="b", headers=B)

    assert [o["id"] for o in km.client.get("/orders", headers=A).json()] == [mine]
    assert km.client.get(f"/orders/{mine}", headers=B).status_code == 404
    assert km.client.delete(f"/orders/{mine}", headers=B).status_code == 404
    secret_id = km.client.get(f"/orders/{mine}", headers=A).json()["secret_ref"]
    assert km.client.delete(f"/orders/{mine}", headers=A).status_code == 204
    assert km.client.get(f"/orders/{mine}", headers=A).status_code == 404
    assert km.client.get(f"/secrets/{secret_id}", headers=A).status_code == 200   # the key outlives its order
    assert len(km.client.get("/orders", params={"limit": 1}, headers=B).json()) == 1


def test_the_key_of_an_order_is_base64_of_the_bytes_that_the_payload_route_returns(km):
    sid = km.client.get(f"/orders/{order(km).json()['id']}", headers=A).json()["secret_ref"]

    stored = km.client.get(f"/secrets/{sid}", headers=A).json()["payload"]

    assert base64.b64decode(stored) == raw(km, sid)
