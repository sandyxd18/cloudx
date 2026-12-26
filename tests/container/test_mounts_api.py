"""Volumes and shares of a container: who may name them, where the container goes, and when they are free again."""
import importlib

import pytest
import requests

from tests.container.test_container_api import BODY, ct  # noqa: F401

VOL = {"id": "v1", "name": "data", "os-vol-tenant-attr:tenant_id": "p1", "os-vol-host-attr:host": "node2@lvm#lvm"}
SHARE = {"id": "sh1", "name": "photos", "project_id": "p1", "protocol": "NFS", "status": "available", "export_location": "10.0.0.50:/sh1"}


def m():
    return importlib.import_module("services.container.app.main")


class Peers:
    """block-store and file-store."""

    def __init__(self):
        self.calls, self.held, self.rules, self.refuse, self.answers = [], {}, [], {}, {"/volumes/data": VOL, "/shares/photos": SHARE}

    def __call__(self, method, url, headers=None, timeout=None, json=None):
        path = url.split(".test", 1)[1]
        self.calls.append((method, path, json))
        r = requests.Response()
        r.status_code, body = 200, {}
        for part, code in self.refuse.items():
            if part in f"{method} {path}":
                r.status_code, body = code, {"detail": "refused"}
                break
        else:
            if path.endswith("/attach-container"):
                self.held[path.split("/")[3]] = json["container_id"]
            elif path.endswith("/detach-container"):
                self.held.pop(path.split("/")[3], None)
            elif "/for-container/" in path:
                r.status_code = 200 if self.held.get(path.split("/")[3]) == path.rsplit("/", 1)[1] else 409
            elif path.endswith("/access"):
                if method == "GET":
                    body = {"items": self.rules}
                else:
                    self.rules.append({"id": "r1", "to": json["to"] + "/32", "level": json["level"]})
                    body = self.rules[-1]
            elif "/access/" in path:
                self.rules = [x for x in self.rules if x["id"] != path.rsplit("/", 1)[1]]
            elif path in self.answers:
                body = self.answers[path]
            else:
                r.status_code, body = 404, {"detail": "not found"}
        r._content = __import__("json").dumps(body).encode()
        return r


@pytest.fixture
def peers(ct, monkeypatch):  # noqa: F811
    p = Peers()
    mnt = importlib.import_module("services.container.app.mounts")
    monkeypatch.setattr(mnt.requests, "request", p)
    monkeypatch.setattr(mnt.catalog, "url", lambda s: f"http://{s}.test")
    ct.events = []
    monkeypatch.setattr(m(), "publish_event", lambda t, x: ct.events.append(t))
    return p


def beat(c, host="node1", can=True, **k):
    return c.get(f"/internal/ct-agent/{host}", params={"can_mount": can, **k}).json()["containers"]


def mk(c, *mounts, name="web", **k):
    return c.post("/containers", json={**BODY, "name": name, "mounts": list(mounts), **k})


DATA = {"volume": "data", "path": "/data"}
PHOTOS = {"share": "photos", "path": "/photos", "read_only": True}


def test_a_container_with_a_volume_and_a_share(ct, peers):  # noqa: F811
    beat(ct)
    r = mk(ct, DATA, PHOTOS)
    assert r.status_code == 201, r.text
    c = r.json()
    assert c["mounts"] == [{"volume_id": "v1", "path": "/data", "read_only": False}, {"share_id": "sh1", "path": "/photos", "read_only": True}]
    assert peers.held == {"v1": c["id"]} and peers.rules == [{"id": "r1", "to": "10.0.0.60/32", "level": "ro"}]
    assert beat(ct)[0]["mounts"][1]["source"] == "10.0.0.50:/sh1"
    ct.delete(f"/containers/{c['id']}")
    assert peers.held   # until the node says that it is gone
    ct.post("/internal/ct-agent/node1/report", json={"containers": {c["id"]: {"state": "deleted"}}})
    assert not peers.held and not peers.rules and ct.get("/containers").json()["items"] == []


def test_the_row_stays_until_everything_is_free(ct, peers):  # noqa: F811
    beat(ct)
    cid = mk(ct, DATA, PHOTOS).json()["id"]
    ct.delete(f"/containers/{cid}")
    gone = {"containers": {cid: {"state": "deleted"}}}
    for part in ("detach-container", "DELETE /shares"):
        peers.refuse = {part: 503}
        ct.post("/internal/ct-agent/node1/report", json=gone)
        assert len(ct.get("/containers").json()["items"]) == 1 and ("DELETE", "/ports/port1", None) not in ct.calls
    peers.refuse = {}
    ct.post("/internal/ct-agent/node1/report", json=gone)
    assert ct.get("/containers").json()["items"] == [] and ct.events == ["container.create", "container.delete"]


