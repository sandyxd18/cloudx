"""Online migration of an attached volume: libvirt's blockCopy mirrors the running guest's disk to the new volume, and when
both are the same the job is pivoted, so the guest writes to the new one. The saved definition is updated to the new source."""
import pytest

pytest.importorskip("fastapi")

from services.compute_worker.app import libvirt_driver  # noqa: E402

LIVE, CONFIG = 1, 2
# values of libvirt-domain.h (virDomainBlockCopyFlags: SHALLOW 1<<0, REUSE_EXT 1<<1, TRANSIENT_JOB 1<<2, SYNCHRONOUS_WRITES 1<<3), read on the lab's libvirt 10
REUSE_EXT, PIVOT, TRANSIENT_JOB = 2, 2, 4


DOMAIN_XML = """<domain type='kvm'><name>vm-1</name><devices/>
  <seclabel type='dynamic' model='apparmor' relabel='yes'><label>libvirt-x</label><imagelabel>libvirt-x</imagelabel></seclabel>
  <seclabel type='dynamic' model='dac' relabel='yes'><label>+64055:+993</label><imagelabel>+64055:+993</imagelabel></seclabel></domain>"""
NO_DAC_XML = "<domain type='kvm'><name>vm-1</name><devices/></domain>"


class FakeDomain:
    def __init__(self, progress, active=True, copy_error=None, xml=DOMAIN_XML, stale_job_type=None):
        self.progress, self.active, self.copy_error, self.xml = list(progress), active, copy_error, xml
        self.calls, self.job, self.pivoting = [], stale_job_type is not None, 0
        self.job_type = stale_job_type or 2   # a job left by an earlier run: type 2 is a copy, 1 a pull, 4 an active commit

    def XMLDesc(self, flags=0):
        return self.xml

    def isActive(self):
        return self.active

    def blockCopy(self, disk, dest_xml, params, flags):
        self.calls.append(("blockCopy", disk, dest_xml, dict(params), flags))
        if self.copy_error:
            raise self.copy_error
        if self.job:
            raise RuntimeError("block copy still active: disk 'sdb' already has an active block job")
        self.job = True

    def blockJobInfo(self, disk, flags=0):
        if self.pivoting:
            self.pivoting -= 1
            if not self.pivoting:
                self.job = False
        if not self.job:
            return {}
        if self.pivoting:
            return {"type": self.job_type, "cur": 100, "end": 100, "bandwidth": 0}
        if self.progress:
            cur, end = self.progress.pop(0)
            return {"type": self.job_type, "cur": cur, "end": end, "bandwidth": 0}
        return {"type": self.job_type, "cur": 100, "end": 100, "bandwidth": 0}

    def blockJobAbort(self, disk, flags=0):
        self.calls.append(("blockJobAbort", disk, flags))
        if flags & PIVOT:
            self.pivoting = 2   # the pivot finishes a moment later: the job still shows twice
        else:
            self.job = False

    def updateDeviceFlags(self, xml, flags=0):
        self.calls.append(("updateDeviceFlags", xml, flags))

    def setBlockIoTune(self, disk, params, flags=0):
        self.calls.append(("setBlockIoTune", disk, dict(params), flags))
        if getattr(self, "iotune_error", None):
            raise self.iotune_error


class FakeConn:
    closed = False

    def close(self):
        self.closed = True


@pytest.fixture(autouse=True)
def no_real_chown(monkeypatch):
    monkeypatch.setattr(libvirt_driver.os, "chown", lambda *a: None)   # the handover to the guest's user is tested by its own tests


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

    assert names(dom) == ["blockCopy", "blockJobAbort", "setBlockIoTune", "updateDeviceFlags"]
    _, disk, dest_xml, params, flags = dom.calls[0]
    assert disk == "sdb" and flags == REUSE_EXT | TRANSIENT_JOB and params == {}
    # TRANSIENT_JOB: libvirt >= 8.2 refuses blockCopy on a persistent domain ('domain is not transient') without it
    assert "dev='/dev/vg/new'" in dest_xml or 'dev="/dev/vg/new"' in dest_xml
    assert dom.calls[1] == ("blockJobAbort", "sdb", PIVOT)
    assert dom.calls[3][2] == CONFIG | LIVE or dom.calls[3][2] == CONFIG   # the saved definition (and the live one is already pivoted)
    assert "/dev/vg/new" in dom.calls[3][1] and "sdb" in dom.calls[3][1]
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
    dom.blockJobInfo = lambda disk, flags=0: {"type": 2, "cur": 100, "end": 100} if dom.calls else {}   # a job once the copy started, never ending
    monkeypatch.setattr(libvirt_driver, "PIVOT_WAIT_SECONDS", 0.02)

    with pytest.raises(libvirt_driver.AfterPivotError, match="did not finish"):
        libvirt_driver.block_copy("vm-1", "sdb", "/dev/vg/new", poll=0.005)


