"""A server with a port that is there already: it gets the port as it is, and the port stays when the server goes.

compute and networking are tested together, see test_network_ownership.py."""
import pytest

from tests.compute.test_network_ownership import INTERNAL, OTHER, TOKEN, add_server, create, env, extra_ports  # noqa: F401


@pytest.fixture
def api(env):  # noqa: F811
    env.as_(OTHER)
    env.post = lambda **k: env.client.post("/servers", json={"name": "vm", "boot_volume": "vol1", "flavor": "small", **k})
    return env


def port(e, ref="port-free"):
    with e.net.db.SessionLocal() as db:
        p = db.get(e.net.models.Port, ref)
        return p and (p.device_id, p.device_owner, p.keep)


def server(e, sid):
    with e.svc.SessionLocal() as db:
        return db.get(e.svc.Server, sid)


def internal(e, method, path, **k):
    return e.net_client.request(method, path, headers={"X-Internal-Token": TOKEN}, **k)


def test_the_first_interface_is_the_port(api):
    r = api.post(networks=[{"port": "p2-free"}, "net-p2b"])
    assert r.status_code == 201, r.text
    s = server(api, r.json()["id"])
    assert (s.port_id, s.network_id, s.mac_address) == ("port-free", "net-p2", "02:00:00:00:00:02") and s.extra_port_ids and "port-free" not in s.extra_port_ids
    assert port(api) == (s.id, "compute:instance", True) and port(api, s.extra_port_ids) == (s.id, "compute:instance", False)


def test_the_network_comes_first_when_both_are_given(api):
    r = api.post(network="net-p2b", networks=[{"port": "port-free"}, {"network": "net-p2"}])
    s = server(api, r.json()["id"])
    assert s.network_id == "net-p2b" and s.extra_port_ids.split(",")[0] == "port-free" and len(s.extra_port_ids.split(",")) == 2


@pytest.mark.parametrize("body, status, says", [
    ({}, 422, "needs a network or a port"),
    ({"networks": [{"port": "port-free", "network": "net-p2"}]}, 422, "a network or a port"),
    ({"networks": [{"port": "port-free"}], "max_count": 2}, 422, "for one server"),
    ({"networks": [{"port": "port-free"}, {"port": "p2-free"}]}, 400, "named twice"),
    ({"networks": [{"port": "port-used"}]}, 409, "in use"),
    ({"networks": [{"port": "port-p1"}]}, 404, "not found"),
])
def test_what_is_refused(api, body, status, says):
    r = api.post(**body)
    assert r.status_code == status and says in r.text
    assert port(api) == (None, None, False)


def test_an_administrator_does_not_mix_projects(api):
    api.as_({**INTERNAL, "project_id": "p2", "sub": "root"})
    r = api.post(networks=[{"port": "port-p1"}])
    assert r.status_code == 409 and "another project" in r.text


def test_a_port_that_an_old_release_added_is_in_use(api):
    add_server(api)
    with api.svc.SessionLocal() as db:
        db.get(api.svc.Server, "srv1").extra_port_ids = "x,port-free"
        db.commit()
    assert api.post(networks=[{"port": "port-free"}]).status_code == 409


def test_a_server_that_cannot_be_made_lets_go_of_it(api, monkeypatch):
    from services.compute.app.routers import servers  # noqa: F401
    r = api.post(networks=[{"port": "port-free"}, "net-p2b"], security_groups=["sg-p1"])   # not theirs: the second interface fails
    assert r.status_code == 404 and port(api) == (None, None, False)


def test_one_server_only(api):
    bind = lambda who, **k: internal(api, "PUT", "/internal/ports/port-free/binding", json={"device_id": who, "project_id": "p2", **k})  # noqa: E731
    assert bind("a").status_code == 200 and bind("a").status_code == 200 and bind("b").status_code == 409
    assert bind("a", project_id="p1").status_code == 409


def test_the_port_stays_when_the_server_goes(api):
    internal(api, "PUT", "/internal/ports/port-free/binding", json={"device_id": "a"})
    assert internal(api, "DELETE", "/internal/ports/port-free?device_id=old").json()["status"] == "unchanged" and port(api)[0] == "a"
    assert internal(api, "DELETE", "/internal/ports/port-free?device_id=a").json()["status"] == "released" and port(api) == (None, None, False)
    assert internal(api, "DELETE", "/internal/ports/port-free?device_id=a").json()["status"] == "unchanged" and port(api) == (None, None, False)   # asked twice


def test_one_made_for_the_server_goes(api):
    assert internal(api, "DELETE", "/internal/ports/port-used?device_id=other-server").json()["status"] == "deleted" and port(api, "port-used") is None


def test_a_detached_port_is_free(api):
    assert internal(api, "DELETE", "/internal/ports/port-used/binding?device_id=x").json()["status"] == "unchanged"
    assert internal(api, "DELETE", "/internal/ports/port-used/binding?device_id=other-server").json()["status"] == "released"
    assert port(api, "port-used") == (None, None, False)


@pytest.mark.parametrize("owner", ["network:router_interface", "cloudx:container"])
def test_a_port_of_a_service_is_no_servers(api, owner):
    with api.net.db.SessionLocal() as db:
        db.get(api.net.models.Port, "port-free").device_owner = owner
        db.commit()
    assert internal(api, "PUT", "/internal/ports/port-free/binding", json={"device_id": "a"}).status_code == 409


def test_a_subport_is_no_servers(api):
    m = api.net.models
    with api.net.db.SessionLocal() as db:
        db.add(m.Trunk(id="t", name="t", port_id="port-mine", project_id="p2"))
        db.flush()
        db.add(m.TrunkSubPort(trunk_id="t", port_id="port-free", segmentation_id=5))
        db.commit()
    r = internal(api, "PUT", "/internal/ports/port-free/binding", json={"device_id": "a"})
    assert r.status_code == 409 and "trunk" in r.text


def test_the_floating_ip_knows_the_server(api):
    m = api.net.models
    with api.net.db.SessionLocal() as db:
        db.add(m.FloatingIP(id="f", name="f", floating_ip="203.0.113.9", port_id="port-free", fixed_port_id="port-free", project_id="p2"))
        db.commit()

    def sid():
        with api.net.db.SessionLocal() as db:
            f = db.get(m.FloatingIP, "f")
            return f.server_id, f.port_id
    internal(api, "PUT", "/internal/ports/port-free/binding", json={"device_id": "a"})
    assert sid() == ("a", "port-free")
    internal(api, "DELETE", "/internal/ports/port-free?device_id=a")
    assert sid() == (None, "port-free")


@pytest.mark.parametrize("keep", [True, False])
def test_a_port_added_later(api, keep):
    add_server(api)
    r = api.client.post("/servers/srv1/ports", json={"port": "port-free", **({} if keep else {"keep": False})})
    assert r.status_code == 200 and extra_ports(api) == "port-free" and port(api) == ("srv1", "compute:instance", keep)


def test_these_routes_are_for_services(api):
    for method, path in (("PUT", "/internal/ports/port-free/binding"), ("DELETE", "/internal/ports/port-free/binding?device_id=a")):
        assert api.net_client.request(method, path, json={"device_id": "a"}).status_code in (401, 403)
