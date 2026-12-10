"""Fernet tokens: claims encrypted with a key repository like Keystone's (0 = staged, highest = primary)."""
import os
import stat
from datetime import datetime, timedelta, timezone

import pytest
from shared import fernet_tokens as ft


def claims(**over):
    now = datetime.now(timezone.utc)
    return {"sub": "u1", "project_id": "p1", "role": "member", "exp": now + timedelta(hours=1), "iat": now, **over}


@pytest.fixture
def repo(tmp_path):
    d = tmp_path / "fernet-keys"
    ft.setup(d)
    return d


def test_setup_makes_a_staged_and_a_primary_key_readable_by_the_owner_only(repo):
    assert sorted(os.listdir(repo)) == ["0", "1"]
    assert stat.S_IMODE(os.stat(repo).st_mode) == 0o700
    assert all(stat.S_IMODE(os.stat(repo / k).st_mode) == 0o600 for k in ("0", "1"))


def test_setup_keeps_existing_keys(repo):
    before = (repo / "1").read_bytes()
    ft.setup(repo)
    assert (repo / "1").read_bytes() == before


def test_round_trip(repo):
    tok = ft.encode(claims(), repo)
    assert ft.is_fernet(tok) and not ft.is_fernet("eyJhbGciOi.x.y")
    out = ft.decode(tok, repo)
    assert out["sub"] == "u1" and out["project_id"] == "p1" and isinstance(out["exp"], int)


def test_expired_token_is_refused(repo):
    tok = ft.encode(claims(exp=datetime.now(timezone.utc) - timedelta(seconds=1)), repo)
    with pytest.raises(ValueError, match="expired"):
        ft.decode(tok, repo)


def test_tampered_or_foreign_token_is_refused(repo, tmp_path):
    tok = ft.encode(claims(), repo)
    with pytest.raises(ValueError, match="invalid"):
        ft.decode(tok[:-4] + "AAAA", repo)
    other = tmp_path / "other"
    ft.setup(other)
    with pytest.raises(ValueError, match="invalid"):
        ft.decode(tok, other)


def test_no_keys_means_no_token(tmp_path):
    with pytest.raises(ValueError):
        ft.encode(claims(), tmp_path / "missing")
    with pytest.raises(ValueError, match="invalid"):
        ft.decode("gAAAAAxyz", tmp_path / "missing")


def test_rotate_promotes_the_staged_key(repo):
    staged = (repo / "0").read_bytes()
    ft.rotate(repo)
    assert sorted(os.listdir(repo), key=int) == ["0", "1", "2"]
    assert (repo / "2").read_bytes() == staged and (repo / "0").read_bytes() != staged


def test_tokens_survive_rotation_until_their_key_is_pruned(repo):
    tok = ft.encode(claims(), repo)            # made with key 1
    ft.rotate(repo, max_active=3)               # keys 0, 1, 2
    assert ft.decode(tok, repo)["sub"] == "u1"
    ft.rotate(repo, max_active=3)               # keys 0, 2, 3: key 1 is gone
    assert sorted(os.listdir(repo), key=int) == ["0", "2", "3"]
    with pytest.raises(ValueError, match="invalid"):
        ft.decode(tok, repo)


def test_a_token_made_with_the_staged_key_is_accepted(repo):
    # a node that already rotated (its staged key became primary) issues tokens the other nodes can read
    ahead = repo.parent / "ahead"
    ahead.mkdir(mode=0o700)
    for k in ("0", "1"):
        (ahead / k).write_bytes((repo / k).read_bytes())
    ft.rotate(ahead)
    assert ft.decode(ft.encode(claims(), ahead), repo)["sub"] == "u1"


def test_max_active_below_three_is_refused(repo):
    with pytest.raises(ValueError):
        ft.rotate(repo, max_active=2)