def test_a_block_destination_is_given_to_the_domains_dac_user_before_the_copy_starts(make, monkeypatch):
    # on the lab libvirt refused an iSCSI device owned by root:disk with "Setting different DAC user or group ... already in use"
    # and accepted it once it already belonged to the domain's image label, so the device is handed over first
    order = []
    dom = make()
    monkeypatch.setattr(libvirt_driver.os, "chown", lambda path, uid, gid: order.append(("chown", path, uid, gid)))
    original = dom.blockCopy
    dom.blockCopy = lambda *a, **k: (order.append(("blockCopy",)), original(*a, **k))[1]

    libvirt_driver.block_copy("vm-1", "sdb", "/dev/vg/new", poll=0)

    assert order[0] == ("chown", "/dev/vg/new", 64055, 993) and order[1] == ("blockCopy",)


def test_a_symlinked_destination_is_chowned_through_to_the_device(make, monkeypatch, tmp_path):
    device = tmp_path / "sdc"
    device.write_text("")
    link = tmp_path / "by-path-link"
    link.symlink_to(device)
    chowned = []
    make()
    monkeypatch.setattr(libvirt_driver, "_disk_path_type", lambda path: "block")
    monkeypatch.setattr(libvirt_driver.os, "chown", lambda path, uid, gid: chowned.append(path))

    libvirt_driver.block_copy("vm-1", "sdb", str(link), poll=0)

    assert chowned == [str(device)]


def test_an_rbd_destination_is_not_chowned(make, monkeypatch):
    chowned = []
    make()
    monkeypatch.setattr(libvirt_driver.os, "chown", lambda *a: chowned.append(a))

    libvirt_driver.block_copy("vm-1", "sdb", "rbd:volumes/vol-1", poll=0)

    assert chowned == []


def test_a_domain_without_a_dac_label_is_copied_without_a_chown(make, monkeypatch):
    chowned = []
    dom = make(xml=NO_DAC_XML)
    monkeypatch.setattr(libvirt_driver.os, "chown", lambda *a: chowned.append(a))

    libvirt_driver.block_copy("vm-1", "sdb", "/dev/vg/new", poll=0)

    assert chowned == [] and names(dom)[0] == "blockCopy"


def test_a_chown_that_fails_stops_before_any_copy_and_closes_the_connection(make, monkeypatch):
    dom = make()

    def refuse(path, uid, gid):
        raise PermissionError("not permitted")

    monkeypatch.setattr(libvirt_driver.os, "chown", refuse)

    with pytest.raises(libvirt_driver.MigrationError, match="/dev/vg/new"):
        libvirt_driver.block_copy("vm-1", "sdb", "/dev/vg/new", poll=0)

    assert names(dom) == [] and dom.conn.closed


def test_a_copy_job_left_by_a_worker_that_died_is_cancelled_before_the_new_copy_starts(make):
    dom = make(progress=((100, 100), (10, 100), (100, 100)), stale_job_type=2)

    libvirt_driver.block_copy("vm-1", "sdb", "/dev/vg/new", poll=0)

    assert names(dom) == ["blockJobAbort", "blockCopy", "blockJobAbort", "setBlockIoTune", "updateDeviceFlags"]
    assert dom.calls[0] == ("blockJobAbort", "sdb", 0)   # not a pivot: the guest keeps the disk it has


def test_a_job_that_is_not_a_copy_is_not_ours_to_cancel(make):
    dom = make(stale_job_type=1)

    with pytest.raises(libvirt_driver.MigrationError, match="block job"):
        libvirt_driver.block_copy("vm-1", "sdb", "/dev/vg/new", poll=0)

    assert names(dom) == [] and dom.conn.closed


def test_the_source_of_a_disk_is_read_from_the_running_domain(make):
    make(xml="""<domain type='kvm'><name>vm-1</name><devices>
      <disk type='block' device='disk'><source dev='/dev/vg/old'/><target dev='sda' bus='scsi'/></disk>
      <disk type='network' device='disk'><source protocol='rbd' name='volumes/vol-9'/><target dev='sdb' bus='scsi'/></disk>
      <disk type='file' device='cdrom'><source file='/x/seed.iso'/><target dev='hda' bus='ide'/></disk></devices></domain>""")

    assert libvirt_driver.disk_source("vm-1", "sda") == "/dev/vg/old"
    assert libvirt_driver.disk_source("vm-1", "sdb") == "rbd:volumes/vol-9"
    assert libvirt_driver.disk_source("vm-1", "sdz") is None


