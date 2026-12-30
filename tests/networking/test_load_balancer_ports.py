"""The VIP ports of load balancers: the leg of a small router (NLB), or a port whose security group follows its listeners (ALB)."""
import json

import pytest
from fastapi.testclient import TestClient
from shared.auth_middleware import require_auth
from tests.networking_peer import networking_peer

TOKEN = {"X-Internal-Token": "s3cret"}
ON_BEHALF = TOKEN | {"X-Caller-Claims": json.dumps({"sub": "u", "username": "u", "project_id": "p2", "role": "member", "roles": ["member"], "scope_type": "project"})}
P2 = {"sub": "u", "project_id": "p2", "role": "member", "roles": ["member"], "scope_type": "project"}


@pytest.fixture
def net(monkeypatch, tmp_path):
    monkeypatch.setenv("INTERNAL_TOKEN", "s3cret")
    monkeypatch.setenv("ANTI_SPOOFING", "enforce")
    n, _ = networking_peer(monkeypatch, tmp_path)
    n.calls = []
    monkeypatch.setattr(n.ovn_cli, "ovn", lambda *a, **k: n.calls.append(a) or ("_uuid : u-1" if "Logical_Switch_Port" in a else a[-1].removeprefix("name=") if a[-1].startswith("name=") else ""))
    n.app.dependency_overrides[require_auth] = lambda: dict(P2)
    n.api = TestClient(n.app, raise_server_exceptions=False)
    r = n.api.post("/ports", json={"name": "vip", "network": "net-p2", "device_owner": "cloudx:loadbalancer"}, headers=ON_BEHALF)
    assert r.status_code == 201, r.text
    n.port = r.json()
    n.calls.clear()
    return n


def put(net, what, body=None, headers=TOKEN):
    return net.api.put(f"/internal/ports/{net.port['id']}/{what}", json=body or {}, headers=headers)


def groups(net):
    return [g for g in net.api.get("/security-groups").json()["items"] if g["name"].startswith("lb-")]


def rules(net):
    gid = groups(net)[0]["id"]
    return sorted((r["protocol"], r["port_range_min"], r["remote_ip_prefix"]) for r in net.api.get(f"/security-groups/{gid}").json()["security_group_rules"])


def text(net):
    return [" ".join(c) for c in net.calls]


WEB = {"protocol": "tcp", "port": 80, "remote_ip_prefix": "0.0.0.0/0"}


@pytest.mark.parametrize("what", ["router-leg", "ingress"])
def test_only_services_reach_these_routes(net, what):
    assert put(net, what, {"rules": []}, headers={}).status_code in (401, 403)


def test_the_port_becomes_the_leg_of_a_router_of_its_own(net):
    r = put(net, "router-leg")
    assert r.status_code == 200, r.text
    (made,) = [c for c in text(net) if "lr-add" in c]
    lr, lsp, ip, mac = f"lb-{net.port['id']}", net.port["logical_port_name"], net.port["fixed_ip"], net.port["mac_address"]
    for part in (f"lr-add {lr}", f"lrp-add {lr} {lr}-leg {mac} {ip}/24", f"lsp-set-type {lsp} router", f"lsp-set-addresses {lsp} router", f"options:router-port={lr}-leg"):
        assert part in made
    port = net.api.get(f"/ports/{net.port['id']}").json()
    assert port["port_security_enabled"] is False and not port["security_group_ids"]
    net.calls.clear()
    assert put(net, "router-leg").status_code == 200   # again: the same


def test_nothing_sets_the_addresses_of_a_leg_again(net):
    put(net, "router-leg")
    net.calls.clear()
    pid = net.port["id"]
    assert net.api.put(f"/ports/{pid}", json={"allowed_address_pairs": [{"ip_address": "10.3.0.77"}]}).status_code == 409
    assert net.api.post(f"/ports/{pid}/security/enable").status_code == 409
    assert net.api.post(f"/ports/{pid}/security-groups", json={"security_group_ids": ["sg-p2"]}).status_code == 409
    with net.db.SessionLocal() as db:
        port = db.get(net.models.Port, pid)
        assert not net.port_security.managed(port)
    assert not any("lsp-set" in c for c in text(net))


def test_the_router_goes_with_the_port(net):
    put(net, "router-leg")
    net.calls.clear()
    assert net.api.delete(f"/ports/{net.port['id']}", headers=TOKEN).status_code == 200
    assert any(f"lr-del lb-{net.port['id']}" in c for c in text(net))


def test_a_port_of_something_else_is_no_leg(net):
    other = net.api.post("/ports", json={"name": "srv", "network": "net-p2", "device_owner": "compute:instance"}).json()
    for what in ("router-leg", "ingress"):
        assert net.api.put(f"/internal/ports/{other['id']}/{what}", json={"rules": []}, headers=TOKEN).status_code == 409


def test_the_group_opens_what_the_listeners_need_and_nothing_else(net):
    r = put(net, "ingress", {"rules": [WEB, {**WEB, "port": 443, "remote_ip_prefix": "10.0.0.0/8"}, WEB]})
    assert r.status_code == 200, r.text
    assert rules(net) == [("tcp", 80, "0.0.0.0/0"), ("tcp", 443, "10.0.0.0/8")]
    port = net.api.get(f"/ports/{net.port['id']}").json()
    assert port["security_group_ids"] == [groups(net)[0]["id"]]   # the default group is gone: it opens SSH
    (acls,) = [c for c in text(net) if "acl-add" in c]          # old rules out and new ones in: one transaction
    assert acls.index("acl-del") < acls.index("acl-add") and "tcp.dst == 443 && ip4.src == 10.0.0.0/8" in acls and "1001" in acls


