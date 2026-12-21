"""vendor_data2.json: the `dynamic` part holds the answers of the targets the operator configured (`name@url`). Each gets the
instance's identity by POST with a shared token in a header; a target that fails leaves its part empty and nothing else."""
import json
import time

import pytest

from services.metadata.app import metadata_service, vendor_data

TOKEN_HEADER = "X-CloudX-Metadata-Token"
INSTANCE = {"uuid": "i-1", "name": "web", "hostname": "web", "project_id": "p1", "instance_type": "small", "fixed_ip": "10.0.0.5",
            "created_at": "2026-12-21T00:00:00", "user_data": "#cloud-config\nsecret: x", "public_keys": {"k": "ssh-rsa AAA"}}


class Reply:
    def __init__(self, body=b'{"ok": true}', status=200):
        self.status_code, self._body = status, body if isinstance(body, bytes) else json.dumps(body).encode()

    def iter_content(self, size):
        for i in range(0, len(self._body), size):
            yield self._body[i:i + size]

    def close(self):
        pass


@pytest.fixture
def web(monkeypatch):
    """Settings and a fake network: `web.answer[url]` is a Reply, an exception to raise or a callable."""
    for key in list(__import__("os").environ):
        if key.startswith("METADATA_VENDOR_DATA2"):
            monkeypatch.delenv(key)
    vendor_data._cache.clear()
    state = type("Web", (), {})()
    state.calls, state.answer, state.clock = [], {}, [1000.0]

    def post(url, json=None, headers=None, timeout=None, allow_redirects=True, stream=False, **kw):
        state.calls.append({"url": url, "json": json, "headers": headers or {}, "timeout": timeout, "redirects": allow_redirects})
        reply = state.answer.get(url, Reply())
        if isinstance(reply, Exception):
            raise reply
        return reply() if callable(reply) else reply

    monkeypatch.setattr(vendor_data.requests, "post", post)
    monkeypatch.setattr(vendor_data, "_now", lambda: state.clock[0])
    state.set = lambda **env: [monkeypatch.setenv(f"METADATA_VENDOR_DATA2_{k.upper()}", str(v)) for k, v in env.items()]
    return state


def dynamic(metadata=INSTANCE):
    return metadata_service.vendor_data2_json(metadata)["dynamic"]


def test_without_targets_the_answer_is_what_it_was(web):
    out = metadata_service.vendor_data2_json(INSTANCE)
    assert set(out) == {"static", "dynamic"} and set(out["dynamic"]) == {"instance-identity"}
    assert web.calls == []


def test_a_target_gets_the_identity_and_its_answer_goes_under_its_name(web):
    web.set(targets="billing@https://billing.example/hook", token="s3cret")
    web.answer["https://billing.example/hook"] = Reply({"plan": "gold"})

    out = dynamic()

    assert out["billing"] == {"plan": "gold"} and out["instance-identity"]["uuid"] == "i-1"
    call = web.calls[0]
    assert call["headers"][TOKEN_HEADER] == "s3cret" and call["redirects"] is False
    assert call["json"]["uuid"] == "i-1" and call["json"]["project_id"] == "p1" and call["json"]["fixed_ip"] == "10.0.0.5"


def test_what_the_guest_keeps_private_is_not_sent(web):
    web.set(targets="a@http://a.example/x")
    dynamic()
    assert not {"user_data", "public_keys", "vendor_data"} & set(web.calls[0]["json"])


def test_without_a_token_no_header_is_sent(web):
    web.set(targets="a@http://a.example/x")
    dynamic()
    assert TOKEN_HEADER not in web.calls[0]["headers"]


@pytest.mark.parametrize("answer", [Reply(status=500), Reply(b"not json"), Reply([1, 2]), Reply(b'"text"'), Reply(b"x" * 200_000),
                                    Reply(status=302), ConnectionError("down"), TimeoutError("slow")])
def test_a_target_that_fails_leaves_its_part_empty_and_the_rest_alone(web, answer):
    web.set(targets="bad@http://bad.example/x,good@http://good.example/x")
    web.answer["http://bad.example/x"] = answer
    web.answer["http://good.example/x"] = Reply({"fine": 1})

    out = dynamic()

    assert out["bad"] == {} and out["good"] == {"fine": 1} and out["instance-identity"]["uuid"] == "i-1"


def test_a_slow_target_does_not_hold_the_guest_back(web):
    web.set(targets="slow@http://slow.example/x,fast@http://fast.example/x", timeout="0.2")
    web.answer["http://slow.example/x"] = lambda: (time.sleep(1.5), Reply({"late": 1}))[1]
    web.answer["http://fast.example/x"] = Reply({"fast": 1})

    started = time.monotonic()
    out = dynamic()

    assert time.monotonic() - started < 1.0
    assert out["slow"] == {} and out["fast"] == {"fast": 1}
    assert web.calls[0]["timeout"] is not None


@pytest.mark.parametrize("targets", ["nourl", "@http://x", "a@", "a@ftp://x/y", "a@file:///etc/passwd", "bad name@http://x/y",
                                     "instance-identity@http://x/y", "../x@http://x/y", "a@http://x/y,a@http://z/y"])
def test_bad_entries_are_ignored_with_a_warning_and_a_repeated_name_counts_once(web, targets, caplog):
    web.set(targets=targets)
    parsed = vendor_data.targets()
    assert len(parsed) <= 1 and (len(parsed) == 0 or parsed[0].name == "a" and parsed[0].url == "http://x/y")
    if "," not in targets:
        assert parsed == [] and "ignored" in caplog.text


def test_an_answer_is_kept_for_a_while_and_a_failure_for_less(web):
    web.set(targets="a@http://a.example/x,b@http://b.example/x", cache=60)
    web.answer["http://b.example/x"] = ConnectionError("down")

    dynamic(); dynamic()
    assert len(web.calls) == 2                      # one call per target, the second request came from the cache
    web.clock[0] += 15
    dynamic()
    assert [c["url"] for c in web.calls[2:]] == ["http://b.example/x"]   # the failure was kept for 10 s only
    web.clock[0] += 61
    dynamic()
    assert len(web.calls) == 5 and web.calls[-2]["url"] != web.calls[-1]["url"]


def test_each_instance_has_its_own_cache(web):
    web.set(targets="a@http://a.example/x")
    dynamic(); dynamic({**INSTANCE, "uuid": "i-2"})
    assert [c["json"]["uuid"] for c in web.calls] == ["i-1", "i-2"]


def test_the_cache_is_off_with_zero(web):
    web.set(targets="a@http://a.example/x", cache=0)
    dynamic(); dynamic()
    assert len(web.calls) == 2


def test_the_cache_does_not_grow_without_end_and_pruning_survives_other_requests(web, monkeypatch):
    web.set(targets="a@http://a.example/x")
    monkeypatch.setattr(vendor_data, "CACHE_LIMIT", 5)
    for n in range(8):
        dynamic({**INSTANCE, "uuid": f"i-{n}"})
        web.clock[0] += 100                         # every earlier answer is out of date by the next request
    assert len(vendor_data._cache) <= 5

