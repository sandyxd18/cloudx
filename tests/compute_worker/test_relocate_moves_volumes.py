"""Cold migration with move_volumes: the source worker asks block-store to move the released volumes to the target, then
casts the build without waiting; the build on the target waits while any of its volumes is still migrating."""
import time

import pytest
from shared.rpc import host_queue

import services.compute_worker.app.main as main
from services.compute_worker.app.config import COMPUTE_HOST


class Reply:
    def __init__(self, status_code, body):
        self.status_code, self._body = status_code, body

    def json(self):
        return self._body


@pytest.fixture
def source(monkeypatch):
    steps, answers = [], {}
    monkeypatch.setattr(main.worker, "delete_server", lambda *a: steps.append(("destroy",)))
    monkeypatch.setattr(main, "_probe_block_store_url", lambda url: "http://bs")
    monkeypatch.setattr(main, "_wait_for_volume_copies", lambda server_id, url: None)
    monkeypatch.setattr(main, "_disconnect_volume", lambda *a: None)
    monkeypatch.setattr(main, "_volume_host", lambda *a: "node-1")
    monkeypatch.setattr(main, "_http_post", lambda url, body: steps.append(("post", url, body)) or answers.get(url, {}))
    monkeypatch.setattr(main, "endpoint", lambda *a: "http://bs")
    monkeypatch.setattr(main, "conductor_mark_error", lambda *a: steps.append(("error",)))
    monkeypatch.setattr(main, "_notify_action_finish", lambda *a, **k: None)
    monkeypatch.setattr(main._rpc, "cast", lambda queue, method, args: steps.append(("cast", queue, method)))
    return steps, answers


def relocate(**extra):
    main.handle_relocate_out({"id": "srv-1", "_root_volume_id": "vol-root", "_target_host": "node-2", "_build": {"id": "srv-1"},
                              **extra})


def test_the_released_volumes_are_sent_to_the_target_before_the_build(source):
    steps, _ = source

    relocate(_move_volumes=["vol-root", "vol-data"], _move_node="node-2")

    assert steps == [
        ("destroy",),
        ("post", "http://bs/servers/srv-1/volumes/detach-all", {}),
        ("post", "http://bs/internal/volumes/vol-root/move-to-node", {"node": "node-2", "server_id": "srv-1"}),
        ("post", "http://bs/internal/volumes/vol-data/move-to-node", {"node": "node-2", "server_id": "srv-1"}),
        ("cast", host_queue("compute", "node-2"), "build_instance")]


def test_a_refused_move_leaves_the_volume_and_the_build_still_goes(source):
    steps, answers = source
    answers["http://bs/internal/volumes/vol-root/move-to-node"] = None   # _http_post logged the refusal

    relocate(_move_volumes=["vol-root"], _move_node="node-2")

    assert steps[-1] == ("cast", host_queue("compute", "node-2"), "build_instance")
    assert ("error",) not in steps


def test_without_volumes_to_move_nothing_is_asked(source):
    steps, _ = source

    relocate()

    assert not any(s[0] == "post" and "move-to-node" in s[1] for s in steps)


@pytest.fixture
def build(monkeypatch):
    seen = {"cast": [], "errors": [], "spawned": [], "volumes": {}}
    monkeypatch.setattr(main, "endpoint", lambda *a, **k: "http://bs.test")
    monkeypatch.setattr(main, "_probe_block_store_url", lambda url: url)
    monkeypatch.setattr(main.requests, "get", lambda url, **k: Reply(200, seen["volumes"][url.rsplit("/", 1)[-1]]))
    monkeypatch.setattr(main.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(main._rpc, "cast", lambda queue, method, args: seen["cast"].append((queue, method, args)))
    monkeypatch.setattr(main, "conductor_mark_error", lambda server_id, message: seen["errors"].append(message))
    monkeypatch.setattr(main, "conductor_update_server", lambda *a: None)
    monkeypatch.setattr(main, "_notify_action_finish", lambda *a, **k: None)
    monkeypatch.setattr(main, "_disconnect_volume", lambda *a, **k: None)
    monkeypatch.setattr(main, "_http_post", lambda *a, **k: {})
    monkeypatch.setattr(main.volume_manager, "connect", lambda vol, rpc: "/dev/vol")
    monkeypatch.setattr(main.worker, "spawn_server", lambda server_id, args: seen["spawned"].append(server_id) or {})

    def run(data_status, **args):
        seen["volumes"].update({"vol-root": {"status": "available", "path": "/dev/vg/root", "host": "node-2"},
                                "vol-data": {"status": data_status, "path": "/dev/vg/data", "host": "node-2"}})
        main.handle_build_instance({"id": "srv-1", "_root_volume_id": "vol-root", "_block_store_url": "http://bs.test",
                                    "root_volume": {}, "_data_volumes": [{"id": "vol-data", "target_device": "sdb"}], **args})
        return seen

    return run


def test_a_data_volume_still_migrating_sends_the_build_to_the_back_of_the_queue(build):
    deadline = time.time() + 7200

    seen = build("migrating", _volume_wait_deadline=deadline)

    assert seen["spawned"] == [] and seen["errors"] == []
    [(queue, method, args)] = seen["cast"]
    assert (queue, method) == (host_queue("compute", COMPUTE_HOST), "build_instance")
    assert args["_volume_wait_deadline"] == deadline


def test_a_data_volume_still_migrating_after_the_deadline_ends_in_error(build):
    seen = build("migrating", _volume_wait_deadline=time.time() - 1)

    assert seen["spawned"] == [] and seen["cast"] == []
    assert len(seen["errors"]) == 1 and "vol-data" in seen["errors"][0]


@pytest.mark.parametrize("data_status", ["available", "in-use"])
def test_data_volumes_that_are_not_moving_do_not_hold_the_build(build, data_status):
    seen = build(data_status)

    assert seen["spawned"] == ["srv-1"] and seen["cast"] == []
