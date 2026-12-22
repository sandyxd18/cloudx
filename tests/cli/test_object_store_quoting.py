"""A key or a bucket with a URL character in it (`#`, `?`, `%`, a space) must reach object-store as written: the CLI put it
into the URL unquoted, so `put --key 'a b#c.txt'` stored the key `a b`."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli"))

from click.testing import CliRunner
from cloudx_cli.commands import object_store as osc
from cloudx_cli.main import cli

BASE = osc.DEFAULT_URLS["object-store"]
KEY = "dir/a b#c?d%e.txt"
QUOTED = "dir/a%20b%23c%3Fd%25e.txt"


class _Resp:
    ok = True
    status_code = 200
    headers = {"Content-Length": "4", "Content-Type": "text/plain", "ETag": '"e"', "X-Object-Meta-Colour": "red", "Server": "x"}

    def iter_content(self, size):
        yield b"da"
        yield b"ta"

    def json(self):
        return {"key": "stored"}


PAGES = []


def invoke(monkeypatch, args, tmp_path=None):
    seen = {}

    def fake_http(method):
        def call(url, **kw):
            seen["method"], seen["url"], seen["headers"], seen["body"] = method, url, kw.get("headers"), kw["data"].read() if kw.get("data") else None
            return _Resp()
        return call

    def fake_api(method, url, profile="default", **kw):
        seen["method"], seen["url"], seen["kw"] = method, url, kw
        seen.setdefault("calls", []).append((method, url, kw))
        return PAGES.pop(0) if PAGES else {"objects": []}

    monkeypatch.setattr(osc.requests, "put", fake_http("put"))
    monkeypatch.setattr(osc.requests, "get", fake_http("get"))
    monkeypatch.setattr(osc.requests, "head", fake_http("head"))
    monkeypatch.setattr(osc, "_api", fake_api)
    monkeypatch.setattr(osc, "_headers", lambda profile="default": {"Content-Type": "application/json"})
    res = CliRunner().invoke(cli, ["-o", "json", "object-store", *args])
    assert res.exit_code == 0, res.output
    seen["out"] = res.output
    return seen


def test_put_quotes_the_key_in_the_url_and_sends_the_file_as_the_body(monkeypatch, tmp_path):
    f = tmp_path / "f.txt"
    f.write_text("x")
    seen = invoke(monkeypatch, ["object", "put", "bkt", str(f), "--key", KEY])
    assert seen["url"] == f"{BASE}/buckets/bkt/objects/{QUOTED}"
    assert seen["body"] == b"x" and seen["headers"]["Content-Type"] == "text/plain"


def test_get_quotes_the_key(monkeypatch, tmp_path):
    seen = invoke(monkeypatch, ["object", "get", "bkt", KEY, "--out", str(tmp_path / "o")])
    assert seen["url"] == f"{BASE}/buckets/bkt/objects/{QUOTED}"
    assert (tmp_path / "o").read_bytes() == b"data"


def test_delete_quotes_the_key(monkeypatch):
    seen = invoke(monkeypatch, ["object", "delete", "bkt", KEY])
    assert (seen["method"], seen["url"]) == ("delete", f"{BASE}/buckets/bkt/objects/{QUOTED}")


def test_a_bucket_name_is_one_path_segment(monkeypatch):
    seen = invoke(monkeypatch, ["object", "delete", "b/k#t", "k"])
    assert seen["url"] == f"{BASE}/buckets/b%2Fk%23t/objects/k"


def test_list_prefix_is_sent_as_a_query_parameter(monkeypatch):
    seen = invoke(monkeypatch, ["object", "list", "bkt", "--prefix", "a b&c=d#e"])
    assert seen["url"] == f"{BASE}/buckets/bkt/objects"
    assert seen["kw"]["params"]["prefix"] == "a b&c=d#e"


def test_put_options(monkeypatch, tmp_path):
    f = tmp_path / "f.bin"
    f.write_bytes(b"")
    seen = invoke(monkeypatch, ["object", "put", "bkt", str(f), "--content-type", "a/b", "--meta", "colour=red", "--meta", "x=1=2",
                                "--expires-after", "60", "--no-overwrite"])
    want = {"Content-Type": "a/b", "X-Object-Meta-colour": "red", "X-Object-Meta-x": "1=2", "X-Delete-After": "60", "If-None-Match": "*"}
    assert {k: seen["headers"].get(k) for k in want} == want


def test_list_goes_through_all_pages(monkeypatch):
    PAGES[:] = [{"objects": [{"key": "a"}], "prefixes": ["d/"], "next_marker": "d/"}, {"objects": [{"key": "e"}], "prefixes": [], "next_marker": None}]
    seen = invoke(monkeypatch, ["object", "list", "bkt", "--delimiter", "/"])
    assert [c[2]["params"].get("marker") for c in seen["calls"]] == [None, "d/"]
    assert [o["key"] for o in osc.json.loads(seen["out"])] == ["a", "d/", "e"]


def test_list_stops_at_the_limit(monkeypatch):
    PAGES[:] = [{"objects": [{"key": "a"}, {"key": "b"}], "prefixes": [], "next_marker": "b"}]
    seen = invoke(monkeypatch, ["object", "list", "bkt", "--limit", "2"])
    assert len(seen["calls"]) == 1 and seen["calls"][0][2]["params"]["limit"] == 2


def test_show_copy_and_set(monkeypatch):
    seen = invoke(monkeypatch, ["object", "show", "bkt", KEY])
    assert seen["url"].endswith(QUOTED) and osc.json.loads(seen["out"])["metadata"] == {"colour": "red"}
    seen = invoke(monkeypatch, ["object", "copy", "bkt", KEY, "other"])
    assert (seen["method"], seen["url"]) == ("put", f"{BASE}/buckets/other/objects/{QUOTED}")
    assert seen["kw"]["headers"] == {"X-Copy-From": f"bkt/{QUOTED}", "Content-Type": None}
    seen = invoke(monkeypatch, ["object", "set", "bkt", "k", "--meta", "a=1", "--no-expiry"])
    assert seen["method"] == "patch" and seen["kw"]["json"] == {"metadata": {"a": "1"}, "expires_at": None}


def test_force_and_types(monkeypatch):
    assert invoke(monkeypatch, ["delete", "bkt", "--force"])["kw"]["params"] == {"force": "true"}
    assert "params" not in invoke(monkeypatch, ["delete", "bkt"])["kw"]
    assert invoke(monkeypatch, ["type", "create", "t", "--default"])["kw"]["json"]["is_default"] is True
    seen = invoke(monkeypatch, ["type", "set", "t", "--config", '{"region": "eu"}', "--default"])
    assert (seen["method"], seen["kw"]["json"]) == ("patch", {"config": {"region": "eu"}, "is_default": True})
