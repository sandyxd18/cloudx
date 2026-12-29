"""Another flavor and a larger volume. The volume grows only while it is not attached, so the server stops for it."""
import pytest

from tests.database.test_database_api import VM, db, vm_ready  # noqa: F401

BLOCK = {**VM, "storage": "block", "size_gb": 5}


@pytest.fixture
def d(db, monkeypatch):  # noqa: F811
    r, _ = vm_ready(db, BLOCK)
    db.url = f"/instances/{r.json()['id']}"
    w = db.world = {"server": "ACTIVE", "volume": "in-use", "size": 5, "flavor": "small", "log": [], "fail": None}
    real = db.fake.call

    def call(svc, method, path, body=None, ok=(200, 201, 202, 204)):
        what = path.rsplit("/", 1)[1]
        if method == "POST" and svc in ("compute", "block"):
            w["log"].append(what)
            if w["fail"] == what:
                raise db.m.provision.Failure(f"boom {what}")
            need = {"stop": w["server"] == "ACTIVE", "start": w["server"] == "SHUTOFF", "detach": w["server"] == "SHUTOFF" and w["volume"] == "in-use",
                    "extend": w["volume"] == "available", "attach": w["volume"] == "available" and w["server"] == "ACTIVE", "resize": w["server"] in ("ACTIVE", "SHUTOFF"),
                    "confirmResize": w["server"] == "VERIFY_RESIZE"}[what]
            if not need:
                raise db.m.provision.Failure(f"{what} while the server is {w['server']} and the volume {w['volume']}")
            if what == "resize":
                w["flavor"], w["was"] = body["flavor"], w["server"]
            if what == "extend":
                w["size"] = body["new_size"]
            w.update({"stop": {"server": "SHUTOFF"}, "start": {"server": "ACTIVE"}, "detach": {"volume": "available"}, "attach": {"volume": "in-use"},
                      "resize": {"server": "VERIFY_RESIZE"}, "confirmResize": {"server": w.get("was")}}.get(what, {}))
            return {}
        if method == "GET" and svc == "compute":
            return {"status": w["server"], "ip_address": "10.0.0.50", "flavor": w["flavor"]}
        if method == "GET" and svc == "block":
            return {"status": w["volume"], "size_gb": w["size"]}
        return real(svc, method, path, body, ok)
    monkeypatch.setattr(db.fake, "call", call)
    return db


def seen(d):
    i = d.get(d.url).json()
    return i["status"], i["error"], i["flavor"], i["size_gb"]


def test_a_larger_volume(d):
    assert d.patch(d.url, json={"size_gb": 8}).status_code == 202
    assert d.world["log"] == ["stop", "detach", "extend", "start", "attach"] and seen(d) == ("active", None, "small", 8)


def test_another_flavor(d):
    d.patch(d.url, json={"flavor": "medium"})
    assert d.world["log"] == ["resize", "confirmResize"] and seen(d) == ("active", None, "medium", 5)


def test_both_with_one_stop(d):
    d.patch(d.url, json={"flavor": "medium", "size_gb": 8})
    assert d.world["log"] == ["stop", "detach", "extend", "resize", "confirmResize", "start", "attach"] and seen(d) == ("active", None, "medium", 8)


def test_one_that_is_stopped_stays_so(d):
    d.post(f"{d.url}/stop")
    d.world["log"].clear()
    d.patch(d.url, json={"flavor": "medium", "size_gb": 8})
    assert d.world["log"][-1] == "stop" and (d.world["server"], d.world["volume"]) == ("SHUTOFF", "in-use") and seen(d) == ("stopped", None, "medium", 8)


@pytest.mark.parametrize("step", ["detach", "extend", "resize"])
def test_what_fails_leaves_the_database_running(d, step):
    d.world["fail"] = step
    d.patch(d.url, json={"flavor": "medium", "size_gb": 8})
    status, error, flavor, size = seen(d)
    assert status == "active" and step in error and flavor == "small" and size == (8 if step == "resize" else 5)
    assert (d.world["server"], d.world["volume"]) == ("ACTIVE", "in-use")
    d.world["fail"] = None
    d.patch(d.url, json={"flavor": "medium", "size_gb": 9})
    assert seen(d) == ("active", None, "medium", 9)


@pytest.mark.parametrize("step", ["attach", "start"])
def test_one_that_cannot_be_put_back_can_be_changed_again(d, step):
    d.world["fail"] = step
    d.patch(d.url, json={"size_gb": 8})
    with d.m.SessionLocal() as s:
        srv = s.get(d.m.Instance, d.url.rsplit("/", 1)[1]).server_id
    real, d.fake.call = d.fake.call, lambda *a, **k: {"servers": [{"id": srv, "status": "SHUTOFF"}]}
    d.m.watch()      # it is not just stopped
    d.fake.call = real
    assert seen(d)[0] == "error" and "ask for it again" in seen(d)[1]
    d.world["fail"] = None
    assert d.patch(d.url, json={"size_gb": 8}).status_code == 202      # the same again: the volume has the size already
    assert seen(d) == ("active", None, "small", 8) and (d.world["server"], d.world["volume"]) == ("ACTIVE", "in-use")


def test_an_interrupted_change(d, monkeypatch):
    from tests.database.test_database_ha import silent
    monkeypatch.setattr(d.m, "run_async", lambda *a: None)
    d.patch(d.url, json={"size_gb": 8})
    assert seen(d)[0] == "updating" and d.patch(d.url, json={"size_gb": 9}).status_code == 409 and d.post(f"{d.url}/stop").status_code == 409
    silent(d, d.m.Instance, minutes=5)
    d.m.sweep()
    assert seen(d)[0] == "error" and "again" in seen(d)[1]
    assert d.patch(d.url, json={"size_gb": 8}).status_code == 202


@pytest.mark.parametrize("body,code", [({}, 422), ({"size_gb": 5}, 422), ({"size_gb": 4}, 422), ({"flavor": ""}, 422), ({"size_gb": 8, "x": 1}, 422)])
def test_refused(d, body, code):
    assert d.patch(d.url, json=body).status_code == code and d.world["log"] == []


def test_only_a_vm_with_a_volume_grows(d):
    ct = d.post("/instances", json={"name": "c", "engine": "postgresql", "backend": "container", "network_id": "n1"}).json()["id"]
    assert d.patch(f"/instances/{ct}", json={"flavor": "medium"}).status_code == 422
    with d.m.SessionLocal() as s:
        s.get(d.m.Instance, d.url.rsplit("/", 1)[1]).storage = "local"
        s.commit()
    assert d.patch(d.url, json={"size_gb": 8}).status_code == 422


def test_others(d):
    d.who.update(project_id="p2")
    assert d.patch(d.url, json={"size_gb": 8}).status_code == 404
