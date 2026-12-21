"""Copies of a volume key, for an image of an encrypted volume and for a volume made from such an image. The value never
travels: key-manager copies it, the caller only gets the new id."""
import pytest
import requests

from shared import catalog, key_client


class Reply:
    def __init__(self, code, body=None):
        self.status_code, self._body = code, body or {}

    def json(self):
        return self._body


@pytest.fixture
def km(monkeypatch):
    monkeypatch.setenv("INTERNAL_TOKEN", "tok")
    monkeypatch.setattr(catalog, "url", lambda service: "http://km.test/")
    seen = []
    return seen


def test_copy_key_posts_to_key_manager_and_returns_the_new_id(km, monkeypatch):
    monkeypatch.setattr(requests, "post", lambda url, **kw: km.append((url, kw["json"], kw["headers"])) or Reply(201, {"id": "new-1"}))

    assert key_client.copy_key("old-1", "proj-2", "image-web") == "new-1"
    assert km == [("http://km.test/internal/secrets/old-1/copy", {"project_id": "proj-2", "name": "image-web"},
                   {"X-Internal-Token": "tok"})]


def test_copy_key_fails_with_the_status_when_key_manager_refuses(km, monkeypatch):
    monkeypatch.setattr(requests, "post", lambda url, **kw: Reply(404))

    with pytest.raises(RuntimeError) as e:
        key_client.copy_key("old-1", "p", "x")
    assert "404" in str(e.value) and "old-1" in str(e.value)


def test_copy_key_fails_cleanly_when_key_manager_is_unreachable(km, monkeypatch):
    def down(url, **kw):
        raise requests.ConnectionError("refused")
    monkeypatch.setattr(requests, "post", down)

    with pytest.raises(RuntimeError) as e:
        key_client.copy_key("old-1", "p", "x")
    assert "unreachable" in str(e.value)


def test_delete_key_is_best_effort(km, monkeypatch):
    monkeypatch.setattr(requests, "delete", lambda url, **kw: km.append(url) or Reply(204))
    assert key_client.delete_key("k-1") is True
    assert km == ["http://km.test/internal/secrets/k-1"]

    def down(url, **kw):
        raise requests.ConnectionError("refused")
    monkeypatch.setattr(requests, "delete", down)
    assert key_client.delete_key("k-1") is False


def test_read_certificate_returns_the_pem_and_its_owner(km, monkeypatch):
    body = {"id": "c1", "payload": "-----BEGIN CERTIFICATE-----\n", "secret_type": "certificate", "project_id": "p1"}
    monkeypatch.setattr(requests, "get", lambda url, **kw: km.append(url) or Reply(200, body))

    assert key_client.read_certificate("c1") == {"id": "c1", "pem": body["payload"], "project_id": "p1"}
    assert km == ["http://km.test/internal/secrets/c1"]


@pytest.mark.parametrize("reply, word", [(Reply(404), "not found"),
                                         (Reply(200, {"payload": "x", "secret_type": "passphrase", "project_id": "p"}), "not a certificate"),
                                         (Reply(500), "500")])
def test_read_certificate_says_what_is_wrong(km, monkeypatch, reply, word):
    monkeypatch.setattr(requests, "get", lambda url, **kw: reply)

    with pytest.raises(key_client.CertificateError) as e:
        key_client.read_certificate("c1")
    assert word in str(e.value) and "c1" in str(e.value)
