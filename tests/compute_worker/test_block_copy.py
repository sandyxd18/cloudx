"""Online migration of an attached volume: libvirt's blockCopy mirrors the running guest's disk to the new volume, and when
both are the same the job is pivoted, so the guest writes to the new one. The saved definition is updated to the new source."""
import pytest

pytest.importorskip("fastapi")

from services.compute_worker.app import libvirt_driver  # noqa: E402

LIVE, CONFIG = 1, 2
# values of libvirt-domain.h (virDomainBlockCopyFlags: SHALLOW 1<<0, REUSE_EXT 1<<1, TRANSIENT_JOB 1<<2, SYNCHRONOUS_WRITES 1<<3), read on the lab's libvirt 10
REUSE_EXT, PIVOT, TRANSIENT_JOB = 2, 2, 4


class FakeDomain:
    def __init__(self, progress, active=True, copy_error=None):
        self.progress, self.active, self.copy_error = list(progress), active, copy_error
        self.calls, self.job, self.pivoting = [], False, 0

    def isActive(self):
        return self.active

    def blockCopy(self, disk, dest_xml, params, flags):
        self.calls.append(("blockCopy", disk, dest_xml, dict(params), flags))
        if self.copy_error:
            raise self.copy_error
        self.job = True

    def blockJobInfo(self, disk, flags=0):
        if self.pivoting:
            self.pivoting -= 1
            if not self.pivoting:
                self.job = False
        if not self.job:
            return {}
        if self.pivoting:
            return {"type": 2, "cur": 100, "end": 100, "bandwidth": 0}
        if self.progress:
            cur, end = self.progress.pop(0)
            return {"type": 2, "cur": cur, "end": end, "bandwidth": 0}
        return {"type": 2, "cur": 100, "end": 100, "bandwidth": 0}

    def blockJobAbort(self, disk, flags=0):
        self.calls.append(("blockJobAbort", disk, flags))
        if flags & PIVOT:
            self.pivoting = 2   # the pivot finishes a moment later: the job still shows twice
        else:
            self.job = False

    def updateDeviceFlags(self, xml, flags=0):
        self.calls.append(("updateDeviceFlags", xml, flags))


class FakeConn:
    closed = False

    def close(self):
        self.closed = True


@pytest.fixture
def make(monkeypatch):
    def _make(progress=((10, 100), (100, 100)), **kw):
        dom, conn = FakeDomain(progress, **kw), FakeConn()
        monkeypatch.setattr(libvirt_driver, "lookup", lambda name: (conn, dom))
        dom.conn = conn
        return dom
    return _make


def names(dom):
    return [c[0] for c in dom.calls]


def test_it_copies_to_the_existing_volume_waits_until_it_is_in_sync_then_pivots_and_updates_the_saved_definition(make):
    dom = make()

    libvirt_driver.block_copy("vm-1", "sdb", "/dev/vg/new", poll=0)

    assert names(dom) == ["blockCopy", "blockJobAbort", "updateDeviceFlags"]
    _, disk, dest_xml, params, flags = dom.calls[0]
    assert disk == "sdb" and flags == REUSE_EXT | TRANSIENT_JOB and params == {}
    # TRANSIENT_JOB: libvirt >= 8.2 refuses blockCopy on a persistent domain ('domain is not transient') without it
    assert "dev='/dev/vg/new'" in dest_xml or 'dev="/dev/vg/new"' in dest_xml
    assert dom.calls[1] == ("blockJobAbort", "sdb", PIVOT)
    assert dom.calls[2][2] == CONFIG | LIVE or dom.calls[2][2] == CONFIG   # the saved definition (and the live one is already pivoted)
    assert "/dev/vg/new" in dom.calls[2][1] and "sdb" in dom.calls[2][1]
    assert dom.conn.closed


def test_the_destination_xml_of_a_block_device_has_no_target(make):
    dom = make()

    libvirt_driver.block_copy("vm-1", "sdb", "/dev/vg/new", poll=0)

    assert "<target" not in dom.calls[0][2] and "type=\"raw\"" in dom.calls[0][2].replace("'", '"')


