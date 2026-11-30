"""Address scopes, and subnets taken from a subnet pool (the link that gives a scope its meaning)."""
import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def api(networking, monkeypatch):
    from shared.auth_middleware import require_auth

    who = {"project_id": "proj-1", "role": "member"}
    networking.app.dependency_overrides[require_auth] = lambda: who
    monkeypatch.setattr(networking.ovn_cli, "ovn", lambda *a, **k: "")
    monkeypatch.setattr(networking.events, "_rpc", type("Rpc", (), {"publish_event": lambda *a, **k: None})())
    networking.who = who
    networking.client = TestClient(networking.app)
    return networking


def scope(api, name="corp", **extra):
    r = api.client.post("/address-scopes", json={"name": name, **extra})
    assert r.status_code == 201, r.text
    return r.json()


def pool(api, name="pool-a", prefixes=("10.0.0.0/16",), **extra):
    r = api.client.post("/subnetpools", json={"name": name, "prefixes": list(prefixes), **extra})
    assert r.status_code == 201, r.text
    return r.json()


def network(api, name="net-1"):
    r = api.client.post("/networks", json={"name": name})
    assert r.status_code == 201, r.text
    return r.json()


def subnet(api, name, **body):
    return api.client.post("/subnets", json={"name": name, "network": "net-1", **body})


# ── address scopes ──────────────────────────────────────────────────────────────

def test_a_scope_is_created_shown_listed_renamed_and_deleted(api):
    s = scope(api, ip_version=6, shared=True)
    assert (s["name"], s["ip_version"], s["shared"], s["project_id"]) == ("corp", 6, True, "proj-1")

    assert api.client.get(f"/address-scopes/{s['id']}").json()["id"] == s["id"]
    assert [x["id"] for x in api.client.get("/address-scopes").json()["address_scopes"]] == [s["id"]]
    r = api.client.put(f"/address-scopes/{s['id']}", json={"name": "renamed", "shared": False})
    assert r.status_code == 200 and (r.json()["name"], r.json()["shared"]) == ("renamed", False)
    assert api.client.delete(f"/address-scopes/{s['id']}").status_code == 204
    assert api.client.get(f"/address-scopes/{s['id']}").status_code == 404


def test_two_scopes_with_one_name_in_a_project_are_a_conflict(api):
    scope(api)
    assert api.client.post("/address-scopes", json={"name": "corp"}).status_code == 409


@pytest.mark.parametrize("version", [0, 5, 46])
def test_a_scope_is_ipv4_or_ipv6(api, version):
    assert api.client.post("/address-scopes", json={"name": "x", "ip_version": version}).status_code == 422


def test_a_private_scope_is_hidden_from_other_projects_and_a_shared_one_is_not(api):
    private, shared = scope(api, "priv"), scope(api, "pub", shared=True)
    api.who["project_id"] = "proj-2"

    assert api.client.get(f"/address-scopes/{private['id']}").status_code == 404
    assert [x["name"] for x in api.client.get("/address-scopes").json()["address_scopes"]] == ["pub"]
    assert api.client.get(f"/address-scopes/{shared['id']}").status_code == 200
    assert api.client.delete(f"/address-scopes/{shared['id']}").status_code in (403, 404)  # not theirs


def test_a_scope_with_pools_cannot_be_deleted(api):
    s = scope(api)
    pool(api, address_scope_id=s["id"])
    assert api.client.delete(f"/address-scopes/{s['id']}").status_code == 409


# ── pools in a scope ────────────────────────────────────────────────────────────

def test_a_pool_joins_a_scope_and_shows_it(api):
    s = scope(api)
    p = pool(api, address_scope_id=s["id"])
    assert p["address_scope_id"] == s["id"] and p["ip_version"] == 4


def test_a_pool_without_a_scope_shows_none(api):
    assert pool(api)["address_scope_id"] is None


def test_the_prefixes_of_a_pool_must_match_the_ip_version_of_its_scope(api):
    s = scope(api, ip_version=6)
    r = api.client.post("/subnetpools", json={"name": "p", "prefixes": ["10.0.0.0/16"], "address_scope_id": s["id"]})
    assert r.status_code == 400