def test_a_change_replaces_the_rules_and_no_change_does_nothing(net):
    put(net, "ingress", {"rules": [WEB]})
    net.calls.clear()
    put(net, "ingress", {"rules": [WEB]})
    assert not any("acl" in c for c in text(net))
    put(net, "ingress", {"rules": [{**WEB, "port": 81}]})
    assert rules(net) == [("tcp", 81, "0.0.0.0/0")] and len(groups(net)) == 1
    put(net, "ingress", {"rules": []})
    assert rules(net) == []


def test_a_group_that_the_user_added_stays(net):
    put(net, "ingress", {"rules": [WEB]})
    mine = groups(net)[0]["id"]
    assert net.api.post(f"/ports/{net.port['id']}/security-groups", json={"security_group_ids": [mine, "sg-p2"]}).status_code == 200
    put(net, "ingress", {"rules": [{**WEB, "port": 81}]})
    assert set(net.api.get(f"/ports/{net.port['id']}").json()["security_group_ids"]) == {mine, "sg-p2"}


def test_the_group_is_changed_by_the_load_balancer_only_and_does_not_count(net, monkeypatch):
    put(net, "ingress", {"rules": [WEB]})
    g = groups(net)[0]
    assert g["managed_by"] == "load-balancer"
    rule = net.api.get(f"/security-groups/{g['id']}/rules").json()["items"][0]["id"]
    assert net.api.post(f"/security-groups/{g['id']}/rules", json={"direction": "ingress", "protocol": "tcp", "port_min": 22}).status_code == 409
    assert net.api.post(f"/security-groups/{g['id']}/apply-preset", json={"preset": "ssh"}).status_code == 409
    assert net.api.delete(f"/security-group-rules/{rule}").status_code == 409
    assert net.api.delete(f"/security-groups/{g['id']}").status_code == 409

    class Quota:
        def raise_for_status(self): pass
        def json(self): return {"max_security_groups": 2}   # sg-p2 is one
    monkeypatch.setattr(net.quota.requests, "get", lambda *a, **k: Quota())
    assert net.api.post("/security-groups", json={"name": "mine"}).status_code == 201
    assert net.api.post("/security-groups", json={"name": "too-many"}).status_code == 413


def test_the_group_goes_with_the_port(net):
    put(net, "ingress", {"rules": [WEB]})
    net.calls.clear()
    assert net.api.delete(f"/ports/{net.port['id']}", headers=TOKEN).status_code == 200
    assert groups(net) == [] and any("Port_Group" in c or "pg-del" in c for c in text(net))


def test_only_one_node_answers_for_the_address(net):
    assert put(net, "chassis", {"chassis": "c-1"}).status_code == 200
    assert put(net, "chassis", {"chassis": None}).status_code == 200
    lsp = net.port["logical_port_name"]
    assert text(net) == [f'set Logical_Switch_Port {lsp} options:requested-chassis="c-1"', f"--if-exists remove Logical_Switch_Port {lsp} options requested-chassis"]
    assert put(net, "chassis", {"chassis": 'x" options:y=z'}).status_code == 422
    assert put(net, "chassis", {"chassis": "c-1"}, headers={}).status_code in (401, 403)


@pytest.mark.parametrize("bad", [{"protocol": "icmp"}, {"port": 0}, {"remote_ip_prefix": "10.0.0.0/8 || 1"}, {"remote_ip_prefix": "nope"}])
def test_a_rule_that_is_no_rule_is_refused(net, bad):
    assert put(net, "ingress", {"rules": [{**WEB, **bad}]}).status_code == 422


def test_a_user_cannot_claim_a_leg(net):
    """Anti-spoofing leaves a leg alone."""
    assert net.api.post("/ports", json={"name": "x", "network": "net-p2", "device_owner": "cloudx:loadbalancer:l4"}).status_code == 403


@pytest.mark.parametrize("owner", ["cloudx:loadbalancer", "cloudx:container", "cloudx:fileshare"])
def test_the_port_of_a_service_is_made_and_deleted_by_the_service(net, owner):
    """Its user deleted the address of a load balancer, which then could not work again."""
    port = {"name": "x", "network": "net-p2", "device_owner": owner}
    assert net.api.post("/ports", json=port).status_code == 403
    made = net.api.post("/ports", json=port, headers=ON_BEHALF).json()["id"]
    r = net.api.delete(f"/ports/{made}")
    assert r.status_code == 409 and "service" in r.json()["detail"]
    assert net.api.delete(f"/ports/{made}", headers=TOKEN).status_code == 200


def test_an_admin_deletes_what_a_service_left(net):
    net.app.dependency_overrides[require_auth] = lambda: {**P2, "role": "admin", "roles": ["admin"]}
    assert net.api.delete(f"/ports/{net.port['id']}").status_code == 200


def test_the_migration_twice(tmp_path):
    import importlib.util
    from pathlib import Path

    import sqlalchemy as sa
    from alembic.operations import Operations
    from alembic.runtime.migration import MigrationContext
    path = Path(__file__).resolve().parents[2] / "services/networking/migrations/versions/networking_0015_managed_groups.py"
    spec = importlib.util.spec_from_file_location("networking_0015", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    engine = sa.create_engine(f"sqlite:///{tmp_path}/x")
    with engine.begin() as conn:
        conn.execute(sa.text("create table networking_security_groups (id varchar primary key)"))
        conn.execute(sa.text("insert into networking_security_groups values ('g')"))
        for _ in range(2):
            with Operations.context(MigrationContext.configure(conn)):
                module.upgrade()
        assert conn.execute(sa.text("select id, managed_by from networking_security_groups")).all() == [("g", None)]
