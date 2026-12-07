"""The LV of a group member's snapshot is named after the group snapshot and the volume. The reconciler looked for one named after
the record, so every group snapshot on LVM went to `error` within a minute."""
import pytest

from services.block_store_worker.app import reconciler


@pytest.mark.parametrize("path,name", [("/dev/vg/snap-ace1e236c2bed676", "snap-ace1e236c2bed676"), ("", "snap-ace1e236b71f4296a47dba"),
                                       (None, "snap-ace1e236b71f4296a47dba")])
def test_a_snapshot_is_looked_up_by_its_path(monkeypatch, path, name):
    asked = []
    monkeypatch.setattr(reconciler.lvm, "exists", lambda n: asked.append(n) or True)
    snap = {"id": "ace1e236-b71f-4296-a47d-baae90c7555c-c2bed676", "backend": "lvm", "path": path}
    assert reconciler._backend_exists_for_snapshot(snap) is True
    assert asked == [name]
