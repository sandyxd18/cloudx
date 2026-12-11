"""cloudx volume enable-replication / set-replication / sync-replication / failover / disable-replication (M2 part 5)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli"))

from click.testing import CliRunner  # noqa: E402

from cloudx_cli.commands import storage  # noqa: E402
from cloudx_cli.main import cli  # noqa: E402

URL = "http://volume.test:8004"


def _capture(monkeypatch):
    calls = []

    def api(method, url, profile="default", **kw):
        calls.append((method, url.removeprefix(URL), kw.get("json")))
        return {}
    monkeypatch.setattr(storage, "_api", api)
    monkeypatch.setattr(storage, "DEFAULT_URLS", {"volume": URL})
    return calls


def run(*args, code=0):
    res = CliRunner().invoke(cli, list(args))
    assert res.exit_code == code, res.output
    return res


def test_enable_to_a_node_or_a_type_with_an_interval(monkeypatch):
    calls = _capture(monkeypatch)
    run("volume", "enable-replication", "data", "--target", "comp02")
    run("volume", "enable-replication", "data", "--target-type", "ceph-rbd", "--interval", "15")
    assert calls == [
        ("post", "/volumes/data/enable-replication", {"target": "comp02", "mode": "async"}),
        ("post", "/volumes/data/enable-replication", {"target_type": "ceph-rbd", "interval": 15, "mode": "async"}),
    ]


def test_set_interval_or_none(monkeypatch):
    calls = _capture(monkeypatch)
    run("volume", "set-replication", "data", "--interval", "30")
    run("volume", "set-replication", "data", "--no-interval")
    run("volume", "set-replication", "data", code=2)
    assert calls == [("post", "/volumes/data/set-replication", {"interval": 30}),
                     ("post", "/volumes/data/set-replication", {"interval": None})]


def test_sync_full_and_failover_force(monkeypatch):
    calls = _capture(monkeypatch)
    run("volume", "sync-replication", "data")
    run("volume", "sync-replication", "data", "--full")
    run("volume", "failover", "data", "--force")
    run("volume", "disable-replication", "data")
    assert calls == [("post", "/volumes/data/sync-replication", {"full": False}),
                     ("post", "/volumes/data/sync-replication", {"full": True}),
                     ("post", "/volumes/data/failover?force=true", None),
                     ("post", "/volumes/data/disable-replication", None)]
