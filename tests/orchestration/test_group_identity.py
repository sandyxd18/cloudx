"""A scaling group acts on compute and load-balancer as a member of its own project.

orchestration-api's calls go to the real compute app (with the real image-api and networking apps behind it) and the real
load-balancer app, so each service applies its own project rules to what the group asks for.
"""
import importlib
import io
import json
import logging
from types import SimpleNamespace

import pytest
import requests
from fastapi.testclient import TestClient
from shared.auth_middleware import require_auth, require_user_or_internal
from tests.stack import fresh_service

TOKEN = "s3cret"
COMPUTE_URL = "http://compute.test"
LB_URL = "http://lb.test"
IMAGE_URL = "http://image.test"
NET_URL = "http://networking.test"


class Reply:
    def __init__(self, status_code, body=None):
        self.status_code, self._body = status_code, body
        self.text = json.dumps(body)
        self.content, self.ok = self.text.encode(), status_code < 400

    def json(self):
        return self._body

    def raise_for_status(self):
        assert self.status_code < 400


# ── the real services behind the group ───────────────────────────────────────

def private_image(client, image_app, project, name):
    who = {"project_id": project, "role": "member", "roles": ["member"], "sub": f"u-{project}", "scope_type": "project"}
    for dep in (require_auth, require_user_or_internal):
        image_app.dependency_overrides[dep] = lambda: who  # only to create the image; cleared below
    r = client.post("/images", data={"name": name, "disk_format": "raw", "visibility": "private"},
                    files={"file": ("f.img", io.BytesIO(b"hello"))})
    image_app.dependency_overrides.clear()
    assert r.status_code == 201, r.text
    return r.json()


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("INTERNAL_TOKEN", TOKEN)
    monkeypatch.setenv("REVOCATION_CHECK", "false")
    monkeypatch.setenv("COMPUTE_API_URL", COMPUTE_URL)
    monkeypatch.setenv("LOAD_BALANCER_API_URL", LB_URL)
    monkeypatch.setenv("IMAGE_API_URL", IMAGE_URL)
    monkeypatch.setenv("NETWORKING_API_URL", NET_URL)
    for key in ("BLOCK_STORE_API_URL", "PLACEMENT_API_URL"):
        monkeypatch.setenv(key, f"http://{key.split('_')[0].lower()}.test")
    monkeypatch.setattr("shared.domain.domain_projects", lambda d: [])

    # the real image-api, on its own database
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'i.sqlite'}")
    monkeypatch.setenv("IMAGE_STORE_PATH", str(tmp_path / "store"))
    import services.image.app.main as image

    image = importlib.reload(image)
    image.Base.metadata.create_all(bind=image.engine)
    image_client = TestClient(image.app)
    images = {"p1": private_image(image_client, image.app, "p1", "p1-image"),
              "p2": private_image(image_client, image.app, "p2", "p2-image")}

    # the real networking-api, ovn stubbed
    net = fresh_service("networking", monkeypatch, tmp_path)
    monkeypatch.setattr(net.ovn_cli, "ovn", lambda *a, **k: "")
    monkeypatch.setattr(net.events, "_rpc", type("Rpc", (), {"publish_event": lambda *a, **k: None})())
    m = net.models
    with net.db.SessionLocal() as db:
        db.add_all([m.Network(id="net-p1", name="p1-net", project_id="p1"),
                    m.Network(id="net-p2", name="p2-net", project_id="p2"),
                    m.SecurityGroup(id="sg-default", name="default", project_id="default")])
        for i, network in enumerate(["net-p1", "net-p2"]):
            db.add(m.Subnet(id=f"sub-{network}", name=f"sub-{network}", network_id=network, cidr=f"10.{i}.0.0/24",
                            gateway=f"10.{i}.0.1", ip_version=4))
        db.commit()
    net_client = TestClient(net.app, raise_server_exceptions=False)

    # the real compute-api: its own auth chain, so it reads the identity the worker states
    svc = fresh_service("compute", monkeypatch, tmp_path)
    compute_client = TestClient(svc.app, raise_server_exceptions=False)
    servers = importlib.import_module("services.compute.app.routers.servers")
    monkeypatch.setattr(servers, "_check_project_quota", lambda *a, **k: None)  # asks auth-api, not what is tested here
    monkeypatch.setattr(svc.clients, "cast_to_worker", lambda method, payload: None)
    monkeypatch.setattr(svc.clients, "block_post", lambda path, payload: {
        "id": "root1", "size_gb": 8, "status": "available", "path": "/volumes/root1.qcow2"})
    monkeypatch.setattr(svc.clients, "block_delete", lambda path: None)
    monkeypatch.setattr(svc.clients, "_rpc", type("Rpc", (), {"publish_event": lambda *a, **k: None})())
    with svc.SessionLocal() as db:
        db.add(svc.Flavor(name="small", vcpus=1, ram_mb=512, disk_gb=1))
        db.add_all([
            svc.Server(id="srv-p1", name="p1-vm", project_id="p1", image_id="img0", root_volume_id="vol1", flavor="small",
                       network_id="net-p1", port_id="port1", host="node-1", status="ACTIVE"),
            svc.Server(id="srv-p2", name="p2-vm", project_id="p2", image_id="img0", root_volume_id="vol2", flavor="small",
                       network_id="net-p2", port_id="port2", host="node-1", status="ACTIVE"),
        ])
        db.commit()

    # the real load-balancer-api, with a pool in each project
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'lb.sqlite'}")
    import services.load_balancer.app.main as lb

    lb = importlib.reload(lb)
    lb.Base.metadata.create_all(lb.engine)
    monkeypatch.setattr(lb, "_apply_lb_state", lambda db, load_balancer: None)
    with lb.SessionLocal() as db:
        for project in ("p1", "p2"):
            db.add(lb.LoadBalancer(id=f"lb-{project}", name=f"lb-{project}", project_id=project, lb_type="ALB",
                                   vip_address="10.0.0.5", provisioning_status="ACTIVE"))
            db.add(lb.Listener(id=f"ls-{project}", load_balancer_id=f"lb-{project}", name=f"ls-{project}",
                               protocol="HTTP", protocol_port=80))
            db.add(lb.Pool(id=f"pool-{project}", load_balancer_id=f"lb-{project}", listener_id=f"ls-{project}",
                           name=f"pool-{project}", protocol="HTTP", lb_algorithm="ROUND_ROBIN"))
        db.add(lb.Member(id="member-p1", pool_id="pool-p1", address="10.0.1.9", protocol_port=80, instance_id="srv-p1"))
        db.add(lb.Member(id="member-p2", pool_id="pool-p2", address="10.0.2.9", protocol_port=80, instance_id="srv-p2"))
        db.commit()
    lb_client = TestClient(lb.app, raise_server_exceptions=False)

    seen = {"claims": [], "released": [], "net_calls": []}
    targets = {COMPUTE_URL: compute_client, LB_URL: lb_client, IMAGE_URL: image_client, NET_URL: net_client}

    def dispatch(method):
        def send(url, headers=None, json=None, timeout=None, **kw):
            for base, client in targets.items():
                if url.startswith(base):
                    if base == NET_URL:
                        seen["net_calls"].append((method, url[len(base):]))
                    r = client.request(method, url[len(base):], headers=headers, json=json)
                    try:
                        body = r.json()
                    except ValueError:
                        body = None
                    return Reply(r.status_code, body)
            if "/internal/projects/" in url:  # networking's quota check asks auth-api
                return Reply(200, {})
            if url.endswith("/internal/claim"):  # placement claim
                seen["claims"].append(json["consumer_uuid"])
                return Reply(200, {"host": "node-1"})
            if "/internal/allocations/" in url:  # placement release
                seen["released"].append(url.rsplit("/", 1)[1])
                return Reply(200, {})
            raise AssertionError(f"unexpected {method} {url}")
        return send

    for method in ("get", "post", "delete"):
        monkeypatch.setattr(requests, method, dispatch(method.upper()))
    monkeypatch.setattr(requests, "request", lambda method, url, **kw: dispatch(method.upper())(url, **kw))

    # orchestration-api: the group g1 of project p2, whose one server is srv-p2
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'orch.sqlite'}")
    import services.orchestration.app.main as orch

    orch = importlib.reload(orch)
    importlib.reload(orch.scaling)   # no list of servers of another test
    orch.Base.metadata.create_all(bind=orch.engine)

    def group(**over):
        with orch.SessionLocal() as db:
            db.merge(orch.ScalingGroup(**{"id": "g1", "name": "web", "project_id": "p2", "launch_template_id": "default", "flavor_id": "small", "min_instances": 0,
                                          "image_id": images["p2"]["id"], "network_id": "net-p2", **over}))
            db.merge(orch.ScalingGroupInstance(id="m1", group_id="g1", server_id="srv-p2", server_name="p2-vm", status="active"))
            db.commit()

    def in_group():
        with orch.SessionLocal() as db:
            return {i.server_id: i.status for i in db.query(orch.ScalingGroupInstance)}
    group()

    def server_rows():
        with svc.SessionLocal() as db:
            return {s.id: s for s in db.query(svc.Server)}

    def members(pool_id):
        with lb.SessionLocal() as db:
            return sorted(m.id for m in db.query(lb.Member).filter_by(pool_id=pool_id))

    def server_projects():
        return {sid: s.project_id for sid, s in server_rows().items()}

    return SimpleNamespace(images=images, seen=seen, server_projects=server_projects, members=members,
                           svc=svc, net=net, scaling=orch.scaling, group=group, in_group=in_group, headers=lambda: orch.scaling.as_group("g1", "p2"),
                           orch=orch)


