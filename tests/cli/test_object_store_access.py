"""Sharing a bucket, signed URLs, limits and usage from the command line."""
import json

import pytest
from click.testing import CliRunner

from tests.cli.test_object_store_quoting import BASE, cli, osc

EMPTY = {"read": {"projects": [], "users": []}, "write": {"projects": [], "users": []}}


@pytest.fixture
def run(monkeypatch):
    from cloudx_cli.commands import auth

    calls, answers = [], []

    def api(method, url, profile="default", **kw):
        calls.append((method, url, *([kw["json"]] if "json" in kw else [kw["params"]] if "params" in kw else [])))
        return answers.pop(0) if answers else {}
    monkeypatch.setattr(osc, "_api", api)
    monkeypatch.setattr(auth, "_api", api)

    def call(*args, answer=(), code=0):
        calls.clear()
        answers[:] = list(answer)
        res = CliRunner().invoke(cli, ["-o", "json", *args])
        assert res.exit_code == code, res.output
        return res.output
    call.calls = calls
    return call


def test_allow_adds_to_the_list_that_is_there(run):
    there = {"read": {"projects": ["p1"], "users": []}, "write": {"projects": [], "users": ["u9"]}}
    run("object-store", "acl", "allow", "photos", "--read", "--write", "--project", "p2", "--user", "u1", answer=[there])
    url = f"{BASE}/buckets/photos/acl"
    assert run.calls == [("get", url), ("put", url, {"read": {"projects": ["p1", "p2"], "users": ["u1"]}, "write": {"projects": ["p2"], "users": ["u1", "u9"]}})]


def test_deny_takes_away_only_what_is_named(run):
    there = {"read": {"projects": ["p1", "p2"], "users": []}, "write": {"projects": ["p2"], "users": []}}
    run("object-store", "acl", "deny", "photos", "--write", "--project", "p2", answer=[there])
    assert run.calls[1][2] == {"read": {"projects": ["p1", "p2"], "users": []}, "write": {"projects": [], "users": []}}


@pytest.mark.parametrize("args", [("--read",), ("--project", "p")])
def test_allow_needs_to_know_who_and_what(run, args):
    run("object-store", "acl", "allow", "photos", *args, code=2)
    assert run.calls == []


def test_show_and_clear(run):
    out = run("object-store", "acl", "show", "photos", answer=[{**EMPTY, "read": {"projects": ["p1"], "users": ["u1"]}}])
    assert json.loads(out) == [{"permission": "read", "kind": "project", "id": "p1"}, {"permission": "read", "kind": "user", "id": "u1"}]
    run("object-store", "acl", "clear", "photos")
    assert run.calls == [("delete", f"{BASE}/buckets/photos/acl")]


def test_a_signed_url_is_printed_alone_unless_json_is_asked_for(run, monkeypatch):
    signed = {"url": "https://x/signed/b/k?expires=1&signature=s", "method": "PUT", "key": "k", "expires_at": "t"}
    run("object-store", "object", "sign", "photos", "a b", "--method", "put", "--expires-in", "60", answer=[signed])
    assert run.calls == [("post", f"{BASE}/buckets/photos/signed-urls", {"key": "a b", "method": "PUT", "expires_in": 60})]
    monkeypatch.setattr(osc, "_api", lambda *a, **k: signed)
    assert CliRunner().invoke(cli, ["object-store", "object", "sign", "photos", "k"]).output == signed["url"] + "\n"


def test_signed_urls_are_cancelled(run):
    run("object-store", "cancel-signed-urls", "photos")
    assert run.calls == [("delete", f"{BASE}/buckets/photos/signed-urls")]


def test_limits_are_set_and_taken_away(run):
    run("object-store", "set-limits", "photos", "--max-bytes", "10G", "--max-objects", "none")
    assert run.calls == [("patch", f"{BASE}/buckets/photos", {"max_bytes": 10 * 1024 ** 3, "max_objects": None})]
    run("object-store", "set-limits", "photos", "--max-objects", "0")
    assert run.calls[0][2] == {"max_objects": 0}
    run("object-store", "set-limits", "photos", code=2)
    run("object-store", "set-limits", "photos", "--max-bytes", "ten", code=2)


def test_usage_and_shared_buckets(run):
    run("object-store", "usage")
    assert run.calls == [("get", f"{BASE}/usage")]
    run("object-store", "list", "--shared", answer=[{"buckets": []}])
    assert run.calls == [("get", f"{BASE}/buckets", {"shared": "true"})]


def test_the_quota_of_a_project(run):
    run("auth", "project", "quota", "show", "p1")
    assert run.calls[0][0] == "get" and run.calls[0][1].endswith("/projects/p1/quota")
    run("auth", "project", "quota", "set", "p1", "max_buckets=5", "max_object_gb=20")
    assert run.calls[0][0] == "put" and run.calls[0][2] == {"max_buckets": 5, "max_object_gb": 20}
    run("auth", "project", "quota", "set", "p1", "max_buckets=many", code=2)
    run("auth", "project", "quota", "set", "p1", code=2)
    run("auth", "project", "quota", "set", "p1", "buckets=5", code=2)   # auth-api ignores a name it does not know
