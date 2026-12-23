"""`GET /servers` answers with one page, the oldest servers first. What needs all of them reads /internal/servers."""
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
import requests
from fastapi.testclient import TestClient

from shared import catalog, servers
from shared.auth_middleware import require_user_or_internal
from tests.stack import fresh_service

MANY = 1005    # more than the largest page
START = datetime(2026, 1, 1)


@pytest.fixture
def compute(monkeypatch, tmp_path):
    """compute-api with s0..s1004, all made in groups of ten at the same moment; the other services reach it as http://compute."""
    monkeypatch.setenv("INTERNAL_TOKEN", "svc")
    monkeypatch.setenv("REVOCATION_CHECK", "false")
    c = fresh_service("compute", monkeypatch, tmp_path)
    Server = c.models.Server
    need = {k.name: "x" for k in Server.__table__.columns if not k.nullable and k.default is None and not k.server_default}
    with c.db.SessionLocal() as db:
        db.add_all([Server(**{**need, "id": f"s{i:04}", "name": f"n{i}", "project_id": "p1", "status": "ACTIVE", "host": "node1", "vcpus": 2,
                              "ram_mb": 2048, "ip_address": "10.0.0.1", "libvirt_domain_name": f"d{i}", "created_at": START + timedelta(minutes=i // 10)})
                    for i in range(MANY)])
        db.commit()
    client = TestClient(c.app)

    def ask(url, **kw):
        kw.pop("timeout", None)
        return client.get(url.removeprefix("http://compute"), **kw)
    monkeypatch.setattr(requests, "get", ask)
    monkeypatch.setattr(requests, "request", lambda method, url, **kw: ask(url, **kw))
    monkeypatch.setattr(catalog, "url", lambda service, interface="internal": "http://compute/")
    c.client = client
    return c


def test_the_whole_list(compute):
    got = servers.all_servers("http://compute/")
    assert len({s["id"] for s in got}) == MANY
    assert {k: got[0][k] for k in ("name", "project_id", "vcpus", "ram_mb", "ip_address", "host", "status")} == {
        "name": "n0", "project_id": "p1", "vcpus": 2, "ram_mb": 2048, "ip_address": "10.0.0.1", "host": "node1", "status": "ACTIVE"}


def test_volumes_stay_with_every_server_that_exists(compute, monkeypatch, tmp_path):
    monkeypatch.setenv("VOLUME_STORE_PATH", str(tmp_path / "volumes"))
    b = fresh_service("block_store", monkeypatch, tmp_path)
    held = {"v1": "s0000", "v2": "s0200", "v3": "s1004", "v4": "gone"}
    with b.db.SessionLocal() as db:
        db.add_all([b.models.Volume(id=v, name=v, project_id="p1", size_gb=1, status="in-use", attached_to_server_id=s, target_device="vdb")
                    for v, s in held.items()])
        db.commit()
        b.service._reconcile_orphan_volumes(db)
        got = {v.id: (v.status, v.attached_to_server_id, v.target_device) for v in db.query(b.models.Volume)}
    assert got == {"v1": ("in-use", "s0000", "vdb"), "v2": ("in-use", "s0200", "vdb"), "v3": ("in-use", "s1004", "vdb"), "v4": ("available", None, None)}


def test_a_volume_that_goes_to_a_new_server_meanwhile_stays_there(compute, monkeypatch, tmp_path):
    """The list of servers takes a moment: what is attached during it is not in the list of volumes to free."""
    monkeypatch.setenv("VOLUME_STORE_PATH", str(tmp_path / "volumes"))
    b = fresh_service("block_store", monkeypatch, tmp_path)
    with b.db.SessionLocal() as db:
        db.add_all([b.models.Volume(id="old", name="old", size_gb=1, status="in-use", attached_to_server_id="gone"),
                    b.models.Volume(id="new", name="new", size_gb=1, status="available")])
        db.commit()

    def slow(url, **kw):
        with b.db.SessionLocal() as other:
            for v in other.query(b.models.Volume):
                v.status, v.attached_to_server_id = "in-use", "s-newer-than-the-list"
            other.commit()
        return []
    monkeypatch.setattr(b.service.servers, "all_servers", slow)
    with b.db.SessionLocal() as db:
        b.service._reconcile_orphan_volumes(db)
        assert {(v.status, v.attached_to_server_id) for v in db.query(b.models.Volume)} == {("in-use", "s-newer-than-the-list")}


@pytest.mark.parametrize("answer", [
    SimpleNamespace(status_code=200, raise_for_status=lambda: None, json=lambda: {"items": []}),       # not the answer of this route
    SimpleNamespace(status_code=200, raise_for_status=lambda: None, json=lambda: {"servers": None})])
def test_an_answer_that_is_not_the_list_frees_nothing(answer, monkeypatch, tmp_path):
    monkeypatch.setenv("VOLUME_STORE_PATH", str(tmp_path / "volumes"))
    monkeypatch.setattr(catalog, "url", lambda service, interface="internal": "http://compute")
    monkeypatch.setattr(requests, "get", lambda url, **kw: answer)
    b = fresh_service("block_store", monkeypatch, tmp_path)
    with b.db.SessionLocal() as db:
        db.add(b.models.Volume(id="v", name="v", size_gb=1, status="in-use", attached_to_server_id="s"))
        db.commit()
        b.service._reconcile_orphan_volumes(db)
        assert db.query(b.models.Volume).one().status == "in-use"


def test_every_server_is_billed(compute):
    from services.billing_worker.app import main as w
    got = w._get_active_servers()
    assert len(got) == MANY
    end = START + timedelta(days=1)
    records = w._aggregate_server_usage(got, end - timedelta(hours=1), end)
    assert len(records) == 2 * MANY and {r["project_id"] for r in records} == {"p1"}
    last = [r for r in records if r["resource_id"] == "s1004"]
    assert {(r["resource_type"], r["quantity"], r["resource_name"]) for r in last} == {("vcpu", "2.0000", "n1004"), ("ram", "2.0000", "n1004")}


def test_every_server_of_the_node_is_sampled(compute, monkeypatch):
    from services.telemetry_worker.app import main as w
    monkeypatch.setattr(w, "COMPUTE_HOST", "node1")
    got = w._get_active_instances()
    assert len(got) == MANY and got[-1] == {"id": "s1004", "name": "n1004", "project_id": "p1", "domain": "d1004"}


def test_a_compute_api_of_before_changes_nothing(monkeypatch, tmp_path):
    """During an upgrade it gives no names and projects: no bill for a project "unknown", and no names taken out of the DNS."""
    from services.billing_worker.app import main as billing
    from services.dns_worker.app import main as dns
    monkeypatch.setattr(catalog, "url", lambda service, interface="internal": "http://compute")
    monkeypatch.setattr(requests, "get", lambda url, **kw: SimpleNamespace(
        status_code=200, raise_for_status=lambda: None, json=lambda: {"servers": [{"id": "s1", "host": "h", "status": "ACTIVE"}]}
        if url.endswith("/internal/servers") else {"projects": {}} if url.endswith("/internal/projects") else {"items": []}))
    assert billing._get_active_servers() is None
    with pytest.raises(ValueError, match="older"):
        dns.collect_want()


def test_pages_of_servers_leave_nobody_out(compute):
    compute.app.dependency_overrides[require_user_or_internal] = lambda: {"sub": "root", "project_id": "p1", "role": "admin"}
    seen, marker = [], None
    while page := compute.client.get("/servers", params={"limit": 15, **({"marker": marker} if marker else {})}).json()["items"]:
        seen += [s["id"] for s in page]
        marker = page[-1]["id"]
        if len(seen) > 120:
            break
    assert seen == [f"s{i:04}" for i in range(len(seen))]
