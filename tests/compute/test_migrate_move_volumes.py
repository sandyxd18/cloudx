"""migrate of a SHUTOFF server with move_volumes: its LVM volumes on its node go with it to the target node. compute-api
asks block-store first (dry run) and hands the list to the source worker; the build waits for the copies."""
import time
from pathlib import Path

import pytest
from fastapi import HTTPException

from tests.stack import fresh_service

ADMIN = {"sub": "u1", "role": "admin", "project_id": "p1"}


@pytest.fixture
def env(monkeypatch, tmp_path: Path):
    for key in ("IMAGE_API_URL", "NETWORKING_API_URL", "BLOCK_STORE_API_URL"):
        monkeypatch.setenv(key, "http://peer.test:1")
    svc = fresh_service("compute", monkeypatch, tmp_path)
    db = svc.SessionLocal()
    db.add(svc.Server(id="srv-1", name="vm", project_id="p1", image_id="img1", root_volume_id="vol-root", flavor="tiny",
                      network_id="net1", port_id="port1", host="node-1", status="SHUTOFF"))
    db.add_all([svc.ComputeService(host=h, disabled=False, forced_down=False) for h in ("node-1", "node-2")])
    db.commit()
    volumes = {
        "vol-root": {"id": "vol-root", "attached_to_server_id": "srv-1", "backend": "lvm", "host": "node-1", "size_gb": 10},
        "vol-data": {"id": "vol-data", "attached_to_server_id": "srv-1", "backend": "lvm", "host": "node-1.lab", "size_gb": 20,
                     "target_device": "/dev/sdb"},
        "vol-far":  {"id": "vol-far", "attached_to_server_id": "srv-1", "backend": "lvm", "host": "stor-9", "size_gb": 5,
                     "target_device": "/dev/sdc"},
        "vol-rbd":  {"id": "vol-rbd", "attached_to_server_id": "srv-1", "backend": "ceph", "host": None, "size_gb": 5,
                     "target_device": "/dev/sdd"},
        "vol-else": {"id": "vol-else", "attached_to_server_id": "srv-2", "backend": "lvm", "host": "node-1", "size_gb": 5},
    }
    env = type("Env", (), {})()
    env.svc, env.db, env.ops, env.casts, env.asked, env.refuse = svc, db, svc.ops, [], [], {}

    def block_get(path):
        return {"items": list(volumes.values())} if path == "/volumes" else volumes[path.rsplit("/", 1)[-1]]

    def block_post(path, payload):
        env.asked.append((path, payload))
        vid = path.split("/")[3]
        if vid in env.refuse:
            raise HTTPException(status_code=env.refuse[vid][0], detail=env.refuse[vid][1])
        return {"volume_id": vid, "node": payload["node"], "dry_run": True}

    monkeypatch.setattr(env.ops.clients, "block_get", block_get)
    monkeypatch.setattr(env.ops.clients, "block_post", block_post)
    monkeypatch.setattr(env.ops.clients, "api_get", lambda path: {"id": "port1", "mac_address": "00:11:22:33:44:55", "ip_address": "10.0.0.5"})
    monkeypatch.setattr(env.ops.clients, "cast_to_worker", lambda method, args: env.casts.append((method, args)))
    yield env
    db.close()


def migrate(env, host="node-2", move=True):
    return env.ops._relocate("srv-1", host, ADMIN, env.db, False, move_volumes=move)


def server(env):
    env.db.expire_all()
    s = env.db.get(env.svc.Server, "srv-1")
    return s.status, s.host


def test_the_servers_lvm_volumes_on_its_node_go_with_it(env):
    before = time.time()

    res = migrate(env)

    assert res["moving_volumes"] == ["vol-root", "vol-data"] and res["staying_volumes"] == []
    assert [(p, b) for p, b in env.asked] == [
        ("/internal/volumes/vol-root/move-to-node", {"node": "node-2", "server_id": "srv-1", "dry_run": True}),
        ("/internal/volumes/vol-data/move-to-node", {"node": "node-2", "server_id": "srv-1", "dry_run": True})]
    [(method, payload)] = env.casts
    assert method == "relocate_out"
    assert payload["_move_volumes"] == ["vol-root", "vol-data"] and payload["_move_node"] == "node-2"
    deadline = payload["_build"]["_volume_wait_deadline"]
    assert before + 30 * 120 + 600 <= deadline <= time.time() + 30 * 120 + 600   # 30 GB: past the 1 h floor
    assert server(env) == ("MIGRATING", "node-2")


def test_the_wait_is_at_least_an_hour_for_small_volumes(env):
    env.refuse["vol-data"] = (409, "a volume with snapshots cannot be moved to another node")
    before = time.time()

    payload = migrate(env) and env.casts[0][1]

    assert payload["_build"]["_volume_wait_deadline"] >= before + 3600


def test_a_volume_block_store_refuses_stays_and_the_server_still_moves(env):
    env.refuse["vol-data"] = (409, "a volume with snapshots cannot be moved to another node")

    res = migrate(env)

    assert res["moving_volumes"] == ["vol-root"]
    assert res["staying_volumes"] == [{"id": "vol-data", "reason": "a volume with snapshots cannot be moved to another node"}]
    assert env.casts[0][1]["_move_volumes"] == ["vol-root"]


def test_without_move_volumes_nothing_is_asked(env):
    res = migrate(env, move=False)

    assert env.asked == [] and "_move_volumes" not in env.casts[0][1] and "moving_volumes" not in res


@pytest.mark.parametrize("change,host,code", [
    ({"status": "ACTIVE"}, "node-2", 409),
    ({}, None, 400),
    ({}, "node-1", 400),
], ids=["running", "no-host", "same-node"])
def test_what_is_refused_changes_nothing(env, change, host, code):
    s = env.db.get(env.svc.Server, "srv-1")
    for k, v in change.items():
        setattr(s, k, v)
    env.db.commit()
    before = server(env)

    with pytest.raises(HTTPException) as e:
        migrate(env, host=host)

    assert e.value.status_code == code
    assert env.casts == [] and env.asked == [] and server(env) == before


def test_a_block_store_without_an_answer_changes_nothing(env):
    env.refuse["vol-root"] = (502, "connection refused")

    with pytest.raises(HTTPException) as e:
        migrate(env)

    assert e.value.status_code == 503 and "block-store" in e.value.detail
    assert env.casts == [] and server(env) == ("SHUTOFF", "node-1")


def test_the_route_takes_move_volumes(env):
    assert env.svc.schemas.MoveIn(host="node-2", move_volumes=True).move_volumes is True
    assert env.svc.schemas.MoveIn().move_volumes is False