def test_a_pool_cannot_mix_ip_versions_or_hold_junk(api):
    assert api.client.post("/subnetpools", json={"name": "m", "prefixes": ["10.0.0.0/16", "fd00::/48"]}).status_code == 400
    assert api.client.post("/subnetpools", json={"name": "j", "prefixes": ["not-a-cidr"]}).status_code == 400


def test_pools_in_one_scope_may_not_overlap(api):
    s = scope(api)
    pool(api, "a", ["10.0.0.0/16"], address_scope_id=s["id"])
    r = api.client.post("/subnetpools", json={"name": "b", "prefixes": ["10.0.5.0/24"], "address_scope_id": s["id"]})
    assert r.status_code == 409


def test_pools_in_different_scopes_or_none_may_overlap(api):
    s1, s2 = scope(api, "one"), scope(api, "two")
    pool(api, "a", ["10.0.0.0/16"], address_scope_id=s1["id"])
    pool(api, "b", ["10.0.0.0/16"], address_scope_id=s2["id"])
    pool(api, "c", ["10.0.0.0/16"])


def test_an_unknown_or_foreign_scope_is_a_404_and_no_pool_is_made(api):
    private = scope(api)
    api.who["project_id"] = "proj-2"
    for ref in ("nope", private["id"]):
        assert api.client.post("/subnetpools", json={"name": "p", "prefixes": ["10.0.0.0/16"], "address_scope_id": ref}).status_code == 404
    assert api.client.get("/subnetpools").json()["subnet_pools"] == []


def test_a_pool_can_be_moved_into_a_scope_and_out_while_it_has_no_subnets(api):
    s = scope(api)
    p = pool(api)
    r = api.client.put(f"/subnetpools/{p['id']}", json={"address_scope_id": s["id"]})
    assert r.status_code == 200 and r.json()["address_scope_id"] == s["id"]
    r = api.client.put(f"/subnetpools/{p['id']}", json={"address_scope_id": None})
    assert r.json()["address_scope_id"] is None


def test_a_pool_with_subnets_keeps_its_scope(api):
    s = scope(api)
    p = pool(api)
    network(api)
    assert subnet(api, "s1", subnetpool_id=p["id"]).status_code == 201

    assert api.client.put(f"/subnetpools/{p['id']}", json={"address_scope_id": s["id"]}).status_code == 409


# ── subnets from a pool ─────────────────────────────────────────────────────────

def test_a_subnet_takes_the_default_prefix_length_from_the_pool(api):
    p = pool(api, prefixes=["10.0.0.0/16"], default_prefixlen=24)
    network(api)

    r = subnet(api, "s1", subnetpool_id=p["id"])

    assert r.status_code == 201, r.text
    body = r.json()
    assert body["cidr"] == "10.0.0.0/24" and body["subnetpool_id"] == p["id"]
    assert body["gateway_ip"] == "10.0.0.1"          # first host when none is given


def test_the_next_subnet_gets_the_next_free_block(api):
    p = pool(api, prefixes=["10.0.0.0/16"])
    network(api)
    cidrs = [subnet(api, f"s{i}", subnetpool_id=p["id"], prefixlen=24).json()["cidr"] for i in range(3)]
    assert cidrs == ["10.0.0.0/24", "10.0.1.0/24", "10.0.2.0/24"]


def test_a_freed_block_is_given_out_again(api):
    p = pool(api, prefixes=["10.0.0.0/16"])
    network(api)
    first = subnet(api, "s1", subnetpool_id=p["id"], prefixlen=24).json()
    subnet(api, "s2", subnetpool_id=p["id"], prefixlen=24)
    assert api.client.delete(f"/subnets/{first['id']}").status_code == 200

    assert subnet(api, "s3", subnetpool_id=p["id"], prefixlen=24).json()["cidr"] == "10.0.0.0/24"


def test_a_prefix_length_that_does_not_fit_in_a_block_of_the_pool_is_refused(api):
    p = pool(api, prefixes=["10.0.0.0/24"], min_prefixlen=16)
    network(api)
    assert subnet(api, "s", subnetpool_id=p["id"], prefixlen=20).status_code == 400   # larger than the prefix itself


