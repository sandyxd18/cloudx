"""A stack waits until a server says that it is ready; keys and secrets; ports."""
import json

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from services.orchestration.app import engine as eng
from tests.orchestration.test_stack_language import drift
from tests.orchestration.test_stack_safety import SRV, changed, cloud, nested, stack  # noqa: F401
from tests.orchestration.test_stacks import A, stk  # noqa: F401

HANDLE = {"type": "OS::Heat::WaitConditionHandle"}


def wait(**props):
    return {"type": "OS::Heat::WaitCondition", "properties": {"handle": {"get_resource": "h"}, "timeout": 60, **props}, "depends_on": ["vm"]}


def told(**props):
    """A server that gets the address in its user_data."""
    vm = {**SRV, "properties": {**SRV["properties"], "user_data": {"str_replace": {"template": "#!/bin/sh\nnotify", "params": {"notify": {"get_attr": ["h", "curl_cli"]}}}}}}
    return {**stack(h=HANDLE, vm=vm, w=wait(**props)), "outputs": {"said": {"value": {"get_attr": ["w", "data"]}}}}


@pytest.fixture
def hook(cloud, monkeypatch):  # noqa: F811
    """`cloud.boot(url)`: what a server does when it starts."""
    monkeypatch.setattr(cloud.s.signals.catalog, "public_url", lambda s: "https://cloud:8013")
    app = FastAPI()
    app.include_router(cloud.s.router)
    cloud.http = TestClient(app)
    cloud.boot = lambda url: None
    real = cloud.call

    def call(svc, method, path, body=None, *a, **k):
        got = real(svc, method, path, body, *a, **k)
        if (method, path) == ("POST", "/servers") and "https://" in body.get("user_data", ""):
            cloud.boot(body["user_data"].split()[-1].removeprefix("https://cloud:8013"))
        return got
    monkeypatch.setattr(cloud, "call", call)
    return cloud


def test_the_stack_is_complete_when_the_signal_has_come(hook):
    hook.boot = lambda url: hook.http.post(url, json={"status": "SUCCESS", "data": {"ip": 1}, "id": "web"})
    assert hook.create(told()) == "CREATE_COMPLETE"
    assert json.loads(hook.s.show_stack(A, "web", hook.db)["stack"]["outputs"]["said"]) == {"web": '{"ip": 1}'}
    assert {r for r, _ in drift(hook).values()} == {"IN_SYNC"}
    hook.delete()
    assert hook.left() == [] and hook.db.query(hook.s.Handle).count() == hook.db.query(hook.s.Signal).count() == 0


def test_a_failure_ends_it_at_once(hook):
    hook.boot = lambda url: hook.http.post(url, json={"status": "FAILURE", "reason": "no disk"})
    assert hook.create(told()) == "ROLLBACK_COMPLETE" and "no disk" in hook.why() and hook.left() == []
    assert hook.db.query(hook.s.Handle).count() == 0


def test_time_and_number(hook, monkeypatch):
    monkeypatch.setattr(eng.time, "monotonic", iter(range(0, 10 ** 6, 40)).__next__)
    hook.boot = lambda url: hook.http.post(url)
    assert hook.create(told(count=2)) == "ROLLBACK_COMPLETE" and "1 of 2 signals came in 60 seconds" in hook.why()
    monkeypatch.undo()


def test_several_signals(hook):
    hook.boot = lambda url: [hook.http.post(url, content=b"") for _ in range(2)] + [hook.http.post(url, content=b'{"id": "2"}')]
    assert hook.create(told(count=2)) == "CREATE_COMPLETE"
    assert set(json.loads(hook.s.show_stack(A, "web", hook.db)["stack"]["outputs"]["said"])) == {"1", "2"}


def test_what_the_address_takes(hook):
    got = {}

    def boot(url):
        p = lambda **k: hook.http.post(url, **k).status_code  # noqa: E731
        got.update(ok=p(), form=p(data='{"status": "SUCCESS"}', headers={"Content-Type": "application/x-www-form-urlencoded"}), bad=p(json={"status": "DONE"}), nul=p(json={"id": "n1", "data": "a\x00b"}), text=p(content=b"hello"),
                   long=p(json={"data": "x" * 5000}), huge=p(content=b"x" * 20000), get=hook.http.get(url).status_code, wrong=hook.http.post(url + "x").status_code)
        got["many"] = {p(json={"id": f"n{i}"}) for i in range(98)}
        got["full"], got["again"] = p(json={"id": "one more"}), p(json={"id": "n1"})
    hook.boot = boot
    assert hook.create(told()) == "CREATE_COMPLETE"
    assert got == {"ok": 200, "form": 200, "bad": 400, "nul": 200, "text": 400, "long": 413, "huge": 413, "get": 405, "wrong": 404, "many": {200}, "full": 409, "again": 200}


