"""The GB quota of a project (auth-api holds the limit) counts what a volume grows by, from the moment that it is asked."""

import pytest
from fastapi.testclient import TestClient

from shared.auth_middleware import require_auth
from tests.stack import fresh_service

EXTEND = {
    "extend": lambda c, ref, size: c.post(f"/volumes/{ref}/extend", json={"new_size": size}),
    "os-extend_volume": lambda c, ref, size: c.post(f"/volumes/{ref}/action", json={"os-extend_volume": {"new_size": size}}),
}


class Limits:
    status_code = 200

    def __init__(self, gb, domain=None):
        self.body = {"max_volume_gb": gb, **({"domain": domain} if domain else {})}

    def json(self):
        return self.body

    def raise_for_status(self):
        pass


@pytest.fixture
def block(monkeypatch, tmp_path):
    svc = fresh_service("block_store", monkeypatch, tmp_path)
    svc.app.dependency_overrides[require_auth] = lambda: {"sub": "u", "role": "member", "project_id": "p1"}
    svc.casts = []
    monkeypatch.setattr(svc.clients, "cast_to_worker", lambda *a, **k: svc.casts.append(a))
    monkeypatch.setattr(svc.service, "internal_headers", lambda: {})
    monkeypatch.setattr(svc.lookups, "STORAGE_LVM_DRIVER", True)
    svc.limit = lambda *a: monkeypatch.setattr(svc.service.requests, "get", lambda *x, **k: Limits(*a))
    svc.limit(10)
    with svc.SessionLocal() as db:
        db.add(svc.VolumeType(name="fast", backend="lvm"))
        for name, size, status in (("a", 2, "available"), ("b", 2, "available"), ("broken", 1, "error"), ("busy", 1, "extending")):
            db.add(svc.Volume(id=f"v-{name}", name=name, size_gb=size, status=status, project_id="p1"))
        db.commit()
    svc.client = TestClient(svc.app, raise_server_exceptions=False)
    return svc


def volume(svc, name):
    with svc.SessionLocal() as db:
        v = db.get(svc.Volume, f"v-{name}")
        return v.status, v.size_gb


@pytest.mark.parametrize("route", EXTEND)
def test_a_volume_does_not_grow_past_the_quota(block, route):
    r = EXTEND[route](block.client, "a", 8)   # 6 GB in use, 6 more
    assert r.status_code == 413 and "12/10 GB" in r.json()["detail"], r.text
    assert volume(block, "a") == ("available", 2) and not block.casts
    assert EXTEND[route](block.client, "a", 6).status_code == 200
    assert block.casts[0][0] == "extend_volume" and block.casts[0][1]["new_size_gb"] == 6 and block.casts[0][1]["old_size_gb"] == 2


@pytest.mark.parametrize("route", EXTEND)
def test_what_a_volume_grows_by_counts_before_the_worker_has_done_it(block, route):
    assert EXTEND[route](block.client, "a", 5).status_code == 200
    assert volume(block, "a") == ("extending", 5)
    assert EXTEND[route](block.client, "b", 4).status_code == 413
    assert EXTEND[route](block.client, "b", 3).status_code == 200


@pytest.mark.parametrize("route", EXTEND)
def test_a_volume_in_error_counts_as_a_whole_when_it_grows(block, route):
    assert EXTEND[route](block.client, "broken", 6).status_code == 413   # 5 GB are in use by the others
    assert EXTEND[route](block.client, "broken", 5).status_code == 200


@pytest.mark.parametrize("route", EXTEND)
def test_the_domain_has_a_say_in_it_too(block, route):
    block.limit(100, {"domain_id": "d", "project_ids": ["p1"], "caps": {"max_volume_gb": 7}})
    assert EXTEND[route](block.client, "a", 4).status_code == 413
    assert EXTEND[route](block.client, "a", 3).status_code == 200


@pytest.mark.parametrize("route", EXTEND)
def test_a_size_that_is_none_and_a_volume_that_is_busy(block, route):
    for size in ("7", True, None, 2, 1):
        assert EXTEND[route](block.client, "a", size).status_code == 400, size
    assert EXTEND[route](block.client, "busy", 5).status_code == 409
    assert not block.casts


@pytest.mark.parametrize("route", EXTEND)
def test_a_volume_has_its_size_back_when_no_worker_can_be_asked(block, monkeypatch, route):
    def away(*a, **k):
        raise RuntimeError("broker away")
    monkeypatch.setattr(block.clients, "cast_to_worker", away)
    assert EXTEND[route](block.client, "a", 5).status_code == 502
    assert volume(block, "a") == ("available", 2)


def create(svc, name, **kw):
    return svc.client.post("/volumes", json={"name": name, "size_gb": 1, **kw})


def test_a_volume_in_error_counts_until_it_is_deleted(block):
    """It may have its place on the storage; otherwise a project makes as many as it likes of a kind that fails."""
    block.limit(7)
    assert create(block, "new").status_code == 201      # 2 + 2 + 1 in error + 1 extending + this one
    assert create(block, "more").status_code == 413
    assert block.client.get("/os-quota-sets/p1?usage=true").json()["usage"]["gigabytes"] == 7
    assert block.client.delete("/volumes/v-broken").status_code < 300
    assert create(block, "more").status_code == 201


def test_a_volume_in_error_counts_in_the_number_of_volumes_too(block):
    with block.SessionLocal() as db:
        db.add(block.VolumeQuota(project_id="p1", volumes=4, gigabytes=1000, snapshots=1, groups=1))
        db.commit()
    assert create(block, "new").status_code == 413


def test_the_root_disk_of_a_server_counts(block, monkeypatch):
    """compute-api has it made with the token of the services, so nobody had looked at the quota."""
    monkeypatch.setenv("INTERNAL_TOKEN", "t")
    ask = lambda size, project="p1": block.client.post("/internal/volumes", headers={"X-Internal-Token": "t"},   # noqa: E731
                                                       json={"name": f"root-{size}", "size_gb": size, "project_id": project})
    r = ask(5)
    assert r.status_code == 413 and "11/10 GB" in r.json()["detail"], r.text
    assert ask(4).status_code == 201


def test_volumes_of_a_group_are_counted_one_by_one(block, monkeypatch):
    """The room was checked for all of them together, and nothing kept it until the last one was made."""
    import inspect

    from services.block_store.app.routers import groups
    src = inspect.getsource(groups.create_group)
    assert src.index("check_volume_quota(db, project, 1, item.size_gb)") < src.index("_create_volume_record(db, item")


def test_the_worker_gives_the_size_back_when_a_volume_cannot_grow(monkeypatch):
    from services.block_store_worker.app import main as worker
    sent = []
    monkeypatch.setattr(worker, "conductor_update_volume", lambda vid, fields: sent.append(fields))
    monkeypatch.setattr(worker, "conductor_mark_volume_error", lambda vid, why: sent.append({"error": why}))

    def full(*a):
        raise RuntimeError("no room")
    monkeypatch.setattr(worker.lvm, "extend", full)
    worker.handle_extend_volume({"volume_id": "v", "backend": "lvm", "new_size_gb": 9, "old_size_gb": 2})
    assert sent == [{"size_gb": 2}, {"error": "no room"}]
    sent.clear()
    worker.handle_extend_volume({"volume_id": "v", "backend": "lvm", "new_size_gb": 9})   # from an API of before
    assert sent == [{"error": "no room"}]
