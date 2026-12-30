"""A keypair belongs to the user who made it (as in OpenStack): other users, in the same project or another, do not see
it, cannot delete it and cannot boot a server with it. Before this, keypairs had no owner, so any member could delete
another user's `deploy` key and import their own public key under that name, and get SSH into the victim's next servers.

Admins may name a user (`user_id`) to list, show, delete or create that user's keypairs; a domain admin may do the same
for the keypairs of its domain's projects. Keypairs from before owners existed (user_id NULL) are for admins only.
"""
import pytest
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat, load_pem_private_key, load_ssh_private_key
from fastapi.testclient import TestClient
from shared.auth_middleware import require_auth
from tests.stack import fresh_service

PUB_A = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGtleWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFh a@x"
PUB_B = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGtleWJiYmJiYmJiYmJiYmJiYmJiYmJiYmJiYmJiYmJi b@x"
OWNER = {"project_id": "p1", "role": "member", "roles": ["member"], "sub": "u-owner", "scope_type": "project"}
TEAMMATE = {**OWNER, "sub": "u-mate"}   # same project, another user
OTHER = {"project_id": "p2", "role": "member", "roles": ["member"], "sub": "u-other", "scope_type": "project"}
ADMIN = {"project_id": "admin", "role": "admin", "roles": ["admin"], "sub": "u-admin", "scope_type": "project"}
DOMAIN_ADMIN = {"project_id": "p9", "role": "member", "roles": ["member"], "sub": "u-da", "scope_type": "project",
                "domain_admin": True, "domain_id": "d1"}
OTHER_DOMAIN_ADMIN = {**DOMAIN_ADMIN, "sub": "u-da2", "domain_id": "d2"}


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("INTERNAL_TOKEN", "s3cret")
    monkeypatch.setenv("REVOCATION_CHECK", "false")
    monkeypatch.setattr("shared.domain.domain_projects", lambda d: ["p1"] if d == "d1" else [])
    svc = fresh_service("compute", monkeypatch, tmp_path)
    who = {}
    svc.app.dependency_overrides[require_auth] = lambda: who

    def as_(identity):
        who.clear()
        who.update(identity)

    return type("Env", (), {"svc": svc, "client": TestClient(svc.app), "as_": staticmethod(as_)})


def imp(env, who, name="deploy", key=PUB_A, **extra):
    env.as_(who)
    return env.client.post("/keypairs/import", json={"name": name, "public_key": key, **extra})


def names(env, who, query=""):
    env.as_(who)
    r = env.client.get(f"/keypairs{query}")
    assert r.status_code == 200, r.text
    return sorted((k["name"], k["user_id"]) for k in r.json()["items"])


def stored(env):
    with env.svc.SessionLocal() as db:
        return sorted((k.name, k.user_id, k.project_id, k.public_key) for k in db.query(env.svc.Keypair).all())


def test_a_keypair_records_its_user_and_project(env):
    r = imp(env, OWNER)

    assert r.status_code == 201, r.text
    assert r.json()["user_id"] == "u-owner" and r.json()["project_id"] == "p1"


def test_a_generated_keypair_records_its_user_too(env):
    env.as_(OWNER)
    r = env.client.post("/keypairs", json={"name": "gen", "key_type": "ed25519"})

    assert r.status_code == 201 and r.json()["user_id"] == "u-owner" and r.json()["private_key"]


@pytest.mark.parametrize("key_type, kind", [("rsa", "RSA"), ("ed25519", "OPENSSH")])
def test_ssh_reads_the_generated_private_key(env, key_type, kind):
    """OpenSSH refuses an ED25519 key in PKCS8 ("BEGIN PRIVATE KEY") with "invalid format"."""
    env.as_(OWNER)
    made = env.client.post("/keypairs", json={"name": "gen", "key_type": key_type}).json()

    assert made["private_key"].startswith(f"-----BEGIN {kind} PRIVATE KEY-----\n")
    public = load_ssh_private_key(made["private_key"].encode(), None).public_key() if kind == "OPENSSH" else load_pem_private_key(made["private_key"].encode(), None).public_key()
    assert public.public_bytes(Encoding.OpenSSH, PublicFormat.OpenSSH).decode() == made["public_key"]


@pytest.mark.parametrize("who", [TEAMMATE, OTHER], ids=["same_project", "other_project"])
def test_another_user_may_use_the_same_name(env, who):
    assert imp(env, OWNER).status_code == 201

    assert imp(env, who, key=PUB_B).status_code == 201
    assert len(stored(env)) == 2


def test_the_same_user_cannot_use_a_name_twice(env):
    assert imp(env, OWNER).status_code == 201

    r = imp(env, OWNER, key=PUB_B)

    assert r.status_code == 409 and r.json()["detail"] == "keypair 'deploy' already exists"