def test_the_handle_of_another_project_is_none(hook):
    hid, _ = hook.s.signals.new("p2")
    assert hook.create(stack(w={"type": "OS::Heat::WaitCondition", "properties": {"handle": hid}})) == "ROLLBACK_COMPLETE" and "of this project" in hook.why()


def test_it_can_be_cancelled(hook):
    hook.boot = lambda url: hook.s.stack_action(A, "web", type("R", (), {"headers": {"Authorization": "x"}})(), hook.db, {"cancel": None})
    assert hook.create(told()) == "ROLLBACK_COMPLETE" and "cancelled" in hook.why()


@pytest.mark.parametrize("props", [{"timeout": 0}, {"timeout": 50000}, {"count": "x"}, {"count": 101}])
def test_limits(hook, props):
    assert hook.create(told(**props)) == "ROLLBACK_COMPLETE" and "is 1 to" in hook.why()


def test_a_failure_elsewhere_ends_the_wait(hook, monkeypatch):
    monkeypatch.setattr(eng, "WIDTH", 5)
    monkeypatch.setattr(eng, "POLL", .01)
    hook.sick = {"other"}
    t = told()
    t["resources"]["other"] = {**SRV, "properties": {**SRV["properties"], "name": "other"}, "depends_on": ["vm"]}
    assert hook.create(t) == "ROLLBACK_COMPLETE" and "other" in hook.why() and hook.left() == []


# ---- secrets ----

SECRET = {"type": "OS::Barbican::Secret", "properties": {"name": "db", "payload": {"get_param": "pw"}}}
PW = {"pw": {"type": "string", "hidden": True}}


@pytest.fixture
def vault(cloud, monkeypatch):  # noqa: F811
    real = cloud.call

    def call(svc, method, path, body=None, *a, **k):
        if path.startswith(("/secrets", "/orders", "/containers")):
            assert svc == "secret"
        got = real(svc, method, path, body, *a, **k)
        if (method, path) == ("POST", "/orders"):
            rsa = body["type"] == "asymmetric"
            parts = [real(svc, "POST", "/secrets", {"name": n})["id"] for n in (("public_key", "private_key") if rsa else ("key",))]
            box = real(svc, "POST", "/containers", {"secret_refs": [{"name": n, "secret_ref": i} for n, i in zip(("public_key", "private_key"), parts)]})["id"] if rsa else None
            got.update(status="ACTIVE", secret_ref=None if rsa else parts[0], container_ref=box)
            return {"id": got["id"], "order_ref": got["id"]}
        return got
    monkeypatch.setattr(cloud, "call", call)
    return cloud


def rows(c):
    c.db.expire_all()
    s, r = c.s.Stack, c.s.StackResource
    return " ".join(str(getattr(x, k)) for x in [*c.db.query(s), *c.db.query(r)] for k in ("template", "properties", "attributes", "outputs", "run_input") if hasattr(x, k))


def test_the_text_of_a_secret_is_not_written_down(vault):
    t = {"parameters": PW, **stack(s=SECRET), "outputs": {"id": {"value": {"get_resource": "s"}}}}
    assert vault.create(t, parameters={"pw": "geheim-1"}) == "CREATE_COMPLETE"
    assert vault.things["secrets-1"]["payload"] == "geheim-1" and vault.things["secrets-1"]["secret_type"] == "opaque"
    assert "geheim" not in rows(vault) and "geheim" not in json.dumps(eng.preview(eng.load(t), {"pw": "geheim-1"}))
    assert vault.update(t, parameters={"pw": "geheim-1"}) == "UPDATE_COMPLETE" and vault.left() == ["secrets-1"]
    assert vault.update(t, parameters={"pw": "******"}) == "UPDATE_COMPLETE" and vault.left() == ["secrets-1"]
    assert vault.update(t, parameters={"pw": "geheim-2"}) == "UPDATE_COMPLETE" and vault.left() == ["secrets-2"]
    assert vault.things["secrets-2"]["payload"] == "geheim-2" and "geheim" not in rows(vault)
    vault.delete()
    assert vault.left() == []


