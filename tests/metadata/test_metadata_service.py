import pytest


def test_metadata_service_lookup_by_instance_id(monkeypatch):
    from services.metadata.app import metadata_service

    captured = {}

    def fake_compute_get(path, params=None):
        captured["path"] = path
        captured["params"] = params
        return {
            "uuid": "server-id",
            "hostname": "vm1",
            "name": "vm1",
            "public_keys": {"mykey": "ssh-rsa AAAATEST"},
            "user_data": "#cloud-config\n",
        }

    class FakeRequest:
        headers = {}

    monkeypatch.setattr(metadata_service, "compute_get", fake_compute_get)
    metadata = metadata_service.lookup_metadata(FakeRequest(), instance_id="server-id")
    assert metadata["uuid"] == "server-id"
    assert captured["path"] == "/servers/metadata-lookup"
    assert captured["params"] == {"instance_id": "server-id"}
    assert metadata_service.public_keys_index(metadata) == "0=mykey\n"
    assert metadata_service.first_public_key(metadata) == "ssh-rsa AAAATEST\n"
    assert metadata_service.default_user_data({}) == "#cloud-config\npackage_update: false\n"

def test_metadata_service_network_data_format():
    from services.metadata.app import metadata_service

    payload = metadata_service.network_data_json({
        "port_id": "port-id",
        "fixed_ip": "10.10.0.5",
        "mac_address": "02:00:00:00:00:05",
        "network_id": "network-id",
        "network": {"cidr": "10.10.0.0/24", "gateway_ip": "10.10.0.1", "dns_nameservers": ["1.1.1.1"]},
    })
    assert payload["links"][0]["id"] == "tapport-id"
    assert payload["networks"][0]["netmask"] == "255.255.255.0"
    assert payload["networks"][0]["routes"][0]["gateway"] == "10.10.0.1"
    assert payload["services"] == [{"type": "dns", "address": "1.1.1.1"}]


def test_network_data_for_an_ipv6_only_port_has_no_ipv4_entry():
    from services.metadata.app import metadata_service

    payload = metadata_service.network_data_json({
        "port_id": "port-id",
        "fixed_ip": "fd42:7:7::2",           # the server record shows the IPv6 address when there is no IPv4 one
        "mac_address": "02:00:00:00:00:05",
        "network": {"ipv6_address": "fd42:7:7::2", "ipv6_cidr": "fd42:7:7::/64", "ipv6_gateway_ip": "fd42:7:7::1"},
    })
    assert [n["type"] for n in payload["networks"]] == ["ipv6"]
    net = payload["networks"][0]
    assert (net["ip_address"], net["netmask"]) == ("fd42:7:7::2", "ffff:ffff:ffff:ffff::")
    assert net["routes"] == [{"network": "::", "netmask": "::", "gateway": "fd42:7:7::1"}]


def test_network_data_for_a_dual_stack_port_lists_both_on_one_link():
    from services.metadata.app import metadata_service

    payload = metadata_service.network_data_json({
        "port_id": "port-id",
        "fixed_ip": "10.10.0.5",
        "mac_address": "02:00:00:00:00:05",
        "network": {"cidr": "10.10.0.0/24", "gateway_ip": "10.10.0.1", "ipv6_address": "fd42:7:7::2", "ipv6_cidr": "fd42:7:7::/64"},
    })
    assert [(n["type"], n["ip_address"]) for n in payload["networks"]] == [("ipv4", "10.10.0.5"), ("ipv6", "fd42:7:7::2")]
    assert len(payload["links"]) == 1 and {n["link"] for n in payload["networks"]} == {payload["links"][0]["id"]}


def test_local_ipv4_is_never_an_ipv6_address(monkeypatch):
    from fastapi.testclient import TestClient

    from services.metadata.app import main

    monkeypatch.setattr(main, "lookup_metadata", lambda *a, **k: {"fixed_ip": "fd42:7:7::2", "network": {"ipv6_address": "fd42:7:7::2"}})
    client = TestClient(main.app)
    assert client.get("/latest/meta-data/local-ipv4").status_code == 404
    assert client.get("/2009-04-04/meta-data/local-ipv4").status_code == 404


