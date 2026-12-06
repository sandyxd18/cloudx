"""A port's name is unique within its project only, and OVN's namespace is one for all: the logical port is named by the
server, and every later operation goes to the name stored with the port."""
import pytest
import requests
from fastapi.testclient import TestClient

ONE = {"project_id": "proj-1", "role": "member"}
TWO = {"project_id": "proj-2", "role": "member"}


@pytest.fixture(autouse=True)
def _router_metadata_mode(monkeypatch):
    # These tests count addresses and logical ports. In the default localport mode every IPv4 subnet with DHCP also gets
    # a metadata port (its first free address, one more logical port); that is tested in test_metadata_port.py.
    monkeypatch.setenv("METADATA_MODE", "router")


@pytest.fixture
def api(networking, monkeypatch):
    """networking-api over a stand-in for OVN that keeps logical ports by name, as OVN does."""
    from shared.auth_middleware import require_auth, require_user_or_internal

    who = {"project_id": "proj-1", "role": "admin"}
    networking.app.dependency_overrides[require_auth] = lambda: who
    networking.app.dependency_overrides[require_user_or_internal] = lambda: who
    lsps = {}   # name -> {"addresses": [...], "tag": str | None}

    def ovn(*args, **kwargs):
        words = [a for a in args if not a.startswith("--")]
        command, rest = words[0], words[1:]
        if command == "lsp-add":
            lsps.setdefault(rest[1], {"addresses": [], "tag": None})
        elif command == "lsp-del":
            lsps.pop(rest[0], None)
        elif command == "lsp-set-addresses" and rest[0] in lsps:
            lsps[rest[0]]["addresses"] = rest[1:]
        elif command in ("set", "clear") and rest[0] == "Logical_Switch_Port" and rest[1] in lsps:
            tags = [a for a in rest[2:] if a == "tag" or a.startswith("tag=")]
            if tags:
                lsps[rest[1]]["tag"] = tags[0].partition("=")[2] or None
        return "uuid-1" if "create" in args else ""

    def no_auth_api(url, **kwargs):   # the quota check asks it; resolving its name is slow
        raise requests.ConnectionError("auth-api is not part of this test")

    monkeypatch.setattr(requests, "get", no_auth_api)
    monkeypatch.setattr(networking.ovn_cli, "ovn", ovn)
    monkeypatch.setattr(networking.events, "_rpc", type("Rpc", (), {"publish_event": lambda *a, **k: None})())
    networking.who, networking.lsps = who, lsps
    networking.client = TestClient(networking.app, raise_server_exceptions=False)
    assert networking.client.post("/networks", json={"name": "shared-net"}).status_code == 201
    net = networking.client.get("/networks/shared-net").json()["id"]
    assert networking.client.post("/rbac-policies", json={"object_id": net, "action": "access_as_shared", "target_project": "*"}).status_code == 201
    r = networking.client.post("/subnets", json={"name": "s1", "network": "shared-net", "cidr": "10.1.0.0/24", "gateway": "10.1.0.1"})
    assert r.status_code == 201, r.text
    with networking.SessionLocal() as db:
        db.add(networking.SecurityGroup(name="default", project_id=None))
        db.commit()
    networking.net = net
    return networking


def make(api, who, name):
    api.who.update(who)
    r = api.client.post("/ports", json={"name": name, "network": api.net})
    assert r.status_code == 201, r.text
    return r.json()


def ovn_name(port):
    return port["logical_port_name"]


def addresses(api, port):
    return " ".join(api.lsps[ovn_name(port)]["addresses"])


def rename(api, who, port, name):
    api.who.update(who)
    r = api.client.patch(f"/ports/{port['id']}", json={"name": name})
    assert r.status_code == 200, r.text


def delete(api, who, port, path="/ports"):
    api.who.update(who)
    r = api.client.delete(f"{path}/{port['id']}")
    assert r.status_code == 200, r.text


def test_the_logical_port_is_not_named_by_the_user(api):
    port = make(api, ONE, "web")

    assert port["name"] == "web"
    assert ovn_name(port) == f"port-{port['id']}"
    assert list(api.lsps) == [ovn_name(port)]


def test_two_projects_with_the_same_port_name_have_a_logical_port_each(api):
    mine = make(api, ONE, "web")
    theirs = make(api, TWO, "web")

    assert len(api.lsps) == 2
    assert mine["mac_address"] in addresses(api, mine) and theirs["mac_address"] in addresses(api, theirs)

    delete(api, TWO, theirs)

    assert mine["mac_address"] in addresses(api, mine)


@pytest.mark.parametrize("path", ["/ports", "/internal/ports"])
def test_a_port_renamed_to_another_ports_name_is_deleted_alone(api, path):
    victim = make(api, ONE, "db")
    other = make(api, TWO, "mine")
    rename(api, TWO, other, "db")

    delete(api, TWO, other, path)

    assert list(api.lsps) == [ovn_name(victim)]


def test_a_renamed_port_still_gets_its_address_pairs(api):
    port = make(api, ONE, "vip")
    rename(api, ONE, port, "vip-2")

    r = api.client.patch(f"/ports/{port['id']}", json={"allowed_address_pairs": [{"ip_address": "10.1.0.200"}]})

    assert r.status_code == 200, r.text
    assert "10.1.0.200" in addresses(api, port)


def test_a_trunk_tags_the_logical_port_of_a_renamed_sub_port(api):
    parent, child = make(api, ONE, "parent"), make(api, ONE, "child")
    rename(api, ONE, child, "child-2")
    r = api.client.post("/trunks", json={"name": "t1", "port_id": parent["id"]})
    assert r.status_code == 201, r.text
    trunk, subs = r.json()["id"], {"sub_ports": [{"port_id": child["id"], "segmentation_id": 100}]}

    assert api.client.put(f"/trunks/{trunk}/add_subports", json=subs).status_code == 200
    assert api.lsps[ovn_name(child)]["tag"] == "100"
    assert api.client.put(f"/trunks/{trunk}/remove_subports", json=subs).status_code == 200
    assert api.lsps[ovn_name(child)]["tag"] is None


def test_a_port_made_before_keeps_the_logical_port_it_was_made_with(api):
    port = make(api, ONE, "old")
    with api.SessionLocal() as db:   # as an earlier release stored it, renamed since
        row = db.get(api.models.Port, port["id"])
        row.logical_port_name, row.name = "old", "renamed"
        db.commit()
    api.lsps["old"] = api.lsps.pop(ovn_name(port))

    delete(api, ONE, port)

    assert api.lsps == {}