def test_the_caller_is_told_when_the_copy_is_in_sync_before_the_pivot(make):
    dom = make()
    seen = []

    libvirt_driver.block_copy("vm-1", "sdb", "/dev/vg/new", poll=0, on_pivot=lambda: seen.append(list(names(dom))))

    assert seen == [["blockCopy"]]   # before the pivot


def test_when_the_caller_cannot_note_the_pivot_the_copy_is_aborted_without_one(make):
    dom = make()

    def broken():
        raise OSError("disk full")

    with pytest.raises(OSError):
        libvirt_driver.block_copy("vm-1", "sdb", "/dev/vg/new", poll=0, on_pivot=broken)

    assert [c for c in dom.calls if c[0] == "blockJobAbort"] == [("blockJobAbort", "sdb", 0)]


def test_saving_a_disk_writes_the_definition_only(make):
    dom = make()

    libvirt_driver.save_disk("vm-1", "sda", "/dev/vg/new")

    [(_, xml, flags)] = [c for c in dom.calls if c[0] == "updateDeviceFlags"]
    assert flags == CONFIG and "/dev/vg/new" in xml and 'dev="sda"' in xml and dom.conn.closed


# A cancel stops the copy before the pivot and only then: the guest stays on its old disk, like any failure before the pivot.

def test_a_cancel_during_the_copy_aborts_the_job_without_a_pivot(make):
    dom = make(progress=[(10, 100)] * 50)
    asked = []

    def should_stop():
        asked.append(1)
        return len(asked) >= 3

    with pytest.raises(libvirt_driver.MigrationCancelled):
        libvirt_driver.block_copy("vm-1", "sdb", "/dev/vg/new", poll=0, should_stop=should_stop)

    assert ("blockJobAbort", "sdb", 0) in dom.calls and ("blockJobAbort", "sdb", PIVOT) not in dom.calls
    assert "updateDeviceFlags" not in names(dom) and dom.conn.closed


def test_a_cancel_that_comes_when_the_copy_is_in_sync_still_stops_before_the_pivot(make):
    dom = make(progress=[(100, 100)])
    noted = []

    with pytest.raises(libvirt_driver.MigrationCancelled):
        libvirt_driver.block_copy("vm-1", "sdb", "/dev/vg/new", poll=0, should_stop=lambda: True,
                                  on_pivot=lambda: noted.append(1))

    assert noted == [] and ("blockJobAbort", "sdb", PIVOT) not in dom.calls


def test_once_the_pivot_is_noted_a_cancel_is_not_asked_any_more(make):
    dom = make()
    state = {"pivot": False}

    def should_stop():
        assert not state["pivot"], "asked after on_pivot"
        return False

    libvirt_driver.block_copy("vm-1", "sdb", "/dev/vg/new", poll=0, should_stop=should_stop,
                              on_pivot=lambda: state.update(pivot=True))

    assert ("blockJobAbort", "sdb", PIVOT) in dom.calls


def test_a_cancelled_copy_is_a_migration_error_but_not_after_the_pivot():
    assert issubclass(libvirt_driver.MigrationCancelled, libvirt_driver.MigrationError)
    assert not issubclass(libvirt_driver.MigrationCancelled, libvirt_driver.AfterPivotError)


# After a pivot libvirt keeps the <iotune> of the old disk on the running guest: a Ceph disk (no libvirt throttle, its limits
# are on the image) handed the new LVM disk no limit until the next start, and an LVM disk handed a Ceph one a second throttle
# on top of the image's. The live throttle is set for the destination right after the pivot.

def iotune_calls(dom):
    return [c for c in dom.calls if c[0] == "setBlockIoTune"]


def test_after_the_pivot_an_lvm_destination_gets_the_volume_types_limits_live(make):
    dom = make()

    libvirt_driver.block_copy("vm-1", "sda", "/dev/vg/new", poll=0, max_iops=3000, max_throughput=125)

    assert iotune_calls(dom) == [("setBlockIoTune", "sda", {"total_iops_sec": 3000, "total_bytes_sec": 125 * 1024 * 1024}, LIVE)]
    assert names(dom).index("setBlockIoTune") > names(dom).index("blockJobAbort")


def test_after_the_pivot_an_rbd_destination_runs_without_a_libvirt_throttle(make):
    dom = make()

    libvirt_driver.block_copy("vm-1", "sda", "rbd:volumes/vol-1", poll=0, max_iops=3000, max_throughput=125)

    assert iotune_calls(dom) == [("setBlockIoTune", "sda", {"total_iops_sec": 0, "total_bytes_sec": 0}, LIVE)]


def test_a_volume_type_without_limits_clears_the_old_disks_throttle(make):
    dom = make()

    libvirt_driver.block_copy("vm-1", "sdb", "/dev/vg/new", poll=0)

    assert iotune_calls(dom) == [("setBlockIoTune", "sdb", {"total_iops_sec": 0, "total_bytes_sec": 0}, LIVE)]


