"""The volumes of a cluster that is deleted with them."""
import json
from types import SimpleNamespace

import pytest

from services.k8s_engine_worker.app import main as w

from .test_reconcile import cluster, env, n  # noqa: F401


@pytest.fixture
def store(env, monkeypatch):  # noqa: F811
    """block-store beside the others; `there`: status and server of each volume, `kept`: those it does not delete."""
    s = SimpleNamespace(there={}, kept=set(), log=[], env=env)
    monkeypatch.setenv("VOLUME_API_URL", "http://store.test:8004")
    monkeypatch.setenv("BLOCK_STORE_API_URL", "http://store.test:8004")
    others = {m: getattr(w.requests, m) for m in ("get", "delete")}

    def ask(method, url, **kw):
        if ":8004/" not in url:
            return others[method](url, **kw)
        vid = url.rsplit("/", 1)[1]
        s.log.append((method, vid, json.loads(kw["headers"]["X-Caller-Claims"])["project_id"]))
        if vid not in s.there:
            return env._r(404)
        status, server = s.there[vid]
        if method == "delete":
            if status == "in-use" or vid in s.kept:
                return env._r(409, {"detail": "no"})
            del s.there[vid]
        return env._r(200, {"id": vid, "status": status, "attachments": [{"server_id": server}] if server else []})
    for m in others:
        monkeypatch.setattr(w.requests, m, lambda url, _m=m, **kw: ask(_m, url, **kw))
    return s


def going(*volumes, nodes=()):
    return {**cluster("DELETING", list(nodes)), "drop_volumes": list(volumes)}


def row_gone(env):  # noqa: F811
    return any(m == "DELETE" and u.endswith("/clusters/cls-1234567890ab") for m, u, _ in env.calls)


def test_they_go_as_the_project_after_the_servers_and_before_the_row(store):
    store.there = {"v1": ("available", None), "v2": ("available", None)}
    w.reconcile_cluster(going("v1", "v2", "v3"))
    assert store.there == {} and {p for *_, p in store.log} == {"p1"} and row_gone(store.env)


def test_nothing_is_deleted_while_a_server_is_there(store):
    store.there, store.env.busy = {"v1": ("available", None)}, {"srv-w"}
    w.reconcile_cluster(going("v1", nodes=[n("worker", "srv-w")]))
    assert store.log == [] and not row_gone(store.env)


def test_one_that_a_server_of_the_cluster_still_has_is_waited_for(store):
    store.there = {"v1": ("in-use", "srv-w")}
    w.reconcile_cluster(going("v1", nodes=[n("worker", "srv-w")]))
    assert not row_gone(store.env)
    store.there = {"v1": ("available", None)}
    w.reconcile_cluster(going("v1", nodes=[n("worker", "srv-w")]))
    assert store.there == {} and row_gone(store.env)


@pytest.mark.parametrize("state", [("in-use", "srv-of-the-user"), ("available", None)])
def test_one_that_cannot_go_does_not_hold_the_cluster(store, state, caplog):
    store.there, store.kept = {"v1": state, "v2": ("available", None)}, {"v1"}
    w.reconcile_cluster(going("v1", "v2"))
    assert list(store.there) == ["v1"] and row_gone(store.env) and "v1" in caplog.text


def test_without_the_wish_nobody_asks_for_them(store):
    store.there = {"v1": ("available", None)}
    w.reconcile_cluster(cluster("DELETING"))
    assert store.log == [] and row_gone(store.env)