@pytest.mark.parametrize("prefixlen", [7, 8, 29, 33])
def test_a_prefix_length_outside_min_and_max_is_refused(api, prefixlen):
    p = pool(api, prefixes=["10.0.0.0/8"], min_prefixlen=16, max_prefixlen=28)
    network(api)
    assert subnet(api, "s", subnetpool_id=p["id"], prefixlen=prefixlen).status_code == 400


def test_a_full_pool_answers_409(api):
    p = pool(api, prefixes=["192.168.0.0/24"], min_prefixlen=24, max_prefixlen=24, default_prefixlen=24)
    network(api)
    assert subnet(api, "a", subnetpool_id=p["id"]).status_code == 201
    assert subnet(api, "b", subnetpool_id=p["id"]).status_code == 409


def test_an_explicit_cidr_must_lie_inside_the_pool(api):
    p = pool(api, prefixes=["10.0.0.0/16"])
    network(api)
    assert subnet(api, "out", subnetpool_id=p["id"], cidr="192.168.0.0/24", gateway_ip="192.168.0.1").status_code == 400
    r = subnet(api, "in", subnetpool_id=p["id"], cidr="10.0.7.0/24")
    assert r.status_code == 201 and r.json()["cidr"] == "10.0.7.0/24"


def test_an_explicit_cidr_that_overlaps_a_subnet_of_the_pool_is_a_conflict(api):
    p = pool(api, prefixes=["10.0.0.0/16"])
    network(api)
    subnet(api, "a", subnetpool_id=p["id"], cidr="10.0.7.0/24")
    assert subnet(api, "b", subnetpool_id=p["id"], cidr="10.0.7.0/25").status_code == 409


def test_a_subnet_needs_a_cidr_or_a_pool(api):
    network(api)
    assert subnet(api, "s").status_code == 400


def test_a_pool_that_is_ipv6_gives_an_ipv6_subnet(api):
    p = pool(api, prefixes=["fd00:10::/48"], default_prefixlen=64, min_prefixlen=48, max_prefixlen=64)
    network(api)
    r = subnet(api, "v6", subnetpool_id=p["id"])
    assert r.status_code == 201, r.text
    assert r.json()["cidr"] == "fd00:10::/64" and r.json()["ip_version"] == 6


def test_a_pool_of_another_project_is_not_usable_unless_shared(api):
    private = pool(api, "priv", ["10.0.0.0/16"])
    shared = pool(api, "pub", ["172.16.0.0/16"], shared=True)
    api.who["project_id"] = "proj-2"
    network(api)
    assert subnet(api, "a", subnetpool_id=private["id"]).status_code == 404
    assert subnet(api, "b", subnetpool_id=shared["id"]).status_code == 201


def test_a_pool_with_subnets_cannot_be_deleted(api):
    api.who["role"] = "admin"
    p = pool(api)
    network(api)
    subnet(api, "s", subnetpool_id=p["id"])
    assert api.client.delete(f"/subnetpools/{p['id']}").status_code == 409


# ── what a network and a subnet show ────────────────────────────────────────────

def test_a_network_shows_the_scope_of_its_subnets(api):
    s = scope(api)
    p = pool(api, address_scope_id=s["id"])
    n = network(api)
    subnet(api, "s", subnetpool_id=p["id"])

    shown = api.client.get(f"/networks/{n['id']}").json()
    assert shown["ipv4_address_scope"] == s["id"] and shown["ipv6_address_scope"] is None


def test_a_network_with_a_subnet_outside_any_scope_shows_none(api):
    s = scope(api)
    p = pool(api, address_scope_id=s["id"])
    n = network(api)
    subnet(api, "scoped", subnetpool_id=p["id"])
    subnet(api, "plain", cidr="192.168.9.0/24", gateway_ip="192.168.9.1")

    assert api.client.get(f"/networks/{n['id']}").json()["ipv4_address_scope"] is None


def test_a_subnet_shows_the_pool_it_came_from(api):
    p = pool(api)
    network(api)
    created = subnet(api, "s", subnetpool_id=p["id"]).json()
    assert api.client.get(f"/subnets/{created['id']}").json()["subnetpool_id"] == p["id"]
