"""Users and projects made in the same moment are not lost at the end of a page."""
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from tests.stack import fresh_service

SAME = datetime(2026, 12, 31, 8)


@pytest.fixture
def client(monkeypatch, tmp_path):
    svc = fresh_service("auth", monkeypatch, tmp_path)
    svc.app.dependency_overrides[svc._require_token] = lambda: {"sub": "u", "role": "admin", "project_id": "p"}
    with svc.SessionLocal() as db:
        for i in range(7):
            db.add(svc.Project(id=f"p{i}", name=f"p{i}", created_at=SAME))
            db.add(svc.User(id=f"u{i}", username=f"u{i}", email=f"u{i}@x", password_hash="x", project_id="p0", created_at=SAME))
        db.commit()
    return TestClient(svc.app)


@pytest.mark.parametrize("what", ["users", "projects"])
def test_pages_of_three_give_everything_once(client, what):
    every, marker = [], None
    for _ in range(10):
        r = client.get(f"/{what}", params={"limit": 3, **({"marker": marker} if marker else {})})
        assert r.status_code == 200, r.text
        page = [x["id"] for x in r.json()["items"]]
        every += page
        if len(page) < 3:
            break
        marker = page[-1]
    assert sorted(every) == [f"{what[0]}{i}" for i in range(7)]