@pytest.mark.parametrize("who", [TEAMMATE, OTHER], ids=["same_project", "other_project"])
def test_a_user_lists_only_their_own_keypairs(env, who):
    imp(env, OWNER)
    imp(env, who, name="mine", key=PUB_B)

    assert names(env, who) == [("mine", who["sub"])]
    assert names(env, OWNER) == [("deploy", "u-owner")]


@pytest.mark.parametrize("who", [TEAMMATE, OTHER], ids=["same_project", "other_project"])
def test_another_users_keypair_is_not_found_and_not_deleted(env, who):
    kid = imp(env, OWNER).json()["id"]
    env.as_(who)

    for ref in ("deploy", kid):
        assert env.client.get(f"/keypairs/{ref}").status_code == 404
        assert env.client.delete(f"/keypairs/{ref}").status_code == 404
    assert stored(env) == [("deploy", "u-owner", "p1", PUB_A)]


def test_the_attack_no_longer_swaps_the_key(env):
    """Delete the victim's `deploy`, import your own: the victim's `deploy` is untouched."""
    imp(env, OWNER)
    env.as_(OTHER)
    env.client.delete("/keypairs/deploy")
    imp(env, OTHER, key=PUB_B)

    env.as_(OWNER)
    assert env.client.get("/keypairs/deploy").json()["public_key"] == PUB_A


def test_the_owner_deletes_their_keypair_by_name(env):
    imp(env, OWNER)
    imp(env, TEAMMATE, key=PUB_B)
    env.as_(OWNER)

    assert env.client.delete("/keypairs/deploy").status_code == 200
    assert stored(env) == [("deploy", "u-mate", "p1", PUB_B)]


def test_a_member_may_not_name_another_user(env):
    imp(env, OWNER)
    env.as_(TEAMMATE)

    assert env.client.get("/keypairs?user_id=u-owner").status_code == 403
    assert env.client.get("/keypairs/deploy?user_id=u-owner").status_code == 403
    assert env.client.delete("/keypairs/deploy?user_id=u-owner").status_code == 403
    assert imp(env, TEAMMATE, name="gift", key=PUB_B, user_id="u-owner").status_code == 403


def test_an_admin_lists_shows_and_deletes_a_users_keypair(env):
    imp(env, OWNER)
    imp(env, TEAMMATE, key=PUB_B)
    env.as_(ADMIN)

    assert names(env, ADMIN, "?user_id=u-owner") == [("deploy", "u-owner")]
    assert env.client.get("/keypairs/deploy?user_id=u-owner").json()["public_key"] == PUB_A
    assert env.client.delete("/keypairs/deploy?user_id=u-owner").status_code == 200
    assert stored(env) == [("deploy", "u-mate", "p1", PUB_B)]


def test_an_admin_lists_their_own_keypairs_by_default(env):
    imp(env, OWNER)
    imp(env, ADMIN, name="ops", key=PUB_B)

    assert names(env, ADMIN) == [("ops", "u-admin")]


def test_an_admin_creates_a_keypair_for_a_user(env):
    r = imp(env, ADMIN, user_id="u-owner", project_id="p1")

    assert r.status_code == 201 and r.json()["user_id"] == "u-owner" and r.json()["project_id"] == "p1"
    assert names(env, OWNER) == [("deploy", "u-owner")]


def test_a_domain_admin_reaches_keypairs_of_its_domain_only(env):
    imp(env, OWNER)            # p1, in d1
    imp(env, OTHER, key=PUB_B)  # p2, in no domain the admins hold

    assert names(env, DOMAIN_ADMIN, "?user_id=u-owner") == [("deploy", "u-owner")]
    assert names(env, DOMAIN_ADMIN, "?user_id=u-other") == []
    env.as_(DOMAIN_ADMIN)
    assert env.client.get("/keypairs/deploy?user_id=u-other").status_code == 404
    assert env.client.delete("/keypairs/deploy?user_id=u-other").status_code == 404
    env.as_(OTHER_DOMAIN_ADMIN)
    assert env.client.delete("/keypairs/deploy?user_id=u-owner").status_code == 404
    assert len(stored(env)) == 2


def test_a_domain_admin_creates_only_inside_its_domain(env):
    assert imp(env, DOMAIN_ADMIN, user_id="u-owner", project_id="p1").status_code == 201
    assert imp(env, DOMAIN_ADMIN, name="x", user_id="u-other", project_id="p2").status_code == 403


def test_a_keypair_without_an_owner_is_for_admins_only(env):
    with env.svc.SessionLocal() as db:
        db.add(env.svc.Keypair(name="legacy", public_key=PUB_A, fingerprint="SHA256:x"))
        db.commit()

    assert names(env, OWNER) == []
    env.as_(OWNER)
    assert env.client.delete("/keypairs/legacy").status_code == 404
    assert names(env, ADMIN) == [("legacy", None)]
    env.as_(ADMIN)
    assert env.client.get("/keypairs/legacy").status_code == 200