def test_non_ascii_internal_token_header_is_not_believed(monkeypatch):
    from starlette.datastructures import Headers

    from services.metadata.app import metadata_service

    seen = []
    monkeypatch.setattr(metadata_service, "compute_get",
                        lambda path, params=None: seen.append(params) or (_ for _ in ()).throw(
                            metadata_service.HTTPException(status_code=404)))
    monkeypatch.setenv("INTERNAL_TOKEN", "tok")

    class FakeRequest:
        def __init__(self, token):
            self.headers = Headers(raw=[(b"x-internal-token", token), (b"x-instance-id", b"vm-1")])
            self.query_params = {}
            self.client = None

    for token in (b"\xe9", b"wrong"):
        seen.clear()
        with pytest.raises(metadata_service.HTTPException) as exc:
            metadata_service.lookup_metadata(FakeRequest(token))
        assert exc.value.status_code == 404
        assert seen == []  # the identity hints were dropped, nothing was looked up

    seen.clear()
    with pytest.raises(metadata_service.HTTPException):
        metadata_service.lookup_metadata(FakeRequest(b"tok"))
    assert seen == [{"instance_id": "vm-1"}]


def _trusted(headers):
    from starlette.datastructures import Headers

    class FakeRequest:
        def __init__(self):
            self.headers = Headers({"x-internal-token": "tok", **headers})
            self.query_params = {}
            self.client = None

    return FakeRequest()


def test_ports_named_by_the_proxy_decide_alone(monkeypatch):
    from services.metadata.app import metadata_service

    seen = []

    def compute_get(path, params=None):
        seen.append(params)
        raise metadata_service.HTTPException(status_code=404)

    monkeypatch.setattr(metadata_service, "compute_get", compute_get)
    monkeypatch.setenv("INTERNAL_TOKEN", "tok")

    with pytest.raises(metadata_service.HTTPException) as exc:   # an older proxy still sends the port's device_id
        metadata_service.lookup_metadata(_trusted({"x-port-id": "p1,p2", "x-instance-id": "other-vm",
                                                   "x-forwarded-for": "10.0.0.5"}))

    assert exc.value.status_code == 404
    assert seen == [{"port_id": "p1,p2"}]   # neither the device_id nor the address is tried after the ports


def test_without_a_port_the_address_is_still_tried(monkeypatch):
    from services.metadata.app import metadata_service

    seen = []
    monkeypatch.setattr(metadata_service, "compute_get", lambda path, params=None: seen.append(params) or {"uuid": "s1"})
    monkeypatch.setenv("INTERNAL_TOKEN", "tok")

    assert metadata_service.lookup_metadata(_trusted({"x-forwarded-for": "10.0.0.5"}))["uuid"] == "s1"
    assert seen == [{"fixed_ip": "10.0.0.5"}]


@pytest.fixture
def ec2(monkeypatch):
    from fastapi.testclient import TestClient

    from services.metadata.app import main, metadata_service

    server = {"uuid": "server-id", "name": "web-3", "launch_index": 2, "reservation_id": "r-0a1b2c3d"}
    monkeypatch.setattr(metadata_service, "compute_get", lambda path, params=None: server)
    return TestClient(main.app), server


@pytest.mark.parametrize("version", ["latest", "2009-04-04"])
def test_the_launch_index_and_the_reservation_are_those_of_the_server(ec2, version):
    client, _ = ec2
    ask = {"params": {"instance_id": "server-id"}}

    assert client.get(f"/{version}/meta-data/ami-launch-index", **ask).text == "2\n"
    assert client.get(f"/{version}/meta-data/reservation-id", **ask).text == "r-0a1b2c3d\n"
    assert client.get("/openstack/latest/meta_data.json", **ask).json()["launch_index"] == 2
    index = client.get(f"/{version}/meta-data/").text.split("\n")
    assert "ami-launch-index" in index and "reservation-id" in index


def test_a_compute_api_that_does_not_send_them_yet_still_gives_an_answer(ec2):
    """During an upgrade metadata-api may be newer than compute-api."""
    client, server = ec2
    del server["launch_index"], server["reservation_id"]
    ask = {"params": {"instance_id": "server-id"}}

    assert client.get("/latest/meta-data/ami-launch-index", **ask).text == "0\n"
    assert client.get("/latest/meta-data/reservation-id", **ask).status_code == 404
    assert client.get("/openstack/latest/meta_data.json", **ask).json()["launch_index"] == 0
