"""Rates of counters, and samples that wait for telemetry-api."""
import logging
from types import SimpleNamespace

import pytest

from shared import samples as sm


def test_rates():
    r = sm.Rates()
    assert r.rate("a", 100, 0) is None                 # new: unknown since when it counts
    assert r.rate("a", 400, 30) == 10
    assert r.rate("a", 50, 60) == 0                    # it started again
    assert r.rate("a", 80, 90) == 1
    assert r.rate("a", 90, 90) is None
    r.rate("b", 1, 100)
    r.forget(95)
    assert r.rate("a", 999, 120) is None and r.rate("b", 21, 120) == 1


@pytest.fixture
def api(monkeypatch):
    """telemetry-api: `api.got` has the batches, `api.status` its answer (None: it is away), `api.clock` the time."""
    a = SimpleNamespace(got=[], status=201, clock=1_000_000.0)

    def post(url, json, **kw):
        if a.status is None:
            raise ConnectionError("refused")
        if a.status < 300:
            a.got.append((url, json))

        def check():
            if a.status >= 400:
                raise RuntimeError(f"HTTP {a.status}")
        return SimpleNamespace(status_code=a.status, text="", raise_for_status=check)
    monkeypatch.setattr(sm.requests, "post", post)
    monkeypatch.setattr(sm.catalog, "url", lambda service: "http://telemetry/")
    monkeypatch.setattr(sm.time, "time", lambda: a.clock)
    return a


def test_samples_are_sent_with_the_time_they_were_taken(api):
    s = sm.Samples()
    s.add("server", "s1", "p1", {"cpu_percent": 1.0}, "node1")
    s.add("server", "s2", "p1", {})                    # nothing measured
    api.clock += 60
    assert s.flush() is True
    (url, (one,)), = api.got
    assert url == "http://telemetry/telemetry/samples"
    assert one == {"resource_type": "server", "resource_id": "s1", "project_id": "p1", "host": "node1", "timestamp": "1970-01-12T13:46:40+00:00",
                   "metrics": {"cpu_percent": 1.0}}
    assert s.flush() is True and len(api.got) == 1


@pytest.mark.parametrize("status", [None, 502, 401])
def test_what_cannot_be_sent_waits_for_ten_minutes(api, caplog, status):
    caplog.set_level(logging.INFO, logger="samples")
    s = sm.Samples()
    s.add("server", "old", "p", {"m": 1})
    api.status = status
    for _ in range(3):
        api.clock += 290
        s.add("server", "new", "p", {"m": 1})
        assert s.flush() is False
    api.status = 201
    assert s.flush() is True
    assert [x["resource_id"] for _, batch in api.got for x in batch] == ["new"] * 3
    assert [r.levelname for r in caplog.records] == ["WARNING", "INFO"]     # it says so once


def test_many_go_in_batches_and_what_is_refused_does_not_stop_the_rest(api):
    s = sm.Samples()
    for i in range(sm.BATCH + 1):
        s.add("server", str(i), "p", {"m": 1})
    s.flush()
    assert [len(b) for _, b in api.got] == [sm.BATCH, 1]
    api.status = 422
    s.add("server", "bad", "p", {"m": 1})
    assert s.flush() is True


def test_the_documentation_lists_every_metric():
    from pathlib import Path

    from shared.meters import METERS, RESOURCE_TYPES
    text = (Path(__file__).resolve().parents[2] / "docs" / "telemetry-billing-events.md").read_text()
    assert [n for n in METERS if f"| `{n}` |" not in text] == [] and {m.resource_type for m in METERS.values()} == set(RESOURCE_TYPES)
