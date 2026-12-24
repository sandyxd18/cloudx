"""The real key-manager app behind `requests.request`, for tests of services that call it (see networking_peer.py; install this one after it)."""
import json

import requests
from fastapi.testclient import TestClient
from tests.networking_peer import Reply
from tests.stack import fresh_service

KM_URL = "http://key-manager.test"


class KeyManager:
    down = False   # does not answer

    def __init__(self, monkeypatch, tmp_path):
        monkeypatch.setenv("KEY_MANAGER_API_URL", KM_URL)
        monkeypatch.setenv("KEY_MANAGER_MASTER_KEY", "super-secret-master-key-32bytes-len!!")
        self.app = fresh_service("key_manager", monkeypatch, tmp_path)
        self.client = TestClient(self.app.main.app, raise_server_exceptions=False)
        self.calls: list[tuple[str, str]] = []
        real = requests.request

        def request(method, url, headers=None, params=None, **kw):
            if not url.startswith(KM_URL):
                return real(method, url, headers=headers, **({"params": params} if params else {}), **kw)
            if self.down:
                raise requests.ConnectionError("refused")
            self.calls.append((method, url[len(KM_URL):]))
            r = self.client.request(method, url[len(KM_URL):], headers=headers, json=kw.get("json"), params=params)
            return Reply(r.status_code, r.json() if r.content else {})
        monkeypatch.setattr(requests, "request", request)

    def _all(self, model):
        with self.app.db.SessionLocal() as db:
            return db.query(getattr(self.app.models, model)).all()

    def secrets(self) -> dict[str, str]:
        """name -> value"""
        return {s.name: self.app.crypto.cipher.decrypt(s.encrypted_payload.encode()).decode() for s in self._all("Secret")}

    def containers(self) -> list[str]:
        return [c.id for c in self._all("SecretContainer")]

    def consumers(self) -> set[tuple[str, str]]:
        """(container, certificate)"""
        return {(c.entity_id, c.resource_id) for c in self._all("Consumer")}

    def container(self, project="p2", user="u-other", kind="certificate", **secrets) -> str:
        """One that a user made."""
        m = self.app.models
        refs = []
        with self.app.db.SessionLocal() as db:
            for name, value in secrets.items():
                s = m.Secret(name=name, project_id=project, creator_id=user, secret_type="opaque", encrypted_payload=self.app.crypto.cipher.encrypt(value.encode()).decode())
                db.add(s)
                db.flush()
                refs.append({"name": name, "secret_id": s.id})
            c = m.SecretContainer(name="theirs", container_type=kind, project_id=project, creator_id=user, secret_refs_json=json.dumps(refs))
            db.add(c)
            db.commit()
            return c.id
