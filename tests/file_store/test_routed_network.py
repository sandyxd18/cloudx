"""A share network on a routed network takes its address from the segment the file store node reaches."""
import importlib

import pytest
from fastapi.testclient import TestClient
from shared.auth_middleware import require_auth, require_internal
from tests.networking_peer import OTHER, make_routed, net_ports, networking_peer


@pytest.fixture
def env(monkeypatch, tmp_path):
    def start(host):
        monkeypatch.setenv("INTERNAL_TOKEN", "s3cret")
        net, _ = networking_peer(monkeypatch, tmp_path)
        make_routed(net, monkeypatch)
        monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'fs.sqlite'}")
        monkeypatch.setenv("FILE_STORE_HOST", host)
        import services.file_store.app.main as m
        m = importlib.reload(m)
        m.Base.metadata.create_all(bind=m.engine)
        m.app.dependency_overrides[require_auth] = lambda: dict(OTHER)
        m.app.dependency_overrides[require_internal] = lambda: None
        return type("Env", (), {"m": m, "net": net, "client": TestClient(m.app)})
    return start


def create(env, **over):
    return env.client.post("/share-networks", json={"name": "sn", "network_id": "p2-net", **over})


@pytest.mark.parametrize("host,prefix", [("node1", "10.3.0."), ("node2.lab", "10.9.0.")])
def test_the_address_is_from_the_segment_of_the_file_store_node(env, host, prefix):
    e = env(host)

    r = create(e)

    assert r.status_code == 201, r.text
    assert r.json()["ip"].startswith(prefix)


def test_a_subnet_of_another_segment_is_refused_with_networkings_reason(env):
    e = env("node1")

    r = create(e, subnet_id="sub-net-p2-b")

    assert r.status_code == 409 and "node1" in r.json()["detail"]
    assert net_ports(e.net) == {}


def test_a_file_store_node_that_reaches_no_segment_is_refused(env):
    e = env("node3")

    r = create(e)

    assert r.status_code == 409 and "does not reach" in r.json()["detail"]
    assert net_ports(e.net) == {}