@pytest.mark.parametrize("refuse", ["attach-container", "POST /shares/sh1/access"])
def test_nothing_is_kept_when_one_of_them_cannot_be_had(ct, peers, refuse):  # noqa: F811
    beat(ct)
    peers.refuse = {refuse: 409}
    r = mk(ct, DATA, PHOTOS)
    assert r.status_code == 409 and r.json()["detail"] == "refused"
    assert not peers.held and not peers.rules and ("DELETE", "/ports/port1", None) in ct.calls and ct.get("/containers").json()["items"] == []


def test_a_name_that_is_taken_gives_everything_back(ct, peers):  # noqa: F811
    beat(ct)
    mk(ct)
    assert mk(ct, DATA, PHOTOS).status_code == 409
    assert not peers.held and not peers.rules


def test_a_rule_that_the_user_made_stays(ct, peers):  # noqa: F811
    beat(ct)
    peers.rules = [{"id": "mine", "to": "10.0.0.60/32", "level": "ro"}]
    assert mk(ct, {**PHOTOS, "read_only": False}).status_code == 409
    cid = mk(ct, PHOTOS).json()["id"]
    ct.delete(f"/containers/{cid}")
    ct.post("/internal/ct-agent/node1/report", json={"containers": {cid: {"state": "deleted"}}})
    assert [r["id"] for r in peers.rules] == ["mine"]


@pytest.mark.parametrize("change", [{"os-vol-tenant-attr:tenant_id": "p2"}])
def test_a_volume_of_another_project_is_not_there(ct, peers, change):  # noqa: F811
    beat(ct)
    peers.answers["/volumes/data"] = {**VOL, **change}
    assert mk(ct, DATA).status_code == 404


@pytest.mark.parametrize("change, code", [({"protocol": "SMB"}, 409), ({"status": "creating"}, 409), ({"project_id": "p2"}, 404)])
def test_shares_that_cannot_be_mounted(ct, peers, change, code):  # noqa: F811
    beat(ct)
    peers.answers["/shares/photos"] = {**SHARE, **change}
    assert mk(ct, PHOTOS).status_code == code and ("POST", "/ports") not in [c[:2] for c in ct.calls]


@pytest.mark.parametrize("mounts", [[{"path": "/a"}], [{**DATA, "share": "photos"}], [{**DATA, "path": "/"}], [{**DATA, "path": "/etc/x"}],
                                    [DATA, {**PHOTOS, "path": "/data/"}], [{**DATA, "path": f"/d{i}"} for i in range(9)], [DATA, {**DATA, "path": "/b"}]])
def test_mounts_that_make_no_sense(ct, peers, mounts):  # noqa: F811
    beat(ct)
    assert mk(ct, *mounts).status_code == 422


def test_the_data_path_is_not_covered(ct, peers):  # noqa: F811
    beat(ct)
    assert mk(ct, DATA, data_path="/data").status_code == 422


def test_the_node_that_has_the_volume_goes_first(ct, peers):  # noqa: F811
    beat(ct, "node1", memory_mb=9000)
    beat(ct, "node2", memory_mb=1000)
    assert mk(ct, DATA).json()["host"] == "node2"
    assert mk(ct, name="b").json()["host"] == "node1"
    peers.answers["/volumes/data"] = {**VOL, "os-vol-host-attr:host": "node2@ceph#ceph"}
    assert mk(ct, DATA, name="c").json()["host"] == "node1"


def test_an_older_worker_never_gets_a_container_with_mounts(ct, peers):  # noqa: F811
    ct.get("/internal/ct-agent/node1")
    r = mk(ct, DATA)
    assert r.status_code == 409 and "update container-worker" in r.json()["detail"]
    assert mk(ct).status_code == 201


def test_a_forced_delete_does_not_free_a_volume_that_a_node_may_still_write_to(ct, peers):  # noqa: F811
    from datetime import timedelta
    beat(ct)
    cid = mk(ct, DATA, PHOTOS).json()["id"]
    with m().SessionLocal() as s:
        s.get(m().Host, "node1").seen_at = m().now() - timedelta(hours=1)
        s.commit()
    r = ct.delete(f"/containers/{cid}?force=true")
    assert r.status_code == 409 and "v1" in r.json()["detail"] and peers.held and peers.rules
    assert ct.get(f"/containers/{cid}").json()["status"] == "unknown"
    peers.held.clear()   # an administrator did it
    assert ct.delete(f"/containers/{cid}?force=true").status_code == 202 and not peers.rules


def test_block_store_asks_whether_a_container_is_there(ct, peers):  # noqa: F811
    beat(ct)
    cid = mk(ct).json()["id"]
    assert ct.get(f"/internal/containers/{cid}").json()["name"] == "web"
    assert ct.get("/internal/containers/other").status_code == 404
