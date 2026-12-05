"""Network segments: a flat or VLAN segment is an OVN localnet port on the network's switch."""
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient


@pytest.fixture
def api(networking, monkeypatch):
    from shared.auth_middleware import require_auth

    who = {"project_id": "proj-1", "role": "admin"}
    networking.app.dependency_overrides[require_auth] = lambda: who
    calls = []
    networking.fail_on = None

    def ovn(*args, **kwargs):
        calls.append(list(args))
        if networking.fail_on and networking.fail_on in args:
            raise HTTPException(status_code=502, detail="ovn-nbctl failed")
        return ""

    monkeypatch.setattr(networking.ovn_cli, "ovn", ovn)
    monkeypatch.setattr(networking.events, "_rpc", type("Rpc", (), {"publish_event": lambda *a, **k: None})())
    networking.who, networking.calls = who, calls
    networking.client = TestClient(networking.app)
    assert networking.client.post("/networks", json={"name": "net-1"}).status_code == 201
    calls.clear()
    return networking


def seg(api, **body):
    body = {"network": "net-1", "network_type": "vlan", "physical_network": "physnet1", "segmentation_id": 100, **body}
    return api.client.post("/segments", json=body)


def switch(api):
    """net-1's logical switch, named by its id."""
    return api.client.get("/networks/net-1").json()["ovn_name"]


def lsps(api):
    return [c for c in api.calls if "lsp-add" in c]


def test_a_vlan_segment_makes_a_tagged_localnet_port(api):
    r = seg(api, name="vlan-100")

    assert r.status_code == 201, r.text
    s = r.json()
    assert (s["network_type"], s["physical_network"], s["segmentation_id"], s["name"]) == ("vlan", "physnet1", 100, "vlan-100")
    port = f"{switch(api)}-seg-{s['id'][:8]}"
    assert ["--may-exist", "lsp-add", switch(api), port] in api.calls
    assert ["lsp-set-type", port, "localnet"] in api.calls
    assert ["lsp-set-addresses", port, "unknown"] in api.calls
    assert ["lsp-set-options", port, "network_name=physnet1"] in api.calls
    tag = [c for c in api.calls if c[:3] == ["set", "logical_switch_port", port] and "tag_request=100" in c]
    assert tag and f"external_ids:cloudx-segment={s['id']}" in tag[0]


def test_a_flat_segment_has_no_tag(api):
    s = seg(api, network_type="flat", segmentation_id=None).json()
    assert not [c for c in api.calls if any(a.startswith("tag_request") for a in c)]
    assert ["lsp-set-options", f"{switch(api)}-seg-{s['id'][:8]}", "network_name=physnet1"] in api.calls


def test_a_geneve_segment_is_only_a_record(api):
    r = seg(api, network_type="geneve", physical_network=None, segmentation_id=5000)
    assert r.status_code == 201 and lsps(api) == []


@pytest.mark.parametrize("body", [
    {"segmentation_id": None},                                   # vlan needs an id
    {"segmentation_id": 0}, {"segmentation_id": 4095},           # outside 1-4094
    {"physical_network": None},                                  # vlan needs a physical network
    {"network_type": "flat"},                                    # flat has no id
    {"network_type": "flat", "segmentation_id": None, "physical_network": None},
    {"network_type": "geneve", "segmentation_id": 5, "physical_network": "physnet1"},
    {"network_type": "geneve", "physical_network": None, "segmentation_id": 0},
    {"network_type": "geneve", "physical_network": None, "segmentation_id": 16777216},
])
def test_a_segment_that_does_not_fit_its_type_is_refused(api, body):
    assert seg(api, **body).status_code in (400, 422)
    assert lsps(api) == []


def test_an_unknown_type_is_refused(api):
    assert seg(api, network_type="gre").status_code == 422


def test_the_same_physical_slot_cannot_be_used_twice(api):
    assert seg(api).status_code == 201
    assert seg(api).status_code == 409
    assert seg(api, segmentation_id=101).status_code == 201
    assert seg(api, physical_network="physnet2").status_code == 201


