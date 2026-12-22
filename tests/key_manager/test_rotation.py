"""Master key rotation: old keys decrypt, the primary key encrypts, and `rotate-master` moves every payload to the primary key."""
import importlib

from fastapi.testclient import TestClient

from tests.key_manager.conftest import bearer
from tests.stack import fresh_service

A = bearer(project="p1", user="u1")


def start(monkeypatch, tmp_path, primary, old=None):
    monkeypatch.setenv("KEY_MANAGER_MASTER_KEY", primary)
    monkeypatch.setenv("INTERNAL_TOKEN", "internal-secret")
    if old is None:
        monkeypatch.delenv("KEY_MANAGER_OLD_MASTER_KEYS", raising=False)
    else:
        monkeypatch.setenv("KEY_MANAGER_OLD_MASTER_KEYS", old)
    stack = fresh_service("key_manager", monkeypatch, tmp_path)
    stack.client = TestClient(stack.main.app, raise_server_exceptions=False)
    return stack


def put(stack, name, payload="p"):
    return stack.client.post("/secrets", json={"name": name, "payload": payload}, headers=A).json()["id"]


def payload(stack, sid):
    return stack.client.get(f"/secrets/{sid}", headers=A).json().get("payload")


def test_a_secret_made_under_the_old_key_is_read_with_the_new_one_listed_as_old(monkeypatch, tmp_path):
    old = start(monkeypatch, tmp_path, "the-old-master-key")
    sid = put(old, "k", "value")
    assert start(monkeypatch, tmp_path, "the-new-master-key").client.get(f"/secrets/{sid}", headers=A).status_code == 500

    new = start(monkeypatch, tmp_path, "the-new-master-key", old="the-old-master-key")

    assert payload(new, sid) == "value"
    assert new.client.get(f"/internal/secrets/{sid}", headers={"X-Internal-Token": "internal-secret"}).json()["payload"] == "value"


def test_status_and_rotate_move_every_payload_to_the_new_key_and_can_be_repeated(monkeypatch, tmp_path):
    old = start(monkeypatch, tmp_path, "the-old-master-key")
    ids = [put(old, f"k{i}", f"v{i}") for i in range(3)]
    old.client.post("/secrets", json={"name": "deferred"}, headers=A)   # no payload: nothing to rotate
    new = start(monkeypatch, tmp_path, "the-new-master-key", old="the-old-master-key")
    rotation = importlib.import_module("services.key_manager.app.rotation")

    with new.db.SessionLocal() as db:
        assert rotation.status(db) == {"payloads": 3, "current": 0, "stale": 3, "unreadable": 0}
        assert rotation.rotate(db) == {"payloads": 3, "current": 3, "stale": 0, "unreadable": 0, "rotated": 3}
        assert rotation.rotate(db)["rotated"] == 0
        assert rotation.status(db)["stale"] == 0

    only_new = start(monkeypatch, tmp_path, "the-new-master-key")   # the old key is no longer needed
    assert [payload(only_new, sid) for sid in ids] == ["v0", "v1", "v2"]


def test_a_payload_that_no_key_opens_is_counted_and_left_alone(monkeypatch, tmp_path):
    first = start(monkeypatch, tmp_path, "some-other-key")
    lost = put(first, "lost")
    new = start(monkeypatch, tmp_path, "the-new-master-key", old="the-old-master-key")
    kept = put(new, "kept")
    with new.db.SessionLocal() as db:
        before = db.get(new.models.Secret, lost).encrypted_payload

        result = importlib.import_module("services.key_manager.app.rotation").rotate(db, batch=1)

        assert result == {"payloads": 2, "current": 1, "stale": 0, "unreadable": 1, "rotated": 0}
        assert db.get(new.models.Secret, lost).encrypted_payload == before
    assert payload(new, kept) == "p"


def test_the_old_keys_are_a_comma_separated_list_and_blanks_are_ignored(monkeypatch, tmp_path):
    one = start(monkeypatch, tmp_path, "first-master-key-xx")
    a = put(one, "a", "va")
    two = start(monkeypatch, tmp_path, "second-master-key-x", old="first-master-key-xx")
    b = put(two, "b", "vb")

    three = start(monkeypatch, tmp_path, "third-master-key-xx", old=" second-master-key-x , ,first-master-key-xx ")

    assert (payload(three, a), payload(three, b)) == ("va", "vb")


def test_cloudx_manage_reports_and_rotates(monkeypatch, tmp_path, capsys):
    from shared import manage
    old = start(monkeypatch, tmp_path, "the-old-master-key")
    sid = put(old, "k", "value")
    monkeypatch.setenv("KEY_MANAGER_MASTER_KEY", "the-new-master-key")
    monkeypatch.setenv("KEY_MANAGER_OLD_MASTER_KEYS", "the-old-master-key")
    monkeypatch.setattr("shared.config.load_service_config", lambda *_a, **_k: None)   # the env above stands in for the conf file
    for name in [n for n in list(__import__("sys").modules) if n.startswith("services.key_manager")]:
        del __import__("sys").modules[name]   # the command imports the service afresh, with the keys of the environment

    assert manage.main(["key-manager", "status"]) == 0
    assert "1 of 1 payloads still use an old key" in capsys.readouterr().out
    assert manage.main(["key-manager", "rotate-master"]) == 0
    assert "rotated 1" in capsys.readouterr().out
    assert manage.main(["key-manager", "status"]) == 0
    assert "0 of 1 payloads still use an old key" in capsys.readouterr().out
    assert payload(start(monkeypatch, tmp_path, "the-new-master-key"), sid) == "value"
