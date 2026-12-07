"""A snapshot of an NFS disk in use: libvirt's push backup copies the running guest's disk as it was when the job began."""
import threading
import xml.etree.ElementTree as ET

import pytest

pytest.importorskip("fastapi")

from services.compute_worker.app import disk_backup, libvirt_driver  # noqa: E402

XML = """<domain><devices>
  <disk type='file' device='disk'><driver type='qcow2'/><source file='/nfs/vol-a.qcow2'/><target dev='sdb'/></disk>
  <disk type='file' device='disk'><driver type='qcow2'/><source file='/nfs/vol-e.qcow2'>
    <encryption format='luks'><secret type='passphrase' uuid='u-1'/></encryption></source><target dev='sdc'/></disk>
</devices></domain>"""


class FakeDomain:
    def __init__(self, running=2, result=3, error=None):
        self.running, self.result, self.error, self.began, self.aborted = running, result, error, [], False

    def XMLDesc(self, flags=0):
        return XML

    def backupBegin(self, xml, checkpoint, flags):
        if self.error:
            raise self.error
        self.began.append(ET.fromstring(xml))

    def jobStats(self, flags=0):
        if flags:
            return {"type": self.result if self.began else 3}
        self.running -= 1
        return {"type": 2 if self.running >= 0 else 0}

    def abortJob(self):
        self.aborted = True


class Conn:
    def close(self):
        pass


@pytest.fixture
def domain(monkeypatch):
    d = FakeDomain()
    monkeypatch.setattr(libvirt_driver, "lookup", lambda name: (Conn(), d))
    monkeypatch.setattr(libvirt_driver, "domain_state", lambda name: "RUNNING")
    disk_backup._jobs.clear()
    return d


def copy(target, path, **kw):
    libvirt_driver.backup_disk("dom", target, path, poll=0, **kw)


def test_only_the_one_disk_is_copied_to_a_qcow2_file(domain, tmp_path):
    (tmp_path / "s.qcow2").write_text("left by an earlier run")
    copy("sdb", tmp_path / "s.qcow2")
    [xml] = domain.began
    assert xml.get("mode") == "push"
    [disk] = xml.findall("./disks/disk")
    assert (disk.get("name"), disk.get("type"), disk.find("driver").get("type")) == ("sdb", "file", "qcow2")
    assert disk.find("target").get("file") == str(tmp_path / "s.qcow2") and disk.find(".//encryption") is None
    assert not (tmp_path / "s.qcow2").exists()   # libvirt makes the file itself


def test_the_copy_of_an_encrypted_disk_is_encrypted_with_its_key(domain, tmp_path):
    copy("sdc", tmp_path / "s.qcow2")
    encryption = domain.began[0].find("./disks/disk/target/encryption")
    assert encryption.get("format") == "luks" and encryption.find("secret").get("uuid") == "u-1"


def test_a_disk_is_never_copied_over_itself(domain):
    with pytest.raises(libvirt_driver.MigrationError):
        copy("sdb", "/nfs/vol-a.qcow2")
    assert not domain.began


@pytest.mark.parametrize("result", [4, 5, 0])   # failed, cancelled, unknown
def test_a_job_that_did_not_complete_is_an_error_and_leaves_no_file(domain, tmp_path, result):
    domain.result = result
    real = domain.backupBegin
    domain.backupBegin = lambda *a: (real(*a), (tmp_path / "s.qcow2").write_text("half"))
    with pytest.raises(libvirt_driver.MigrationError):
        copy("sdb", tmp_path / "s.qcow2")
    assert not (tmp_path / "s.qcow2").exists()


def test_a_copy_that_takes_too_long_is_stopped(domain, tmp_path):
    domain.running = 10**6
    with pytest.raises(libvirt_driver.MigrationError):
        copy("sdb", tmp_path / "s.qcow2", timeout=0)
    assert domain.aborted


ARGS = {"libvirt_domain_name": "dom", "target_dev": "sdb", "path": "/nfs/s.qcow2"}


def wait():
    for t in threading.enumerate():
        if t.name.startswith("disk-backup"):
            t.join(5)


@pytest.mark.parametrize("state", [None, "SHUTOFF", "SUSPENDED"])
def test_a_guest_that_does_not_run_here_has_nothing_to_copy(domain, monkeypatch, state):
    monkeypatch.setattr(libvirt_driver, "domain_state", lambda name: state)
    assert disk_backup.start(ARGS) == {"state": "not-running"}
    assert disk_backup.status(ARGS) == {"state": "unknown"}


def test_start_runs_the_copy_and_status_tells_how_it_went(domain, monkeypatch):
    go = threading.Event()
    calls = []
    monkeypatch.setattr(libvirt_driver, "backup_disk", lambda *a, **k: (calls.append(a), go.wait(5)))
    assert disk_backup.start(ARGS) == {"state": "running"}
    assert disk_backup.start(ARGS) == {"state": "running"}   # the message came twice
    assert disk_backup.status(ARGS)["state"] == "running"
    go.set()
    wait()
    assert disk_backup.status(ARGS)["state"] == "done" and calls == [("dom", "sdb", "/nfs/s.qcow2")]


def test_a_failed_copy_gives_its_reason(domain, monkeypatch):
    monkeypatch.setattr(libvirt_driver, "backup_disk", lambda *a, **k: 1 / 0)
    disk_backup.start(ARGS)
    wait()
    assert disk_backup.status(ARGS) == {"state": "failed", "reason": "division by zero"}


def test_two_copies_of_one_guest_run_one_after_the_other(domain, monkeypatch):
    go, running = threading.Event(), []
    most = []

    def copy_one(*a, **k):
        running.append(a)
        most.append(len(running))
        go.wait(5)
        running.remove(a)
    monkeypatch.setattr(libvirt_driver, "backup_disk", copy_one)
    disk_backup.start(ARGS)
    disk_backup.start({**ARGS, "target_dev": "sdc", "path": "/nfs/t.qcow2"})
    go.set()
    wait()
    assert most == [1, 1]