def test_a_throttle_that_cannot_be_set_does_not_fail_the_migration(make, caplog):
    dom = make()
    dom.iotune_error = RuntimeError("unsupported")

    libvirt_driver.block_copy("vm-1", "sdb", "/dev/vg/new", poll=0, max_iops=500)

    assert "updateDeviceFlags" in names(dom)
    assert "throttle" in caplog.text and "sdb" in caplog.text


def test_no_throttle_is_touched_when_the_copy_fails_before_the_pivot(make):
    dom = make(progress=[(1, 100)] * 1000)

    with pytest.raises(libvirt_driver.MigrationError):
        libvirt_driver.block_copy("vm-1", "sdb", "/dev/vg/new", poll=0.001, timeout=0.05, max_iops=500)

    assert iotune_calls(dom) == []


# An NFS volume is a qcow2 file. Written as raw, the guest would read the qcow2 container as its disk at the next start.

NFS_FILE = "/var/lib/cloudx/volumes/vol-1.qcow2"


def test_an_nfs_destination_is_a_qcow2_file_in_the_copy_and_in_the_saved_definition(make):
    dom = make()

    libvirt_driver.block_copy("vm-1", "sdb", NFS_FILE, poll=0, max_iops=500)

    copy = libvirt_driver.ET.fromstring(dom.calls[0][2])
    saved = libvirt_driver.ET.fromstring(next(c[1] for c in dom.calls if c[0] == "updateDeviceFlags"))
    for disk in (copy, saved):
        assert disk.get("type") == "file" and disk.find("driver").get("type") == "qcow2"
        assert disk.find("source").get("file") == NFS_FILE
    assert copy.find("target") is None and saved.find("target").get("dev") == "sdb"
    assert iotune_calls(dom)[0][2]["total_iops_sec"] == 500


def test_saving_an_nfs_disk_after_a_restart_keeps_qcow2(make):
    dom = make()

    libvirt_driver.save_disk("vm-1", "sda", NFS_FILE)

    assert libvirt_driver.ET.fromstring(dom.calls[0][1]).find("driver").get("type") == "qcow2"


def test_a_block_disk_is_still_saved_as_raw(make):
    dom = make()

    libvirt_driver.save_disk("vm-1", "sda", "/dev/vg/new")

    assert libvirt_driver.ET.fromstring(dom.calls[0][1]).find("driver").get("type") == "raw"


def test_a_file_that_is_not_qcow2_is_no_destination(make):
    dom = make()

    with pytest.raises(libvirt_driver.MigrationError):
        libvirt_driver.block_copy("vm-1", "sdb", "/srv/disk.img", poll=0)

    assert dom.calls == []


# An encrypted disk: the destination is a LUKS container too, in the copy and in the saved definition. Never a plain one.

SECRET = "11111111-aaaa-bbbb-cccc-222222222222"
SEALED_XML = """<domain type='kvm'><name>vm-1</name><devices><disk type='block'><driver name='qemu' type='raw'/><source dev='/dev/vg/old'>
<encryption format='luks'><secret type='passphrase' uuid='x'/></encryption></source><target dev='sdb'/></disk></devices></domain>"""


@pytest.mark.parametrize("path", ["/dev/vg/new", "rbd:volumes/vol-1", NFS_FILE])
def test_an_encrypted_destination_is_unlocked_in_the_copy_and_in_the_saved_definition(make, path):
    dom = make(xml=SEALED_XML)

    libvirt_driver.block_copy("vm-1", "sdb", path, poll=0, encryption_secret=SECRET)

    for xml in (dom.calls[0][2], next(c[1] for c in dom.calls if c[0] == "updateDeviceFlags")):
        assert libvirt_driver.ET.fromstring(xml).find("./source/encryption/secret").get("uuid") == SECRET


def test_an_encrypted_disk_is_never_copied_to_a_plain_one(make):
    dom = make(xml=SEALED_XML)

    with pytest.raises(libvirt_driver.MigrationError, match="encrypted"):
        libvirt_driver.block_copy("vm-1", "sdb", "/dev/vg/new", poll=0)

    assert dom.calls == []


def test_a_plain_disk_next_to_an_encrypted_one_still_moves(make):
    dom = make(xml=SEALED_XML)

    libvirt_driver.block_copy("vm-1", "sda", "/dev/vg/new", poll=0)

    assert "encryption" not in dom.calls[0][2]


def test_the_size_the_guest_sees(make):
    dom = make()
    dom.blockInfo = lambda target, flags=0: [2145386496, 0, 0] if target == "sdb" else None

    assert libvirt_driver.disk_size("vm-1", "sdb") == 2145386496 and dom.conn.closed