def test_a_group_states_itself_as_a_member_of_its_project(monkeypatch, env):
    headers = env.headers()
    assert headers["X-Internal-Token"] == TOKEN
    assert json.loads(headers["X-Caller-Claims"]) == {"sub": "autoscale:g1", "username": "autoscale", "role": "member", "roles": ["member"],
                                                      "project_id": "p2", "scope_type": "project"}
    monkeypatch.delenv("INTERNAL_TOKEN")
    assert env.headers() == {}


@pytest.mark.parametrize("project", ["", None])
def test_a_group_without_a_project_acts_as_nobody(env, project):
    with pytest.raises(env.scaling.Failed, match="no project"):
        env.scaling.as_group("g1", project)


def test_a_new_server_lands_in_the_groups_project(env):
    env.scaling.add("g1", env.headers(), "more")

    [new] = set(env.in_group()) - {"srv-p2"}
    assert env.server_projects()[new] == "p2" and env.in_group()[new] == "active"


@pytest.mark.parametrize("what", ["image", "network"])
def test_an_image_or_a_network_of_another_project_creates_nothing(env, what):
    env.group(**{"image": {"image_id": env.images["p1"]["id"]}, "network": {"network_id": "net-p1"}}[what])
    before = env.server_projects()

    with pytest.raises(env.scaling.Failed):
        env.scaling.add("g1", env.headers(), "more")

    assert env.server_projects() == before and env.in_group() == {"srv-p2": "active"}
    assert env.seen["released"] == env.seen["claims"]


