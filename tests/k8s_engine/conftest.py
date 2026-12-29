"""The services that k8s-engine-api asks: key-manager, compute-api, image-api and auth-api, as one fake."""
import json
from types import SimpleNamespace

import pytest
import requests


class Peers:
    def __init__(self):
        self.secrets, self.flavors, self.images = {}, {"m1.medium", "m1.small"}, {"img-1": "img-1", "k3s-ubuntu": "img-1", "img-2": "img-2"}
        self.versions, self.networks = {}, {"ext": "net-ext"}   # what an image says, by its id
        self.limits, self.away, self.seen = {}, set(), []

    def request(self, method, url, **kw):
        path = url.split("/", 3)[3]
        self.seen.append((method, path, kw.get("headers") or {}))
        if any(part in path for part in self.away):
            raise requests.ConnectionError("away")
        kind, _, ref = path.rpartition("/")
        if path == "internal/secrets":
            sid = f"key-{len(self.secrets) + 1}"
            self.secrets[sid] = kw["json"]
            return self.answer(201, {"id": sid})
        if kind == "internal/secrets":
            if method == "DELETE":
                return self.answer(204 if self.secrets.pop(ref, None) else 404)
            return self.answer(200, {"payload": self.secrets[ref]["payload"]}) if ref in self.secrets else self.answer(404)
        if kind == "flavors":
            return self.answer(200, {"name": ref}) if ref in self.flavors else self.answer(404)
        if kind == "images":
            sid = self.images.get(ref)
            return self.answer(200, {"id": sid, "properties": {"k3s_version": self.versions[sid]} if sid in self.versions else {}}) if sid else self.answer(404)
        if kind == "networks":
            return self.answer(200, {"id": self.networks[ref]}) if ref in self.networks else self.answer(404)
        if path.endswith("/quota"):
            return self.answer(200, self.limits)
        raise AssertionError(f"not expected: {method} {url}")

    @staticmethod
    def answer(code, body=None):
        def raise_for_status():
            if code >= 400:
                raise requests.HTTPError(str(code))
        return SimpleNamespace(status_code=code, ok=code < 400, json=lambda: body, raise_for_status=raise_for_status)

    def tokens(self, n=1):
        return json.loads(self.secrets[f"key-{n}"]["payload"])


@pytest.fixture(autouse=True)
def peers(monkeypatch):
    p = Peers()
    for name, port in (("KEY_MANAGER", 8014), ("COMPUTE", 8003), ("IMAGE", 8002), ("NETWORKING", 8001)):
        monkeypatch.setenv(f"{name}_API_URL", f"http://peer.test:{port}")
    for method in ("get", "post", "delete"):
        monkeypatch.setattr(requests, method, lambda url, _m=method.upper(), **kw: p.request(_m, url, **kw))
    monkeypatch.setattr("shared.rpc.RPCClient", lambda *a, **k: SimpleNamespace(publish_event=lambda kind, payload: None))
    return p
