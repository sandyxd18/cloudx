"""compute_0006 gives keypairs an owner, on a database that has data.

A keypair goes to the one user who created servers with it (compute_server_actions, action `create`), with that
server's project. When nobody or more than one user used it, it has no owner and is for admins only."""
from pathlib import Path

import pytest
from shared.migrate import upgrade
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError

ROOT = Path(__file__).resolve().parents[2] / "services"
SERVER_COLS = "id, name, project_id, image_id, flavor, network_id, port_id, keypair_name, status, bootable, backend, locked, created_at"


def server(sid, name, project, key):
    k = f"'{key}'" if key else "NULL"
    return f"('{sid}', '{name}', '{project}', 'img', 'f', 'n', 'p', {k}, 'ACTIVE', 1, 'lvm', 0, '2026-12-01')"


@pytest.fixture
def url(tmp_path):
    url = f"sqlite:///{tmp_path / 'compute.sqlite'}"
    upgrade("compute", url, ROOT, "compute_0005")
    with create_engine(url).begin() as conn:
        conn.execute(text("INSERT INTO compute_keypairs (id, name, public_key, fingerprint, key_type, created_at) VALUES "
                          "('k1', 'solo', 'pk1', 'f1', 'rsa', '2026-12-01'), ('k2', 'shared', 'pk2', 'f2', 'rsa', '2026-12-01'), "
                          "('k3', 'unused', 'pk3', 'f3', 'rsa', '2026-12-01')"))
        conn.execute(text(f"INSERT INTO compute_servers ({SERVER_COLS}) VALUES "
                          + ", ".join([server("s1", "a", "p1", "solo"), server("s2", "b", "p1", "solo"),
                                       server("s3", "c", "p1", "shared"), server("s4", "d", "p2", "shared")])))
        conn.execute(text("INSERT INTO compute_server_actions (id, server_id, action, user_id, project_id, start_time) VALUES "
                          "('a1', 's1', 'create', 'u1', 'p1', '2026-12-01'), ('a2', 's2', 'create', 'u1', 'p1', '2026-12-01'), "
                          "('a3', 's3', 'create', 'u1', 'p1', '2026-12-01'), ('a4', 's4', 'create', 'u2', 'p2', '2026-12-01'), "
                          "('a5', 's1', 'reboot', 'u9', 'p1', '2026-12-01')"))
    upgrade("compute", url, ROOT, "compute_0006")
    return url


def owners(url):
    with create_engine(url).connect() as conn:
        return {r[0]: (r[1], r[2]) for r in conn.execute(text("SELECT name, user_id, project_id FROM compute_keypairs"))}


def test_a_keypair_used_by_one_user_goes_to_that_user(url):
    assert owners(url)["solo"] == ("u1", "p1")


def test_a_keypair_used_by_several_users_or_none_has_no_owner(url):
    assert owners(url)["shared"] == (None, None)
    assert owners(url)["unused"] == (None, None)


def test_two_users_may_then_use_one_keypair_name_and_one_user_may_not(url):
    engine = create_engine(url)
    insert = ("INSERT INTO compute_keypairs (id, name, public_key, fingerprint, key_type, user_id, created_at) "
              "VALUES ('{id}', 'solo', 'pk', 'f', 'rsa', '{u}', '2026-12-01')")
    with engine.begin() as conn:
        conn.execute(text(insert.format(id="k8", u="u2")))
    with pytest.raises(IntegrityError), engine.begin() as conn:
        conn.execute(text(insert.format(id="k9", u="u1")))


def test_running_it_again_changes_nothing(url):
    upgrade("compute", url, ROOT, "compute_0006")
    assert owners(url)["solo"] == ("u1", "p1")
