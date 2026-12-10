"""A domain-scoped token covers its own domain only, also when it belongs to an admin."""
import time

import pytest
from shared import domain


@pytest.fixture(autouse=True)
def domains(monkeypatch):
    monkeypatch.setitem(domain._cache, "d1", (time.monotonic() + 600, ["pa", "pb"]))
    monkeypatch.setitem(domain._cache, "d2", (time.monotonic() + 600, ["pc"]))


def tok(role):
    return {"role": role, "project_id": "", "scope_type": "domain", "domain_id": "d1", "domain_admin": True}


@pytest.mark.parametrize("role", ["admin", "member"])
def test_domain_token_sees_its_domain(role):
    assert domain.visible_projects(tok(role)) == ["pa", "pb"]
    assert domain.visible_projects(tok(role), "d1") == ["pa", "pb"]
    assert domain.visible_projects(tok(role), "d2") == []
    assert not domain.owns(tok(role), "pc")


def test_admin_project_token_still_sees_everything():
    assert domain.visible_projects({"role": "admin", "project_id": "pa", "scope_type": "project"}) is None
    assert domain.visible_projects({"role": "admin", "project_id": "pa"}, "d2") == ["pc"]
