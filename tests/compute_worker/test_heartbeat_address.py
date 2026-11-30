"""The heartbeat carries the node's address: ha-api needs it to fence the node at the NFS server."""
import pytest


@pytest.fixture
def hb(monkeypatch):
    pytest.importorskip("fastapi")
    from services.compute_worker.app import iscsi, main

    posts = []
    monkeypatch.setenv("HA_API_URL", "http://ha-one:8020")
    monkeypatch.delenv("COMPUTE_NFS_ADDRESS", raising=False)
    monkeypatch.setattr(iscsi, "initiator_iqn", lambda: "iqn.me")
    monkeypatch.setattr(main.requests, "post", lambda url, **kw: posts.append(kw["json"]))
    return main, posts


class _Udp:
    """A UDP socket that 'connects' (no packet is sent) and reports the local address of the route."""
    def __init__(self, *a, **k):
        pass

    def connect(self, addr):
        self.peer = addr

    def getsockname(self):
        return ("10.0.0.5", 4242)

    def close(self):
        pass


def test_heartbeat_sends_the_configured_address(hb, monkeypatch):
    main, posts = hb
    monkeypatch.setenv("COMPUTE_NFS_ADDRESS", "172.20.0.178")

    main.send_heartbeat()

    assert posts == [{"initiator_iqn": "iqn.me", "address": "172.20.0.178"}]


def test_heartbeat_sends_the_local_address_of_the_route_to_ha_api_by_default(hb, monkeypatch):
    main, posts = hb
    monkeypatch.setattr(main.socket, "socket", _Udp)

    main.send_heartbeat()

    assert posts == [{"initiator_iqn": "iqn.me", "address": "10.0.0.5"}]


def test_heartbeat_has_no_address_key_when_unknown(hb, monkeypatch):
    main, posts = hb

    def no_route(*a, **k):
        raise OSError("unreachable")
    monkeypatch.setattr(main.socket, "socket", no_route)

    main.send_heartbeat()

    assert posts == [{"initiator_iqn": "iqn.me"}]
