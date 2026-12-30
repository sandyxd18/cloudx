"""A port whose security groups cannot be set in OVN is not left behind: the caller got an error and no id to delete it by."""
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from shared.auth_middleware import require_auth


@pytest.fixture
def api(networking, monkeypatch):
    networking.app.dependency_overrides[require_auth] = lambda: {"project_id": "proj-a", "role": "member"}
    networking.calls, networking.down = [], lambda args: False

    def ovn(*args, check=True, **kwargs):
        networking.calls.append(args)
        if networking.down(args):
            if check:
                raise HTTPException(status_code=502, detail={"message": "ovn-nbctl failed"})
            return ""
        if "find" in args and "QoS" in args:
            return "_uuid : row-1" if any("create" in a and "QoS" in a for a in networking.calls) else ""
        return "_uuid : lsp-1" if "find" in args and "Logical_Switch_Port" in args else ""

    monkeypatch.setattr(networking.ovn_cli, "ovn", ovn)
    monkeypatch.setattr(networking.events, "_rpc", type("Rpc", (), {"publish_event": lambda *a, **k: None})())
    m = networking.models
    with networking.db.SessionLocal() as db:
        db.add_all([
            m.Network(id="n-a", name="net-a", project_id="proj-a"),
            m.Subnet(id="s-a", name="sub-a", network_id="n-a", cidr="10.1.0.0/24", gateway="10.1.0.1", ip_version=4),
            m.SecurityGroup(id="sg-a", name="group-a", project_id="proj-a"),
        ])
        db.commit()
    networking.client = TestClient(networking.app)
    return networking


@pytest.mark.parametrize("fails", ["acl-del", "lsp-set-addresses", "Logical_Switch_Port", "ports{>=}lsp-1", "ports"],
                         ids=["after it was stored", "before it was stored", "looking for it in OVN", "looking for its groups in OVN", "while it was put in its group"])
def test_a_port_that_failed_leaves_nothing(api, fails):
    api.down = lambda args: fails in args

    r = api.client.post("/ports", json={"name": "p1", "network": "net-a", "security_group_ids": ["sg-a"]})

    assert r.status_code == 502
    assert api.client.get("/ports").json() == {"items": []}
    assert [a for a in api.calls if "lsp-del" in a], "the port stays in OVN"
    api.down = lambda args: False
    assert api.client.delete("/security-groups/sg-a").status_code == 200
    assert api.client.post("/ports", json={"name": "p1", "network": "net-a"}).status_code in (201, 400, 404)


@pytest.mark.parametrize("fails", ["acl-del", "qos_rules"], ids=["after it was stored", "while its limit was set"])
def test_the_limit_of_a_port_that_failed_goes_too(api, fails):
    api.down = lambda args: fails in args and "remove" not in args

    r = api.client.post("/ports", json={"name": "p1", "network": "net-a", "security_group_ids": ["sg-a"], "qos_max_kbps": 1000})

    assert r.status_code == 502
    assert api.client.get("/ports").json() == {"items": []}
    assert [a for a in api.calls if "remove" in a and "row-1" in a], "the limit stays in OVN"