def test_the_slot_is_taken_even_across_networks(api):
    api.client.post("/networks", json={"name": "net-2"})
    assert seg(api).status_code == 201
    assert seg(api, network="net-2").status_code == 409


def test_one_flat_segment_per_physical_network(api):
    assert seg(api, network_type="flat", segmentation_id=None).status_code == 201
    assert seg(api, network_type="flat", segmentation_id=None).status_code == 409


def test_only_an_admin_creates_changes_or_deletes_segments(api):
    s = seg(api).json()
    api.who["role"] = "member"
    assert seg(api, segmentation_id=7).status_code == 403
    assert api.client.put(f"/segments/{s['id']}", json={"name": "x"}).status_code == 403
    assert api.client.delete(f"/segments/{s['id']}").status_code == 403


def test_a_segment_of_an_unknown_network_is_a_404(api):
    assert seg(api, network="nope").status_code == 404
    assert lsps(api) == []


def test_when_ovn_refuses_nothing_is_stored(api):
    api.fail_on = "lsp-set-type"
    assert seg(api).status_code == 502
    api.fail_on = None
    assert api.client.get("/segments").json()["segments"] == []


def test_segments_are_listed_shown_filtered_and_renamed(api):
    api.client.post("/networks", json={"name": "net-2"})
    a = seg(api).json()
    b = seg(api, network="net-2", segmentation_id=200).json()

    assert {x["id"] for x in api.client.get("/segments").json()["segments"]} == {a["id"], b["id"]}
    assert [x["id"] for x in api.client.get("/segments?network=net-2").json()["segments"]] == [b["id"]]
    assert api.client.get(f"/segments/{a['id']}").json()["network_id"] == a["network_id"]
    r = api.client.put(f"/segments/{a['id']}", json={"name": "renamed"})
    assert r.status_code == 200 and r.json()["name"] == "renamed"


def test_deleting_a_segment_removes_its_port(api):
    s = seg(api).json()
    api.calls.clear()

    assert api.client.delete(f"/segments/{s['id']}").status_code == 200

    assert ["--if-exists", "lsp-del", f"{switch(api)}-seg-{s['id'][:8]}"] in api.calls
    assert api.client.get(f"/segments/{s['id']}").status_code == 404


def test_a_network_lists_its_segments(api):
    n = api.client.get("/networks/net-1").json()
    assert n["segments"] is None
    s = seg(api).json()

    shown = api.client.get("/networks/net-1").json()["segments"]
    assert [(x["id"], x["network_type"], x["physical_network"], x["segmentation_id"]) for x in shown] == [(s["id"], "vlan", "physnet1", 100)]


def test_deleting_a_network_removes_its_segments(api):
    s = seg(api).json()
    assert api.client.delete("/networks/net-1").status_code == 200
    assert api.client.get(f"/segments/{s['id']}").status_code == 404
    # and the slot is free again
    assert api.client.post("/networks", json={"name": "net-3"}).status_code == 201
    assert seg(api, network="net-3").status_code == 201


def test_a_member_does_not_see_the_segments_of_a_network(api):
    seg(api)
    api.who["role"] = "member"
    assert api.client.get("/networks/net-1").json()["segments"] is None


def test_a_segment_can_be_shown_renamed_and_deleted_by_its_name(api):
    s = seg(api, name="rack-a").json()

    assert api.client.get("/segments/rack-a").json()["id"] == s["id"]
    assert api.client.patch("/segments/rack-a", json={"name": "rack-b"}).status_code == 200
    r = api.client.delete("/segments/rack-b")

    assert r.status_code == 200, r.text
    assert r.json()["id"] == s["id"]
    assert api.client.get(f"/segments/{s['id']}").status_code == 404


def test_a_segment_name_used_twice_must_be_given_as_an_id(api):
    one = seg(api, name="rack", segmentation_id=101).json()
    seg(api, name="rack", segmentation_id=102)

    assert api.client.delete("/segments/rack").status_code == 409
    assert api.client.get(f"/segments/{one['id']}").status_code == 200
