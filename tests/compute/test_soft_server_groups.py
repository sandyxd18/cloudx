"""The policies soft-anti-affinity and soft-affinity: a wish. The dashboard and the CLI had them, the scheduler did not know them."""
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

NODES = ["n1", "n2", "n3"]


@pytest.fixture
def env(tmp_path, monkeypatch):
    from services.compute.app import service as svc
    from services.compute.app.models import Base, Flavor, Server
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    engine = create_engine(f"sqlite:///{tmp_path}/c.db")
    Base.metadata.create_all(engine)
    monkeypatch.setenv("PLACEMENT_API_URL", "http://placement.test:8006")
    monkeypatch.setattr(svc, "COMPUTE_HOSTS", None)
    monkeypatch.setattr(svc, "compute_hosts", lambda: NODES)
    monkeypatch.setattr(svc, "schedule_host", lambda db, hosts: hosts[0])
    asked, room = [], {"n1", "n2", "n3"}

    def claim(url, json=None, **kw):
        asked.append(json)
        fits = [h for h in NODES if h in room and h not in json["exclude_hosts"] and (json["only_hosts"] is None or h in json["only_hosts"])]
        code = 200 if fits else 409
        return SimpleNamespace(status_code=code, json=lambda: {"host": fits[0]} if fits else {"detail": "full"}, raise_for_status=lambda: None, text="")

    monkeypatch.setattr(svc.requests, "post", claim)
    flavor = Flavor(name="small", vcpus=1, ram_mb=512, disk_gb=1)
    with Session(engine) as db:
        def used(*hosts):
            db.add_all([Server(id=f"s{i}", name=f"s{i}", flavor="small", image_id="i", network_id="n", port_id="p", hostname="h", host=h, server_group_id="g", status="ACTIVE", project_id="p1") for i, h in enumerate(hosts)])
            db.commit()
        group = lambda policy: SimpleNamespace(id="g", policy=policy)   # noqa: E731
        yield SimpleNamespace(svc=svc, db=db, flavor=flavor, used=used, room=room, asked=asked, group=group,
                              claim=lambda policy, **kw: svc.claim_host(db, "new", "p1", flavor, group=group(policy), **kw))


def test_it_takes_another_node_while_there_is_one(env):
    env.used("n1", "n2")
    assert env.claim("soft-anti-affinity") == "n3"


def test_when_every_node_has_one_any_will_do(env):
    env.used("n1", "n2", "n3")
    assert env.claim("soft-anti-affinity") == "n1"
    with pytest.raises(HTTPException):
        env.claim("anti-affinity")


def test_of_nodes_that_all_have_some_it_takes_the_one_with_the_fewest(env):
    env.used("n1", "n1", "n2", "n3", "n3", "n3")
    assert env.claim("soft-anti-affinity") == "n2" and env.claim("soft-affinity") == "n3"
    env.room -= {"n2", "n3"}
    assert env.claim("soft-anti-affinity") == "n1" and env.claim("soft-affinity") == "n1"


def test_when_the_other_nodes_are_full_it_shares_one(env):
    env.used("n1")
    env.room.clear(); env.room.add("n1")
    assert env.claim("soft-anti-affinity") == "n1"
    env.room.clear()
    with pytest.raises(HTTPException) as e:
        env.claim("soft-anti-affinity")
    assert e.value.status_code == 409


def test_soft_affinity_is_the_same_the_other_way_round(env):
    env.used("n2")
    assert env.claim("soft-affinity") == "n2"
    env.room.remove("n2")
    assert env.claim("soft-affinity") == "n1"


def test_the_other_filters_are_no_wishes(env):
    env.used("n1")
    assert env.claim("soft-anti-affinity", host="n1") == "n1"
    with pytest.raises(HTTPException):
        env.claim("soft-anti-affinity", avoid=("n1", "n2", "n3"), host="n1")


def test_without_placement_it_is_the_same(env):
    env.used("n1", "n2")
    pick = lambda policy: env.svc.fallback_host(env.db, env.flavor, group=env.group(policy))   # noqa: E731
    assert pick("soft-anti-affinity") == "n3"
    env.db.query(env.svc.Server).update({"host": "n1"}); env.db.commit()
    assert pick("soft-affinity") == "n1" and pick("soft-anti-affinity") == "n2"


def test_a_policy_that_nobody_knows_is_refused():
    from pydantic import ValidationError
    from services.compute.app.schemas import ServerGroupIn
    assert ServerGroupIn(name="g", policy="soft-affinity").policy == "soft-affinity"
    with pytest.raises(ValidationError):
        ServerGroupIn(name="g", policy="anti-afinity")


def test_apart_from_some_servers(env):
    """Those of a database and its replicas, which are in no group."""
    from services.compute.app.service import Apart
    env.used("n1", "n2")
    place = lambda *ids, project="p1": env.svc.claim_host(env.db, "new", "p1", env.flavor, group=Apart(list(ids), project))   # noqa: E731
    assert place("s0") == "n2" and place("s0", "s1") == "n3"
    assert place("s0", project="p2") == "n1"          # where the servers of others are is not told
    env.room -= {"n2", "n3"}
    assert place("s0", "s1") == "n1"                  # a wish
