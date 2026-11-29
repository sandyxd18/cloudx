"""A domain whose disk file is still locked by another node (an NFS volume of a node that just died: the NFSv4 lease of
the dead client runs out in about 90 s) is started again for a while instead of failing the evacuation at once."""
import pytest

from services.compute_worker.app import libvirt_driver as drv

LOCKED = 'internal error: process exited while connecting to monitor: Failed to get "write" lock\nIs another process using the image [/v/vol.qcow2]?'


class Clock:
    def __init__(self):
        self.t = 0.0

    def monotonic(self):
        return self.t

    def sleep(self, seconds):
        self.t += seconds


@pytest.fixture
def host(monkeypatch):
    seen = {"define": 0, "create": 0, "errors": [], "closed": 0}
    clock = Clock()

    class Domain:
        def create(self):
            seen["create"] += 1
            if seen["errors"]:
                raise RuntimeError(seen["errors"].pop(0))

    class Conn:
        def defineXML(self, xml):
            seen["define"] += 1
            return Domain()

        def close(self):
            seen["closed"] += 1

    monkeypatch.setattr(drv, "connect", lambda: Conn())
    monkeypatch.setattr(drv, "time", clock)
    monkeypatch.setattr(drv, "START_LOCK_WAIT", 60)
    monkeypatch.setattr(drv, "START_LOCK_RETRY", 10)
    seen["clock"] = clock
    return seen


def test_a_locked_disk_is_retried_until_the_lock_is_free(host):
    host["errors"] = [LOCKED, LOCKED]
    drv.define_and_start("<domain/>")
    assert host["create"] == 3 and host["define"] == 1  # defined once, started three times
    assert host["clock"].t == 20 and host["closed"] == 1


def test_a_lock_that_never_frees_fails_with_the_original_error_at_the_end_of_the_window(host):
    host["errors"] = [LOCKED] * 20
    with pytest.raises(RuntimeError, match="Is another process using the image"):
        drv.define_and_start("<domain/>")
    assert host["create"] == 6  # at 0, 10, 20, 30, 40 and 50 seconds; not again at 60
    assert host["closed"] == 1


def test_any_other_start_error_is_not_retried(host):
    host["errors"] = ["internal error: no space left on device"]
    with pytest.raises(RuntimeError, match="no space"):
        drv.define_and_start("<domain/>")
    assert host["create"] == 1 and host["clock"].t == 0


def test_without_a_window_a_locked_disk_fails_at_once(host, monkeypatch):
    monkeypatch.setattr(drv, "START_LOCK_WAIT", 0)
    host["errors"] = [LOCKED]
    with pytest.raises(RuntimeError):
        drv.define_and_start("<domain/>")
    assert host["create"] == 1
