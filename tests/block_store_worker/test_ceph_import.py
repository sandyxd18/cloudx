from types import SimpleNamespace

import pytest

from services.block_store_worker.app.drivers import ceph
from shared.proc import CommandError  # the module the driver imports (services/ is on the path)


@pytest.fixture
def cmds(monkeypatch):
    seen = []
    monkeypatch.setattr(ceph, "CEPH_POOL", "volumes")
    monkeypatch.setattr(ceph, "CEPH_CONF", "/etc/ceph/ceph.conf")
    monkeypatch.setattr(ceph, "CEPH_KEYRING", "/etc/ceph/ceph.client.cloudx.keyring")
    monkeypatch.setattr(ceph, "CEPH_USER", "cloudx")
    monkeypatch.setattr(ceph, "run", lambda cmd, **kw: seen.append(("run", list(cmd))))
    monkeypatch.setattr(ceph, "output", lambda cmd, **kw: seen.append(("output", list(cmd))) or "")
    return seen


def test_an_image_is_converted_to_raw_as_the_ceph_user_with_the_drivers_conf_and_keyring(cmds):
    path = ceph.create_from_source("vol-1", "/tmp/cirros.qcow2", 2)

    assert path == "rbd:volumes/vol-1"
    kind, cmd = cmds[0]
    assert cmd[:5] == ["qemu-img", "convert", "-O", "raw", "/tmp/cirros.qcow2"]
    assert cmd[5] == "rbd:volumes/vol-1:id=cloudx:conf=/etc/ceph/ceph.conf:keyring=/etc/ceph/ceph.client.cloudx.keyring"


def test_rbd_commands_run_as_the_ceph_user(cmds):
    ceph.delete("vol-1")
    assert cmds[0][1][:5] == ["rbd", "--conf", "/etc/ceph/ceph.conf", "--id", "cloudx"]


def test_a_failed_conversion_is_an_error_not_a_raw_import_of_the_qcow2_file(monkeypatch, cmds):
    def failing_run(cmd, check=True, **kw):  # like shared.proc.run: raises unless check=False
        if check:
            raise CommandError(list(cmd), 127)
        return SimpleNamespace(returncode=127, stderr="qemu-img: command not found")
    monkeypatch.setattr(ceph, "run", failing_run)

    with pytest.raises(CommandError, match="qemu-img: command not found"):
        ceph.create_from_source("vol-1", "/tmp/cirros.qcow2", 2)

    assert not any("import" in cmd for _, cmd in cmds), "importing the file as-is would store qcow2 bytes in a volume read as raw"


def _resize_says(monkeypatch, cmds, message):
    def output(cmd, **kw):
        cmds.append(("output", list(cmd)))
        if "resize" in cmd:
            raise CommandError(list(cmd), 22, "", message)
        return ""
    monkeypatch.setattr(ceph, "output", output)


def test_an_image_that_already_has_the_requested_size_is_not_an_error(monkeypatch, cmds):
    # a snapshot image of an 8 GB root volume is exactly 8 GB; rbd refuses to "resize" to the size it has
    _resize_says(monkeypatch, cmds, "rbd: new size is equal to original size")

    assert ceph.create_from_source("vol-1", "/tmp/snap.qcow2", 8) == "rbd:volumes/vol-1"


def test_any_other_resize_failure_is_still_an_error(monkeypatch, cmds):
    _resize_says(monkeypatch, cmds, "rbd: error opening image: permission denied")

    with pytest.raises(CommandError, match="permission denied"):
        ceph.create_from_source("vol-1", "/tmp/snap.qcow2", 8)


def test_a_backup_is_read_as_raw_so_qemu_does_not_open_a_luks_container_it_has_no_key_for(cmds):
    """A backup is a raw export. qemu-img probes the format of its source, finds the LUKS header of an encrypted volume's
    backup and asks for `key-secret`: found on the lab 2026-12-01."""
    ceph.create_from_source("vol-1", "/tmp/backup.raw", 2, keep_size=True, source_raw=True)

    cmd = cmds[0][1]
    assert cmd[:7] == ["qemu-img", "convert", "-f", "raw", "-O", "raw", "/tmp/backup.raw"]
    assert cmd[7].startswith("rbd:volumes/vol-1")


def test_an_image_without_source_raw_is_still_probed(cmds):
    ceph.create_from_source("vol-1", "/tmp/cirros.qcow2", 2)

    assert "-f" not in cmds[0][1]