def test_the_destination_xml_of_an_rbd_image_is_a_network_disk(make):
    dom = make()

    libvirt_driver.block_copy("vm-1", "sdb", "rbd:volumes/vol-1", poll=0)

    xml = dom.calls[0][2].replace("'", '"')
    assert 'type="network"' in xml and 'protocol="rbd"' in xml and "volumes/vol-1" in xml and "<target" not in xml


def test_the_limits_of_the_disk_stay_in_the_saved_definition(make):
    dom = make()

    libvirt_driver.block_copy("vm-1", "sdb", "/dev/vg/new", poll=0, max_iops=500, max_throughput=20)

    saved = dom.calls[-1][1]
    assert "total_iops_sec" in saved and "500" in saved


def test_a_job_that_never_gets_in_sync_is_aborted_without_a_pivot_and_reported(make):
    dom = make(progress=[(1, 100)] * 1000)

    with pytest.raises(libvirt_driver.MigrationError, match="did not catch up"):
        libvirt_driver.block_copy("vm-1", "sdb", "/dev/vg/new", poll=0.001, timeout=0.05)

    assert ("blockJobAbort", "sdb", 0) in dom.calls and ("blockJobAbort", "sdb", PIVOT) not in dom.calls
    assert "updateDeviceFlags" not in names(dom) and dom.conn.closed


def test_a_job_that_disappears_is_an_error_and_nothing_is_pivoted(make):
    dom = make(progress=[(1, 100)])
    original = dom.blockJobInfo

    def vanishing(disk, flags=0):
        info = original(disk, flags)
        dom.job = False   # the job ended by itself, e.g. the destination failed
        return info

    dom.blockJobInfo = vanishing

    with pytest.raises(libvirt_driver.MigrationError, match="ended before"):
        libvirt_driver.block_copy("vm-1", "sdb", "/dev/vg/new", poll=0)

    assert "updateDeviceFlags" not in names(dom) and ("blockJobAbort", "sdb", PIVOT) not in dom.calls


def test_blockcopy_refused_by_libvirt_is_raised_and_leaves_no_job_to_abort(make):
    dom = make(copy_error=RuntimeError("target busy"))

    with pytest.raises(RuntimeError, match="target busy"):
        libvirt_driver.block_copy("vm-1", "sdb", "/dev/vg/new", poll=0)

    assert names(dom) == ["blockCopy"] and dom.conn.closed


def test_a_domain_that_is_not_running_is_refused_before_anything_is_copied(make):
    dom = make(active=False)

    with pytest.raises(libvirt_driver.MigrationError, match="not running"):
        libvirt_driver.block_copy("vm-1", "sdb", "/dev/vg/new", poll=0)

    assert dom.calls == []


def test_a_failure_after_the_pivot_is_told_apart_because_the_guest_is_already_on_the_new_volume(make):
    dom = make()
    dom.updateDeviceFlags = lambda xml, flags=0: (_ for _ in ()).throw(RuntimeError("config busy"))

    with pytest.raises(libvirt_driver.AfterPivotError, match="config busy"):
        libvirt_driver.block_copy("vm-1", "sdb", "/dev/vg/new", poll=0)

    assert ("blockJobAbort", "sdb", PIVOT) in dom.calls and dom.conn.closed


def test_a_pivot_that_does_not_finish_is_also_after_the_pivot(make, monkeypatch):
    dom = make()
    dom.blockJobInfo = lambda disk, flags=0: {"cur": 100, "end": 100} if dom.calls and dom.calls[-1][0] == "blockJobAbort" else (
        {"cur": 100, "end": 100})
    monkeypatch.setattr(libvirt_driver, "PIVOT_WAIT_SECONDS", 0.02)

    with pytest.raises(libvirt_driver.AfterPivotError, match="did not finish"):
        libvirt_driver.block_copy("vm-1", "sdb", "/dev/vg/new", poll=0.005)
