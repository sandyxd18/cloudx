"""image_0004 keeps the images and lets another project use a name; the same project still cannot."""
from pathlib import Path

import pytest
from shared.migrate import upgrade
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError

ROOT = Path(__file__).resolve().parents[2] / "services"
COLUMNS = "id, name, filename, storage_backend, object_name, disk_format, container_format, size, checksum, status, " \
          "visibility, project_id, created_at, min_disk_gb, min_ram_mb, protected"


def row(id_, project):
    return f"('{id_}', 'base', 'f', 'file', 'o', 'raw', 'bare', 1, '', 'ACTIVE', 'private', '{project}', '2026-12-01', 0, 0, 0)"


def test_upgrade_keeps_images_and_scopes_names_to_projects(tmp_path):
    url = f"sqlite:///{tmp_path / 'img.sqlite'}"
    upgrade("image", url, ROOT, "image_0003")
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(text(f"INSERT INTO image_images ({COLUMNS}) VALUES {row('i1', 'p1')}"))
    upgrade("image", url, ROOT)
    upgrade("image", url, ROOT)   # again: nothing changes
    with engine.begin() as conn:
        conn.execute(text(f"INSERT INTO image_images ({COLUMNS}) VALUES {row('i2', 'p2')}"))
        assert conn.execute(text("SELECT count(*) FROM image_images")).scalar() == 2
    with pytest.raises(IntegrityError), engine.begin() as conn:
        conn.execute(text(f"INSERT INTO image_images ({COLUMNS}) VALUES {row('i3', 'p1')}"))
