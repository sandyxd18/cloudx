"""A backup remembers whether its volume was bootable and the image it came from, and a restore gives both to the new volume
(a restored root disk could not be booted: restores came out with bootable=False and no API set it). os-set_bootable sets
the flag by hand, for volumes restored from backups made before the backup kept it."""
import importlib.util
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from fastapi import HTTPException

from tests.block_store import test_clone

USER, block = test_clone.USER, test_clone.block
MEMBER = {"project_id": "proj-1", "role": "member"}
OTHER = {"project_id": "proj-2", "role": "member"}


def _bootable_root(svc, db):
    v = db.get(svc.Volume, "v1")
    v.bootable, v.image_id = True, "img-cirros"
    db.commit()


def _available(svc, db, backup_id):
    db.get(svc.VolumeBackup, backup_id).status = "available"
    db.commit()


def test_a_backup_keeps_bootable_and_the_image_of_its_volume(block):
    svc, db, _ = block
    _bootable_root(svc, db)

    b = svc.backup_volume("src", svc.BackupIn(name="b1"), USER, db)

    row = db.get(svc.VolumeBackup, b["id"])
    assert row.bootable is True and row.image_id == "img-cirros"


def test_a_restore_of_a_bootable_backup_is_bootable(block):
    svc, db, casts = block
    _bootable_root(svc, db)
    b = svc.backup_volume("src", svc.BackupIn(name="b1"), USER, db)
    _available(svc, db, b["id"])

    vol = svc.restore_backup(b["id"], svc.RestoreIn(name="back"), USER, db)

    row = db.get(svc.Volume, vol["id"])
    assert vol["bootable"] is True and row.bootable is True and row.image_id == "img-cirros"
    assert casts[-1][0] == "restore_backup"


def test_a_restore_of_a_data_volume_stays_not_bootable(block):
    svc, db, _ = block
    b = svc.backup_volume("src", svc.BackupIn(name="b1"), USER, db)
    _available(svc, db, b["id"])

    vol = svc.restore_backup(b["id"], svc.RestoreIn(name="back"), USER, db)

    assert vol["bootable"] is False and db.get(svc.Volume, vol["id"]).image_id is None


def test_a_backup_made_before_it_kept_the_flag_restores_not_bootable(block):
    svc, db, _ = block
    db.add(svc.VolumeBackup(id="old", name="old", volume_id="v1", size_gb=5, status="available", backend="lvm",
                            object_key="volumes/proj-1/old.raw", project_id="proj-1", bootable=None))
    db.commit()

    vol = svc.restore_backup("old", svc.RestoreIn(name="back"), USER, db)

    assert vol["bootable"] is False


@pytest.mark.parametrize("flag", [True, False])
def test_the_owner_sets_bootable_by_hand(block, flag):
    svc, db, _ = block
    db.get(svc.Volume, "v1").bootable = not flag
    db.commit()

    out = svc.volume_action("src", {"os-set_bootable": {"bootable": flag}}, MEMBER, db)

    assert out["bootable"] is flag and db.get(svc.Volume, "v1").bootable is flag


@pytest.mark.parametrize("value", ["true", "False", "yes"])
def test_bootable_strings_are_read_like_cinder_does(block, value):
    svc, db, _ = block
    if value == "yes":
        with pytest.raises(HTTPException) as e:
            svc.volume_action("src", {"os-set_bootable": {"bootable": value}}, MEMBER, db)
        assert e.value.status_code == 400
        return
    out = svc.volume_action("src", {"os-set_bootable": {"bootable": value}}, MEMBER, db)
    assert out["bootable"] is (value.lower() == "true")


@pytest.mark.parametrize("body", [{}, {"bootable": None}, {"bootable": 1}])
def test_set_bootable_needs_a_true_or_false(block, body):
    svc, db, _ = block
    with pytest.raises(HTTPException) as e:
        svc.volume_action("src", {"os-set_bootable": body}, MEMBER, db)
    assert e.value.status_code == 400


def test_set_bootable_is_refused_while_the_volume_is_busy(block):
    svc, db, _ = block
    db.get(svc.Volume, "v1").status = "creating"
    db.commit()
    with pytest.raises(HTTPException) as e:
        svc.volume_action("src", {"os-set_bootable": {"bootable": True}}, MEMBER, db)
    assert e.value.status_code == 409 and db.get(svc.Volume, "v1").bootable is False


def test_another_project_cannot_set_bootable(block):
    svc, db, _ = block
    with pytest.raises(HTTPException) as e:
        svc.volume_action("src", {"os-set_bootable": {"bootable": True}}, OTHER, db)
    assert e.value.status_code == 404 and db.get(svc.Volume, "v1").bootable is False


MIGRATION = Path(__file__).resolve().parents[2] / "services/block_store/migrations/versions/block_store_0011_backup_bootable.py"


def _migrate(engine, step):
    spec = importlib.util.spec_from_file_location("block_store_0011", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        getattr(module, step)()


def test_the_migration_adds_both_columns_empty_and_runs_twice():
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(sa.text("create table block_store_backups (id varchar primary key, name varchar, status varchar)"))
        conn.execute(sa.text("insert into block_store_backups values ('b1', 'old', 'available')"))

    _migrate(engine, "upgrade")
    _migrate(engine, "upgrade")

    with engine.connect() as conn:
        rows = conn.execute(sa.text("select id, bootable, image_id from block_store_backups")).all()
    assert [tuple(r) for r in rows] == [("b1", None, None)]
    _migrate(engine, "downgrade")
    assert {c["name"] for c in sa.inspect(engine).get_columns("block_store_backups")} == {"id", "name", "status"}
