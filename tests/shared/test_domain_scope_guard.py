"""Domain-scoped tokens: accepted by every service (read, change, delete in the domain's projects), but creating a
resource needs a project-scoped token. ACCEPT_DOMAIN_SCOPE=false refuses them; =true (billing) skips the create rule."""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import Depends, FastAPI, HTTPException
from fastapi.testclient import TestClient
from jose import jwt
from shared import auth_middleware
from shared.auth_middleware import CurrentUser, UserOrInternal
from sqlalchemy import Column, String, create_engine
from sqlalchemy.orm import Session, declarative_base, sessionmaker
from sqlalchemy.pool import StaticPool

CREATE_REFUSED = "creating a resource needs a project-scoped token"

Base = declarative_base()


class Bucket(Base):
    __tablename__ = "buckets"
    name = Column(String, primary_key=True)
    project_id = Column(String, nullable=True)


engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
Base.metadata.create_all(engine)
SessionLocal = sessionmaker(bind=engine)


def get_db():
    with SessionLocal() as db:
        yield db


app = FastAPI()


@app.get("/servers")
def list_servers(current: CurrentUser):
    return {"project": current["project_id"]}


@app.post("/servers", status_code=201)
def create_server(current: CurrentUser):
    return {"project": current["project_id"]}


@app.post("/servers/{ref}/reboot")
def reboot(ref: str, current: CurrentUser):
    return {"ok": ref}


@app.delete("/servers/{ref}", status_code=204)
def delete(ref: str, current: CurrentUser):
    return None


@app.put("/buckets/{name}", status_code=201)
def put_bucket(name: str, current: CurrentUser, db: Session = Depends(get_db)):
    db.add(Bucket(name=name, project_id=current["project_id"]))
    db.commit()
    return {"name": name}


@app.get("/either")
def either(current: UserOrInternal):
    return {"sub": current["sub"]}


client = TestClient(app, raise_server_exceptions=False)


@pytest.fixture(autouse=True)
def _no_auth_api(monkeypatch):
    monkeypatch.setenv("REVOCATION_CHECK", "false")
    monkeypatch.delenv("ACCEPT_DOMAIN_SCOPE", raising=False)


def token(scope_type="project", project_id="p1", role="member"):
    claims = {"sub": "u", "username": "u", "project_id": project_id, "role": role, "roles": [role],
              "scope_type": scope_type, "domain_id": "d1", "domain_admin": scope_type == "domain",
              "exp": datetime.now(timezone.utc) + timedelta(hours=1)}
    return jwt.encode(claims, auth_middleware.SECRET_KEY, algorithm=auth_middleware.ALGORITHM)


DOMAIN = token("domain", project_id="")


def call(method, path, tok):
    return client.request(method, path, headers={"X-Auth-Token": tok})


def test_domain_token_reads_changes_and_deletes():
    assert call("GET", "/servers", DOMAIN).json() == {"project": ""}
    assert call("GET", "/either", DOMAIN).status_code == 200
    assert call("POST", "/servers/s1/reboot", DOMAIN).status_code == 200   # an action on an existing resource
    assert call("DELETE", "/servers/s1", DOMAIN).status_code == 204


def test_domain_token_cannot_create_on_a_collection():
    r = call("POST", "/servers", DOMAIN)
    assert (r.status_code, r.json()["detail"]) == (400, CREATE_REFUSED)


def test_a_row_without_a_project_is_never_written():
    # PUT /buckets/{name} has a path parameter, so the route rule lets it through: the flush guard stops it
    r = call("PUT", "/buckets/b1", DOMAIN)
    assert (r.status_code, r.json()["detail"]) == (400, CREATE_REFUSED)
    with SessionLocal() as db:
        assert db.get(Bucket, "b1") is None


def test_flush_guard_lets_owned_and_ownerless_rows_through():
    assert call("PUT", "/buckets/b2", token()).status_code == 201
    with SessionLocal() as db:
        db.add(Bucket(name="shared", project_id=None))   # None = no owner on purpose (flavors, public images)
        db.commit()
        assert db.get(Bucket, "shared") is not None


def test_flush_guard_outside_a_request():
    with SessionLocal() as db:
        db.add(Bucket(name="x", project_id=""))
        with pytest.raises(HTTPException) as e:
            db.commit()
        assert e.value.status_code == 400


@pytest.mark.parametrize("value", ["0", "false", "FALSE", "no"])
def test_opt_out_refuses_domain_tokens(monkeypatch, value):
    monkeypatch.setenv("ACCEPT_DOMAIN_SCOPE", value)
    r = call("GET", "/servers", DOMAIN)
    assert r.status_code == 403 and r.json()["detail"] == "project-scoped token required"
    assert call("GET", "/either", DOMAIN).status_code == 403


@pytest.mark.parametrize("value", ["1", "true", "TRUE", "yes"])
def test_full_opt_in_skips_the_create_rule(monkeypatch, value):
    monkeypatch.setenv("ACCEPT_DOMAIN_SCOPE", value)   # billing: it decides itself what a domain token may create
    assert call("POST", "/servers", DOMAIN).status_code == 201


def test_project_and_system_tokens_unaffected():
    assert call("GET", "/servers", token("project")).json() == {"project": "p1"}
    assert call("POST", "/servers", token("project")).status_code == 201
    assert call("POST", "/servers", token("system", role="admin")).status_code == 201


def test_internal_token_still_bypasses(monkeypatch):
    monkeypatch.setenv("INTERNAL_TOKEN", "secret123")
    r = client.get("/either", headers={"X-Internal-Token": "secret123"})
    assert r.status_code == 200 and r.json() == {"sub": "internal"}
