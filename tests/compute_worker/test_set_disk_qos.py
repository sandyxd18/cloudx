"""A change to a volume type's limits reaches a disk that is already attached: the compute worker sets the throttle of the
running domain (and of its persistent definition) with libvirt's blkdeviotune."""
import pytest

pytest.importorskip("fastapi")

from services.compute_worker.app import libvirt_driver, volume_manager  # noqa: E402
from services.compute_worker.app import main as worker_main  # noqa: E402

LIVE, CONFIG = 1, 2


class FakeDomain:
    def __init__(self, active=True):
        self.active, self.tunes = active, []

    def isActive(self):
        return self.active

    def setBlockIoTune(self, disk, params, flags):
        self.tunes.append((disk, dict(params), flags))


class FakeConn:
    closed = False

    def close(self):
        self.closed = True


@pytest.fixture
def domain(monkeypatch):
    dom, conn = FakeDomain(), FakeConn()
    monkeypatch.setattr(libvirt_driver, "lookup", lambda name: (conn, dom))
    dom.conn = conn
    return dom


def test_a_running_domain_is_changed_live_and_in_its_saved_definition(domain):
    libvirt_driver.set_disk_iotune("vm-1", "sdb", max_iops=500, max_throughput=20)

    assert domain.tunes == [("sdb", {"total_iops_sec": 500, "total_bytes_sec": 20 * 1024 * 1024}, LIVE | CONFIG)]
    assert domain.conn.closed


def test_a_stopped_domain_only_gets_its_saved_definition_changed(domain):
    domain.active = False
    libvirt_driver.set_disk_iotune("vm-1", "sda", max_iops=100)
    assert domain.tunes[0][2] == CONFIG


@pytest.mark.parametrize("limits", [{}, {"max_iops": None, "max_throughput": None}, {"max_iops": 0, "max_throughput": 0}])
def test_a_removed_limit_is_set_to_zero_which_libvirt_reads_as_unlimited(domain, limits):
    libvirt_driver.set_disk_iotune("vm-1", "sdb", **limits)
    assert domain.tunes[0][1] == {"total_iops_sec": 0, "total_bytes_sec": 0}


def test_only_one_limit_removed_leaves_the_other_in_place(domain):
    libvirt_driver.set_disk_iotune("vm-1", "sdb", max_iops=None, max_throughput=5)
    assert domain.tunes[0][1] == {"total_iops_sec": 0, "total_bytes_sec": 5 * 1024 * 1024}


def test_the_connection_is_closed_when_libvirt_refuses(domain):
    def refuse(*a):
        raise RuntimeError("no such disk")

    domain.setBlockIoTune = refuse
    with pytest.raises(RuntimeError):
        libvirt_driver.set_disk_iotune("vm-1", "sdz", max_iops=1)
    assert domain.conn.closed


def test_the_handler_sets_the_limits_on_the_target_it_is_given(monkeypatch):
    calls = []
    monkeypatch.setattr(worker_main.libvirt_driver, "set_disk_iotune", lambda *a, **k: calls.append((a, k)))

    worker_main.handle_set_disk_qos({"libvirt_domain_name": "vm-1", "volume_id": "v1", "target_dev": "sda",
                                     "max_iops": 300, "max_throughput": None})

    assert calls == [(("vm-1", "sda"), {"max_iops": 300, "max_throughput": None})]


def test_the_handler_works_out_the_device_of_a_data_volume_that_has_none_recorded(monkeypatch):
    calls = []
    monkeypatch.setattr(worker_main.libvirt_driver, "set_disk_iotune", lambda *a, **k: calls.append(a))

    worker_main.handle_set_disk_qos({"libvirt_domain_name": "vm-1", "volume_id": "vol-xyz", "max_iops": 1})

    assert calls == [("vm-1", volume_manager._target_dev("vol-xyz"))]


def test_the_handler_logs_and_goes_on_when_libvirt_fails(monkeypatch):
    def refuse(*a, **k):
        raise RuntimeError("domain not found")

    monkeypatch.setattr(worker_main.libvirt_driver, "set_disk_iotune", refuse)
    worker_main.handle_set_disk_qos({"libvirt_domain_name": "gone", "volume_id": "v1", "target_dev": "sdb"})  # must not raise


def test_a_server_with_no_domain_name_is_skipped(monkeypatch):
    calls = []
    monkeypatch.setattr(worker_main.libvirt_driver, "set_disk_iotune", lambda *a, **k: calls.append(a))
    worker_main.handle_set_disk_qos({"volume_id": "v1", "target_dev": "sdb", "max_iops": 1})
    assert calls == []


def test_the_handler_is_registered():
    assert worker_main.HANDLERS["set_disk_qos"] is worker_main.handle_set_disk_qos
