"""Who may do what: the policy action of every route, the project of a load balancer, names and quotas."""
import re

import pytest
from shared import policy
from tests.networking_peer import OTHER

ADMIN = {"sub": "adm", "project_id": "adm", "role": "admin", "roles": ["admin"], "scope_type": "project"}
DOMAIN = {"sub": "d", "role": "member", "roles": ["member"], "domain_admin": True, "domain_id": "d1", "scope_type": "domain"}


def routes(m):
    for part in (m.main.load_balancers, m.main.certificates, m.main.listeners, m.main.pools):
        for r in part.router.routes:
            for method in r.methods:
                yield method, r.path, r


def test_every_route_has_its_own_action_and_a_rule_closes_it(lbs, monkeypatch, tmp_path):
    seen = {}
    for method, path, r in routes(lbs.m):
        (action,) = [d.call.action for d in r.dependant.dependencies if hasattr(d.call, "action")]
        seen.setdefault(action, []).append((method, path))
    assert set(seen) == {a for a in policy.DEFAULT_RULES if a.startswith("load-balancer:")}
    assert [a for a, r in seen.items() if len(r) > 1] == ["load-balancer:listener:list"]
    rules = tmp_path / "policy.yaml"
    rules.write_text("".join(f'"{a}": "!"\n' for a in seen))
    monkeypatch.setenv("CLOUDX_POLICY_FILE", str(rules))
    policy.reset()
    for action, places in seen.items():
        for method, path in places:
            r = lbs.client.request(method, re.sub(r"\{\w+\}", "x", path), **({"json": {}} if method in ("POST", "PUT") else {}))
            assert (r.status_code, r.json()["detail"]) == (403, f"Policy does not allow {action}"), (method, path)
    policy.reset()


def test_another_project_finds_nothing(lbs):
    lb = lbs.alb()
    ls = lbs.ok("POST", f"/load-balancers/{lb['id']}/listeners", 201, name="l", protocol="HTTP", protocol_port=80)
    pool = lbs.ok("POST", f"/listeners/{ls['id']}/pools", 201, name="p", protocol_port=80, members=[{"address": "10.3.0.9"}])
    pol = lbs.ok("POST", f"/listeners/{ls['id']}/l7policies", 201, name="x", action="REJECT")
    ids = {"load-balancers": lb["id"], "listeners": ls["id"], "pools": pool["id"], "l7policies": pol["id"]}
    lbs.as_({**OTHER, "project_id": "p1"})
    for method, path, _ in routes(lbs.m):
        kind = path.split("/")[1]
        if "{" in path:
            body = {"name": "n", "protocol": "TCP", "protocol_port": 81, "address": "10.3.0.8", "type": "PATH", "value": "/", "action": "REJECT",
                    "container_id": "ctr-1"}
            body = {**body, "type": "TCP"} if "health" in path else body
            r = lbs.client.request(method, re.sub(r"\{\w+\}", ids[kind], path), **({"json": body} if method in ("POST", "PUT") else {}))
            assert r.status_code == (403 if path.endswith("/failover") else 404), (method, path, r.status_code, r.text)   # that one is for admins
    assert lbs.ok("GET", "/load-balancers") == {"load_balancers": []}
    assert lbs.ok("GET", "/listeners") == {"listeners": []} and lbs.ok("GET", "/pools") == {"pools": []}
    lbs.as_(ADMIN)
    assert len(lbs.ok("GET", "/pools")["pools"]) == 1 and lbs.ok("GET", f"/pools/{pool['id']}")["id"] == pool["id"]


def test_names(lbs):
    one, two = lbs.nlb("web"), lbs.nlb("api")
    assert lbs.ok("GET", "/load-balancers/web")["id"] == one["id"]
    assert [x["id"] for x in lbs.ok("GET", "/load-balancers?name=api")["load_balancers"]] == [two["id"]]
    for lb in ("web", "api"):
        lbs.ok("POST", f"/load-balancers/{lb}/listeners", 201, name="http", protocol="TCP", protocol_port=80)
    assert len(lbs.ok("GET", "/listeners?name=http")["listeners"]) == 2
    (ls,) = lbs.ok("GET", "/listeners?name=http&load_balancer=api")["listeners"]
    assert ls["load_balancer_id"] == two["id"]
    p = lbs.ok("POST", f"/listeners/{ls['id']}/pools", 201, name="p", protocol_port=80)
    for query, want in (("load_balancer=api", 1), ("load_balancer=web", 0), (f"listener={ls['id']}", 1), ("name=p", 1), ("name=q", 0)):
        assert len(lbs.ok("GET", f"/pools?{query}")["pools"]) == want, query
    assert p["protocol_port"] == 80
    lbs.nlb("web")
    lbs.ok("GET", "/load-balancers/web", 409)
    lbs.as_(ADMIN)
    lbs.ok("GET", "/load-balancers/api")


def test_a_token_without_a_project_makes_none(lbs):
    lbs.as_(DOMAIN)
    assert lbs.client.post("/load-balancers", json={"name": "a", "lb_type": "NLB", "vip_network_id": "net-p2"}).status_code in (400, 403)


@pytest.mark.parametrize("limits, detail", [({"max_load_balancers": 1}, "Quota exceeded: max_load_balancers (1) reached"),
                                            ({"max_load_balancers": 9, "domain": {"domain_id": "d", "project_ids": ["p1", "p2"], "caps": {"max_load_balancers": 1}}},
                                             "Domain quota exceeded: max_load_balancers (1) reached")])
def test_quota(lbs, limits, detail):
    lbs.limits.update(limits)
    lb = lbs.nlb()
    r = lbs.client.post("/load-balancers", json={"name": "b", "lb_type": "NLB", "vip_network_id": "net-p2"})
    assert (r.status_code, r.json()["detail"]) == (413, detail)
    lbs.ok("DELETE", f"/load-balancers/{lb['id']}")
    lbs.nlb()


def test_room_in_a_load_balancer(lbs, monkeypatch):
    for limit in ("LISTENERS", "POOLS", "MEMBERS"):
        monkeypatch.setattr(lbs.m.quota, limit, 1)
    lb = lbs.nlb()
    ls = lbs.ok("POST", f"/load-balancers/{lb['id']}/listeners", 201, name="l", protocol="TCP", protocol_port=80)
    lbs.ok("POST", f"/load-balancers/{lb['id']}/listeners", 413, name="m", protocol="TCP", protocol_port=81)
    lbs.ok("POST", f"/listeners/{ls['id']}/pools", 413, name="p", protocol_port=80, members=[{"address": "10.3.0.8"}, {"address": "10.3.0.9"}])
    p = lbs.ok("POST", f"/listeners/{ls['id']}/pools", 201, name="p", protocol_port=80, members=[{"address": "10.3.0.8"}])
    lbs.ok("POST", f"/listeners/{ls['id']}/pools", 413, name="q", protocol_port=80)
    lbs.ok("POST", f"/pools/{p['id']}/members", 413, address="10.3.0.9")