def test_removing_a_server_of_the_groups_project(env):
    env.scaling.remove("g1", env.headers(), "less")

    with env.svc.SessionLocal() as db:
        assert db.get(env.svc.Server, "srv-p2").status == "DELETING"
    assert env.in_group() == {}


def test_a_server_of_another_project_is_left_alone(env):
    with env.orch.SessionLocal() as db:
        db.get(env.orch.ScalingGroupInstance, "m1").server_id = "srv-p1"
        db.commit()

    env.scaling.remove("g1", env.headers(), "less")   # not found in the group's project: nothing to do

    with env.svc.SessionLocal() as db:
        assert db.get(env.svc.Server, "srv-p1").status == "ACTIVE"
    assert env.in_group() == {}


def test_a_server_that_compute_does_not_delete_stays_in_the_group(env):
    with env.svc.SessionLocal() as db:
        db.get(env.svc.Server, "srv-p2").locked = True
        db.commit()

    with pytest.raises(env.scaling.Failed, match="409|423"):
        env.scaling.remove("g1", env.headers(), "less")

    assert env.in_group() == {"srv-p2": "active"}


def test_the_pool_of_the_groups_project_takes_and_drops_servers(env):
    env.group(load_balancer_pool_id="pool-p2")
    env.scaling.add("g1", env.headers(), "more")
    assert len(env.members("pool-p2")) == 2 and set(env.in_group().values()) == {"active"}

    env.scaling.remove("g1", env.headers(), "less")   # the newest one
    assert env.members("pool-p2") == ["member-p2"] and env.in_group() == {"srv-p2": "active"}


def test_a_pool_of_another_project_is_left_alone(env, caplog):
    env.group(load_balancer_pool_id="pool-p1")
    with caplog.at_level(logging.WARNING, logger="orchestration-api"):
        env.scaling.add("g1", env.headers(), "more")

    assert "is not in pool pool-p1 yet" in caplog.text and sorted(env.in_group().values()) == ["active", "joining"]
    env.scaling.remove("g1", env.headers(), "less")
    assert env.members("pool-p1") == ["member-p1"]


def test_the_upkeep_with_the_list_that_compute_really_gives(env):
    env.scaling.add("g1", env.headers(), "more")
    env.scaling.tend("g1")
    assert len(env.in_group()) == 2 and set(env.in_group().values()) == {"active"}
    with env.svc.SessionLocal() as db:
        db.get(env.svc.Server, "srv-p2").status = "DELETED"
        db.commit()
    env.scaling._listed = (0.0, {})
    env.scaling.tend("g1")
    assert "srv-p2" not in env.in_group() and len(env.in_group()) == 1
