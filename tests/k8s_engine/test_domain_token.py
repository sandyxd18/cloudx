"""k8s-engine: a domain-scoped token sees the templates and clusters of its domain's projects, nothing else."""
import importlib
import os
import time
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from jose import jwt
from shared import domain


def tok(**claims):
    base = {"sub": "u", "role": "member", "exp": datetime.now(timezone.utc) + timedelta(hours=1)}
    return {"Authorization": "Bearer " + jwt.encode({**base, **claims}, os.environ["AUTH_SECRET_KEY"], algorithm="HS256")}


DOMAIN = tok(project_id="", scope_type="domain", domain_id="d1", domain_admin=True)


@pytest.fixture
def k8s(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'k8s.sqlite'}")
    monkeypatch.setenv("REVOCATION_CHECK", "false")
    monkeypatch.delenv("ACCEPT_DOMAIN_SCOPE", raising=False)
    monkeypatch.setitem(domain._cache, "d1", (time.monotonic() + 600, ["pa"]))
    import services.k8s_engine.app.main as m
    m = importlib.reload(m)
    m.Base.metadata.create_all(bind=m.engine)
    with m.SessionLocal() as db:
        for pid in ("pa", "pb", "default"):
            db.add(m.ClusterTemplate(id=f"t-{pid}", name=f"t-{pid}", k8s_version="v1", master_flavor="f", worker_flavor="f",
                                     image_id="i", network_driver="ovn", volume_driver="csi", project_id=pid))
        db.commit()
    m.client = TestClient(m.app)
    return m


def test_domain_token_lists_its_domain_only(k8s):
    r = k8s.client.get("/cluster-templates", headers=DOMAIN)
    assert r.status_code == 200 and [t["id"] for t in r.json()] == ["t-pa"]


def test_domain_token_reaches_its_domain_and_not_others(k8s):
    assert k8s.client.get("/cluster-templates/t-pa", headers=DOMAIN).status_code == 200
    assert k8s.client.get("/cluster-templates/t-pb", headers=DOMAIN).status_code == 404
    assert k8s.client.delete("/cluster-templates/t-default", headers=DOMAIN).status_code == 404
    assert k8s.client.delete("/cluster-templates/t-pa", headers=DOMAIN).status_code == 204


def test_domain_token_cannot_create(k8s):
    r = k8s.client.post("/cluster-templates", headers=DOMAIN, json={"name": "x", "k8s_version": "v1", "master_flavor": "f",
                        "worker_flavor": "f", "image_id": "i", "network_driver": "ovn", "volume_driver": "csi"})
    assert r.status_code == 400


def test_project_token_still_sees_its_own_project_only(k8s):
    h = tok(project_id="pb")
    assert [t["id"] for t in k8s.client.get("/cluster-templates", headers=h).json()] == ["t-pb"]
    assert k8s.client.get("/cluster-templates/t-pa", headers=h).status_code == 404
