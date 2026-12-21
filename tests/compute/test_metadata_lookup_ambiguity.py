"""metadata-lookup by address answers only when exactly one live server has that address."""
from tests.compute import test_catalog_failures

api = test_catalog_failures.api


def _add(svc, sid, ip, status="ACTIVE", project="p1", extra=None):
    with svc.SessionLocal() as db:
        db.add(svc.Server(id=sid, name=sid, project_id=project, image_id="img1", root_volume_id="vol-" + sid,
                          flavor="small", network_id="net-" + sid, port_id="port-" + sid, host="node-1",
                          status=status, ip_address=ip, extra_port_ids=extra))
        db.commit()


def test_one_server_with_the_address_is_found(api):
    svc, client, _, _ = api
    _add(svc, "s1", "10.0.0.5")

    r = client.get("/servers/metadata-lookup", params={"fixed_ip": "10.0.0.5"})

    assert r.status_code == 200


def test_two_live_servers_with_the_same_address_are_not_answered(api):
    svc, client, _, _ = api
    _add(svc, "s1", "10.0.0.5", project="p1")
    _add(svc, "s2", "10.0.0.5", project="p2")

    r = client.get("/servers/metadata-lookup", params={"fixed_ip": "10.0.0.5"})

    assert r.status_code == 404


def test_a_deleted_server_does_not_make_the_address_ambiguous(api):
    svc, client, _, _ = api
    _add(svc, "s1", "10.0.0.5")
    _add(svc, "s2", "10.0.0.5", status="DELETED")

    assert client.get("/servers/metadata-lookup", params={"fixed_ip": "10.0.0.5"}).status_code == 200


def test_lookup_by_instance_id_is_unchanged_when_addresses_overlap(api):
    svc, client, _, _ = api
    _add(svc, "s1", "10.0.0.5", project="p1")
    _add(svc, "s2", "10.0.0.5", project="p2")

    assert client.get("/servers/metadata-lookup", params={"instance_id": "s2"}).status_code == 200


def _by_ports(client, ports):
    return client.get("/servers/metadata-lookup", params={"port_id": ports})


def test_a_port_added_to_a_server_names_it(api):
    svc, client, _, _ = api
    _add(svc, "s1", "10.0.0.5", extra="port-a,port-b")

    r = _by_ports(client, "port-b")

    assert r.status_code == 200 and r.json()["uuid"] == "s1"


def test_a_port_id_inside_another_id_does_not_match(api):
    svc, client, _, _ = api
    _add(svc, "s1", "10.0.0.5", extra="xport-b2")

    assert _by_ports(client, "port-b").status_code == 404


def test_of_several_ports_the_one_a_server_has_names_it(api):
    svc, client, _, _ = api
    _add(svc, "s1", "10.0.0.5")

    assert _by_ports(client, "unattached,port-s1").json()["uuid"] == "s1"   # a port of no server is no rival


def test_ports_of_two_servers_are_not_answered(api):
    svc, client, _, _ = api
    _add(svc, "s1", "10.0.0.5", project="p1")
    _add(svc, "s2", "10.0.1.5", project="p2", extra="port-x")

    assert _by_ports(client, "port-s1,port-x").status_code == 404


def test_a_deleted_server_keeps_no_port(api):
    svc, client, _, _ = api
    _add(svc, "s1", "10.0.0.5", status="DELETED", extra="port-a")

    assert _by_ports(client, "port-a").status_code == 404
    assert _by_ports(client, "port-s1").status_code == 404


def test_the_answer_names_the_project_of_the_server(api):
    svc, client, _, _ = api
    _add(svc, "s1", "10.0.0.5", project="p7")

    body = client.get("/servers/metadata-lookup", params={"instance_id": "s1"}).json()

    assert body["project_id"] == "p7"   # meta_data.json and the signed identity say whose server it is
