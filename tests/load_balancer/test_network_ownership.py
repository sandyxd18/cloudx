"""A load balancer's VIP port and floating IP are allocated by networking as the caller; a refusal is networking's own 404."""
import pytest
from shared.internal import on_behalf_headers
from tests.networking_peer import INTERNAL, OTHER, net_floating_ips, net_ports

from .test_nlb import pool

TOKEN = "s3cret"


@pytest.fixture
def env(lbs):
    return lbs


def create(env, network="net-p2", **over):
    return env.client.post("/load-balancers", json={"name": "web", "lb_type": "NLB", "vip_network_id": network, **over})


def rows(env):
    with env.m.SessionLocal() as db:
        return db.query(env.m.LoadBalancer).count()


def assert_nothing_left(env):
    assert rows(env) == 0
    assert net_ports(env.net) == {}


def test_a_private_network_of_another_project_is_not_found(env):
    env.as_(OTHER)

    r = create(env, network="net-p1")

    assert r.status_code == 404 and r.json() == {"detail": "network not found"}
    assert_nothing_left(env)


def test_a_subnet_of_another_project_is_not_found(env):
    env.as_(OTHER)

    r = create(env, network="net-p2", vip_subnet_id="sub-net-p1")

    assert r.status_code == 404, r.text
    assert_nothing_left(env)


@pytest.mark.parametrize("network", ["net-p2", "net-shared", "net-ext"], ids=["own", "shared", "external"])
def test_own_shared_and_external_networks_work_and_the_vip_port_belongs_to_the_caller(env, network):
    env.as_(OTHER)

    r = create(env, network=network, vip_subnet_id=f"sub-{network}")

    assert r.status_code == 201, r.text
    assert [p.project_id for p in net_ports(env.net).values()] == ["p2"]
    assert rows(env) == 1


def test_an_internal_caller_allocates_on_any_network_without_an_identity(env):
    env.as_(INTERNAL)

    r = create(env, network="net-p1", floating_network="net-ext")

    assert r.status_code == 201, r.text
    assert env.seen["calls"]
    for _, _, headers in env.seen["calls"]:
        assert "X-Caller-Claims" not in headers and headers["X-Internal-Token"] == TOKEN


def test_networking_is_asked_as_the_caller_for_the_port_and_the_floating_ip_only(env):
    env.as_(OTHER)

    assert create(env, network="net-p2", floating_network="net-ext").status_code == 201

    claims = on_behalf_headers(OTHER)["X-Caller-Claims"]
    as_caller = [(m, u) for m, u, h in env.seen["calls"] if h.get("X-Caller-Claims") == claims]
    assert sorted(as_caller) == [("POST", "/floating-ips"), ("POST", "/ports")]
    for method, url, headers in env.seen["calls"]:
        if (method, url) not in as_caller:
            assert "X-Caller-Claims" not in headers, url


def test_the_vip_is_bound_by_the_name_of_its_logical_port(env):
    with env.net.db.SessionLocal() as db:   # a network made by this release: its switch is named by its id
        db.get(env.net.models.Network, "net-p2")._ovn_name = "net-ovn-p2"
        db.commit()
    env.as_(OTHER)

    r = create(env, network="net-p2")

    assert r.status_code == 201, r.text
    (port,) = net_ports(env.net).values()
    with env.m.SessionLocal() as db:
        lb = db.get(env.m.LoadBalancer, r.json()["id"])
        assert lb.vip_port_name == port.logical_port_name != port.name
        assert lb.vip_switch == "net-ovn-p2"


def test_the_floating_ip_belongs_to_the_callers_project(env):
    env.as_(OTHER)

    r = create(env, network="net-p2", floating_network="net-ext")

    assert r.status_code == 201, r.text
    assert net_floating_ips(env.net) == 1
    with env.net.db.SessionLocal() as db:
        assert [f.project_id for f in db.query(env.net.models.FloatingIP)] == ["p2"]


def test_a_floating_network_of_another_project_is_refused_and_nothing_stays(env):
    env.as_(OTHER)

    r = create(env, network="net-p2", floating_network="net-p1")

    assert r.status_code == 404 and r.json() == {"detail": "network not found"}
    assert net_floating_ips(env.net) == 0
    assert_nothing_left(env)
    assert env.events == []


def test_a_caller_identity_that_does_not_fit_is_a_400(env):
    env.as_({**OTHER, "username": "x" * 3000})

    r = create(env, network="net-p2")

    assert r.status_code == 400 and r.json() == {"detail": "caller identity cannot be sent to a peer service"}
    assert_nothing_left(env)


def test_a_scaling_group_sees_how_the_members_of_its_pool_are(lbs):
    """orchestration-api asks on behalf of the project, without a token of a user, and sees no pool of another project."""
    from shared.auth_middleware import require_auth
    _, p = pool(lbs, lbs.nlb())
    lbs.m.app.dependency_overrides.pop(require_auth)
    ask = lambda project: lbs.client.get(f"/pools/{p['id']}", headers=on_behalf_headers({"sub": "u", "role": "member", "project_id": project}))   # noqa: E731
    assert ask("p2").json()["members"][0]["operating_status"] == "ONLINE" and ask("p1").status_code == 404
    assert lbs.client.get(f"/pools/{p['id']}").status_code == 401
