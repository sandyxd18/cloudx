"""A Ceph volume's limit is on the RBD image: when its type changes, the worker replaces what the image holds."""
import pytest

from services.block_store_worker.app import main as worker
from services.block_store_worker.app.drivers import ceph


@pytest.fixture
def calls(monkeypatch):
    seen = []
    monkeypatch.setattr(ceph, "clear_qos", lambda image: seen.append(("clear", image)))
    monkeypatch.setattr(ceph, "set_qos", lambda image, max_iops=None, max_throughput_mbps=None: seen.append(("set", image, max_iops, max_throughput_mbps)))
    return seen


def test_the_old_limits_are_cleared_and_the_new_ones_set(calls):
    worker.handle_set_volume_qos({"volume_id": "11111111-2222-3333-4444-555555555555", "max_iops": 900, "max_throughput": 30})

    image = "vol-111111112222333344445555"
    assert calls == [("clear", image), ("set", image, 900, 30)]


def test_removing_both_limits_only_clears(calls):
    worker.handle_set_volume_qos({"volume_id": "11111111-2222-3333-4444-555555555555", "max_iops": None, "max_throughput": 0})
    assert [c[0] for c in calls] == ["clear"]


def test_the_handler_is_registered():
    assert worker.HANDLERS["set_volume_qos"] is worker.handle_set_volume_qos
