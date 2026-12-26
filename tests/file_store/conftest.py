import pytest
from fastapi.testclient import TestClient

from shared.auth_middleware import require_auth, require_internal, require_user_or_internal
from tests.stack import fresh_service


@pytest.fixture
def fs(monkeypatch, tmp_path):
    """The API as a member of p1. `who` is the token, `m` finds names in its modules, `calls` is what networking was asked,
    `ingress` the addresses it lets in, `chassis` where the last port is, `reach` the nodes of a routed network, `port` the one it may open, `events` what was sent,
    `broken` makes networking fail."""
    monkeypatch.setenv("FILE_STORE_HOST", "node1")
    m = fresh_service("file_store", monkeypatch, tmp_path)
    who = {"project_id": "p1", "role": "member"}
    m.main.app.dependency_overrides[require_auth] = lambda: who
    m.main.app.dependency_overrides[require_user_or_internal] = lambda: who
    m.main.app.dependency_overrides[require_internal] = lambda: None
    c = TestClient(m.main.app)
    c.who, c.m, c.calls, c.network, c.ingress, c.events, c.broken, c.chassis, c.reach, c.port = who, m, [], {}, [], [], {}, [], None, 2049

    def net(method, path, caller=None, json=None, **kw):
        c.calls.append((method, path))
        for part, exc in c.broken.items():
            if part in f"{method} {path}":
                raise exc
        if method == "POST" and path == "/ports":
            n = sum(x == ("POST", "/ports") for x in c.calls)
            return {"id": f"port{n}", "name": "fs-port1", "logical_port_name": "port-1111", "mac_address": "fa:16:3e:00:00:01", "network_id": "n1",
                    "fixed_ips": [{"subnet_id": "s1", "ip_address": "10.0.0.50"}]}
        if path.endswith("/ingress"):
            assert all((r["protocol"], r["port"]) == ("tcp", c.port) for r in json["rules"])
            c.ingress[:] = [r["remote_ip_prefix"] for r in json["rules"]]
        if path.endswith("/chassis"):
            c.chassis[:] = [json["chassis"]]
        if path == "/internal/segment-hosts":
            return {"hosts": c.reach}
        if path.startswith("/subnets/"):
            return {"cidr": "10.0.0.0/24", "gateway_ip": "10.0.0.1"}
        if path.startswith("/networks/"):
            return {"name": "private-net", **c.network}
        return {}

    monkeypatch.setattr(m.peers, "net", net)
    monkeypatch.setattr(m.peers, "draining", lambda: set())
    monkeypatch.setattr(m.access.requests, "get", lambda *a, **k: (_ for _ in ()).throw(m.requests.ConnectionError("down")))
    monkeypatch.setattr(m.access, "publish_event", lambda kind, payload: c.events.append((kind, payload)))
    return c


@pytest.fixture
def quota(fs, monkeypatch):
    """Limits of every project: quota(max_shares=3)."""
    def set_limits(**limits):
        class R:
            raise_for_status = staticmethod(lambda: None)
            json = staticmethod(lambda: limits)
        monkeypatch.setattr(fs.m.access.requests, "get", lambda *a, **k: R)
    return set_limits


# --- what tests do often

def mk_net(c, name="sn"):
    r = c.post("/share-networks", json={"name": name, "network_id": "n1"})
    assert r.status_code == 201, r.text
    return r.json()


def report(c, **what):
    """What the worker says; a status for a row as it is now: report(c, shares={id: "available"})."""
    now = c.get("/internal/fs-agent/node1").json()
    body = {k: {i: {"was": next((x["status"] for x in now[k] if x["id"] == i), None), **({"status": o} if isinstance(o, str) else o)} for i, o in rows.items()}
            for k, rows in what.items()}
    r = c.post("/internal/fs-agent/node1/report", json=body)
    assert r.status_code == 200, r.text


def activate(c, nid):
    report(c, share_networks={nid: "active"})


def mk_share(c, name="s", size=1, net=None, ready=True, **more):
    if not net:
        nets = c.get("/share-networks").json()["items"]
        net = nets[0]["id"] if nets else mk_net(c)["id"]
        activate(c, net)
    r = c.post("/shares", json={"name": name, "size_gb": size, "share_network_id": net, **more})
    assert r.status_code == 201, r.text
    if ready:
        report(c, shares={r.json()["id"]: "available"})
    return r.json()


def mk_snap(c, share, name="snap", ready=True):
    r = c.post("/snapshots", json={"share_id": share, "name": name})
    assert r.status_code == 201, r.text
    if ready:
        report(c, snapshots={r.json()["id"]: "available"})
    return r.json()
