"""Two requests at the same moment do not both get the last place of a project: what is in use is counted under a lock that is
the project's, and the service's (services can share a database, and compute waits for networking and block-store)."""
import pytest
from sqlalchemy import event

from tests.stack import fresh_service

BODY = {"max_instances": 1, "max_vcpus": 1, "max_ram_mb": 1, "max_volume_gb": 1, "max_networks": 1, "max_zones": 1}


class Limits:
    status_code = 200

    def json(self):
        return BODY

    def raise_for_status(self):
        pass


def compute(svc, db):
    svc.service._check_project_quota(db, "p1", 0, 0)


def block_store(svc, db):
    svc.service.check_volume_quota(db, "p1", 1, 1)


def networking(svc, db):
    from services.networking.app import quota
    quota.check_quota(db, "p1", svc.Network, "networks")


def dns(svc, db):
    svc._check_quota(db, "p1", "zones", svc.Zone)


@pytest.mark.parametrize("check, key", [(compute, "compute:p1"), (block_store, "block-store:p1"), (networking, "networking:p1"), (dns, "dns:p1")],
                         ids=lambda x: getattr(x, "__name__", ""))
def test_the_project_is_locked_before_anything_is_counted(monkeypatch, tmp_path, check, key):
    import importlib

    import requests

    if check is dns:   # one file, not the package that fresh_service expects
        monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'dns.sqlite'}")
        from services.dns.app import main
        svc = importlib.reload(main)
        svc.Base.metadata.create_all(bind=svc.engine)
    else:
        svc = fresh_service(check.__name__, monkeypatch, tmp_path)
    module = importlib.import_module({"compute": "services.compute.app.service", "block_store": "services.block_store.app.service",
                                      "networking": "services.networking.app.quota", "dns": "services.dns.app.main"}[check.__name__])
    done = []
    monkeypatch.setattr(requests, "get", lambda *a, **k: Limits())
    monkeypatch.setattr(module, "internal_headers", lambda: {})
    monkeypatch.setattr(module, "lock_domain", lambda db, k: done.append(k), raising=False)
    with svc.SessionLocal() as db:
        event.listen(db, "do_orm_execute", lambda state: done.append("read"))
        check(svc, db)
    assert done[0] == key and "read" in done