def test_a_generated_password_goes_into_a_secret(vault):
    t = stack(r={"type": "OS::Heat::RandomString"}, s={"type": "OS::Barbican::Secret", "properties": {"payload": {"get_attr": ["r", "value"]}}})
    assert vault.create(t) == "CREATE_COMPLETE" and len(vault.things["secrets-1"]["payload"]) == 32
    assert vault.update({**t, "description": "x"}) == "UPDATE_COMPLETE" and vault.left() == ["secrets-1"]


@pytest.mark.parametrize("payload", ["plain", {"get_param": "open"}, {"list_join": ["", ["a", "b"]]}])
def test_a_secret_in_the_template_is_refused(vault, payload):
    with pytest.raises(eng.TemplateError, match="hidden"):
        eng.load({"parameters": {"open": {"type": "string", "default": "x"}}, **stack(s={"type": "OS::Barbican::Secret", "properties": {"payload": payload}})})


def test_a_refusal_does_not_repeat_the_text(monkeypatch):
    class R:
        status_code, text, content = 422, "geheim", b"x"
        json = staticmethod(lambda: {"detail": [{"loc": ["body", "payload"], "msg": "too long", "input": "geheim"}]})
    monkeypatch.setattr(eng.requests, "request", lambda *a, **k: R())
    monkeypatch.setattr(eng.catalog, "url", lambda s: "http://x")
    with pytest.raises(eng.ResourceFailure) as e:
        eng.Api("Bearer t").call("secret", "POST", "/secrets", {"payload": "geheim"})
    assert "payload: too long" in str(e.value) and "geheim" not in str(e.value)


@pytest.mark.parametrize("kind, n", [("key", 1), ("asymmetric", 2)])
def test_a_key_that_nobody_sees(vault, kind, n):
    t = {**stack(k={"type": "OS::Barbican::Order", "properties": {"type": kind, "bit_length": 256}}),
         "outputs": {"key": {"value": {"get_attr": ["k", "secret_ref" if kind == "key" else "private_key_ref"]}}}}
    assert vault.create(t) == "CREATE_COMPLETE" and len(vault.left("secrets")) == n
    assert vault.s.show_stack(A, "web", vault.db)["stack"]["outputs"]["key"] in vault.left("secrets")
    with pytest.raises(HTTPException) as e:
        vault.update(changed(t, "k", bit_length=128))
    assert e.value.status_code == 400 and "delete the one" in e.value.detail
    vault.delete()
    assert vault.left() == []


# ---- ports ----

def test_a_server_with_a_port_of_the_stack(cloud):  # noqa: F811
    port = {"type": "OS::Neutron::Port", "properties": {"network": {"get_resource": "net"}, "fixed_ips": [{"subnet": {"get_resource": "sub"}, "ip_address": "10.0.0.9"}], "security_groups": ["web"]}}
    t = stack(vm={"type": "OS::Nova::Server", "properties": {"name": "vm", "image": "i", "flavor": "f", "networks": ["other", {"port": {"get_resource": "p"}}]}}, p=port,
              net={"type": "OS::Neutron::Net"}, sub={"type": "OS::Neutron::Subnet", "properties": {"network": {"get_resource": "net"}, "cidr": "10.0.0.0/24"}})
    assert cloud.create(t) == "CREATE_COMPLETE"
    sent = {p: b for m, p, b in cloud.log if m == "POST"}
    assert sent["/ports"]["fixed_ips"] == [{"subnet_id": "subnets-2", "ip_address": "10.0.0.9"}] and sent["/ports"]["security_group_ids"] == ["web"]
    assert (sent["/servers"]["network"], sent["/servers"]["networks"]) == ("other", [{"port": "ports-3"}])
    assert cloud.update(changed(t, "p", security_groups=["db"], dns_name="a")) == "UPDATE_COMPLETE" and cloud.left("ports") == ["ports-3"]
    assert [(m, p, b) for m, p, b in cloud.log if p.startswith("/ports/") and m != "GET"] == [
        ("PATCH", "/ports/ports-3", {"dns_name": "a"}), ("POST", "/ports/ports-3/security-groups", {"security_group_ids": ["db"]})]
    with pytest.raises(HTTPException) as e:   # another address is another port, and the server uses this one
        cloud.update(changed(t, "p", fixed_ips=[]))
    assert e.value.status_code == 400 and "'vm'" in e.value.detail
    cloud.delete()
    gone = [p.split("/")[1] for m, p, _ in cloud.log if m == "DELETE"]
    assert gone == ["servers", "ports", "subnets", "networks"]
