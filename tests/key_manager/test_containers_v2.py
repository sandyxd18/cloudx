"""Containers: typed bundles of named secrets; every reference has to be a secret the caller can read."""
from tests.key_manager.conftest import bearer

A, B = bearer(project="p1", user="u1"), bearer(project="p2", user="u2")


def secret(km, headers=A, name="s", payload="x", **extra):
    return km.client.post("/secrets", json={"name": name, "payload": payload, **extra}, headers=headers).json()["id"]


def container(km, headers=A, **fields):
    return km.client.post("/containers", json={"name": "c"} | fields, headers=headers)


def refs(**named):
    return [{"name": name, "secret_id": sid} for name, sid in named.items()]


def test_a_generic_container_takes_ids_or_named_references(km):
    one, two = secret(km), secret(km)

    old = container(km, secret_refs=[one, two])
    assert old.status_code == 201 and old.json()["secret_refs"] == [one, two]
    new = container(km, secret_refs=refs(first=one, second=two))
    assert new.json()["secret_refs"] == refs(first=one, second=two)
    assert new.json()["creator_id"] == "u1"


def test_a_reference_must_be_a_secret_the_caller_can_read(km):
    mine, theirs = secret(km), secret(km, headers=B)

    gone = container(km, secret_refs=["sec-nope"])
    assert gone.status_code == 400 and "sec-nope" in gone.json()["detail"]
    other = container(km, secret_refs=[theirs])
    assert other.status_code == 400 and theirs in other.json()["detail"]
    assert container(km, secret_refs=[mine]).status_code == 201


def test_an_rsa_container_needs_a_public_and_a_private_key(km):
    pub, priv, phrase = secret(km, secret_type="public"), secret(km, secret_type="private"), secret(km, secret_type="passphrase")

    assert container(km, container_type="rsa", secret_refs=refs(public_key=pub, private_key=priv)).status_code == 201
    full = container(km, container_type="rsa", secret_refs=refs(public_key=pub, private_key=priv, private_key_passphrase=phrase))
    assert full.status_code == 201
    assert container(km, container_type="rsa", secret_refs=refs(public_key=pub)).status_code == 400
    extra = container(km, container_type="rsa", secret_refs=refs(public_key=pub, private_key=priv, certificate=pub))
    assert extra.status_code == 400 and "certificate" in extra.json()["detail"]
    assert container(km, container_type="rsa", secret_refs=[pub, priv]).status_code == 400   # names are needed


def test_a_certificate_container_needs_a_certificate(km):
    cert, key, inter = secret(km), secret(km), secret(km)

    ok = container(km, container_type="certificate", secret_refs=refs(certificate=cert, private_key=key, intermediates=inter))
    assert ok.status_code == 201
    assert container(km, container_type="certificate", secret_refs=refs(private_key=key)).status_code == 400
    assert container(km, container_type="certificate", secret_refs=refs(certificate=cert, public_key=key)).status_code == 400


def test_an_unknown_type_and_a_repeated_name_are_refused(km):
    one = secret(km)
    assert container(km, container_type="banana").status_code == 400
    assert container(km, secret_refs=[{"name": "a", "secret_id": one}, {"name": "a", "secret_id": one}]).status_code == 400


def test_list_filters_and_pages(km):
    container(km, name="a")
    container(km, name="b", container_type="rsa", secret_refs=[])   # refused: not a valid rsa container, so not listed
    container(km, name="c")
    container(km, headers=B, name="a")

    assert sorted(c["name"] for c in km.client.get("/containers", headers=A).json()) == ["a", "c"]
    assert [c["name"] for c in km.client.get("/containers", params={"name": "c"}, headers=A).json()] == ["c"]
    assert len(km.client.get("/containers", params={"limit": 1}, headers=A).json()) == 1
    assert km.client.get("/containers", params={"type": "rsa"}, headers=A).json() == []
