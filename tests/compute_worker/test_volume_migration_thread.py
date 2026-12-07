"""The disk copy of an online volume migration runs in its own thread and is written to a journal first: the message is
acknowledged at once (a copy can outlive the broker's patience), and a restarted worker finishes from the journal. From the
moment a copy is about to pivot, a restart never deletes either volume."""
import logging
import json
import threading
from pathlib import Path

import pytest

pytest.importorskip("fastapi")

from services.compute_worker.app import libvirt_driver, main, volume_manager  # noqa: E402

VOLUME_ID = "11111111-2222-3333-4444-555555555555"
IQN = "iqn.2026-10.io.cloudx:vol-111111112222333344445555"
OLD_DEVICE = f"/dev/disk/by-path/ip-192.168.10.11:3260-iscsi-{IQN}-lun-0"
NEW_DEVICE = "/dev/vg/vol-1"   # the new LV is on this node


class FakeRpc:
    def __init__(self, *a, **k):
        self.casts = []

    def cast(self, queue, method, payload):
        self.casts.append((queue, method, payload))

    def close(self):
        pass


@pytest.fixture
def env(monkeypatch, tmp_path):
    state = {"copies": [], "saved": [], "disconnects": [], "updates": [], "copy_error": None, "source": OLD_DEVICE,
             "domain": "RUNNING", "gate": None, "entered": threading.Event(), "seen_journal": [], "rpc": FakeRpc()}
    monkeypatch.setattr(volume_manager, "COMPUTE_HOST", "comp02")
    monkeypatch.setattr(volume_manager, "NFS_FILE_WAIT_SECONDS", 0)
    monkeypatch.setattr(volume_manager, "JOURNAL_DIR", tmp_path / "journal")
    monkeypatch.setattr(volume_manager, "connect", lambda volume, rpc: Path(volume["path"]))
    monkeypatch.setattr(volume_manager, "disconnect", lambda vid, host, rpc, session=None: state["disconnects"].append((vid, host, session)))

    def disk_source(domain, target):
        if isinstance(state["source"], Exception):
            raise state["source"]
        return state["source"]

    def block_copy(domain, target, dest, *, on_pivot=None, **kw):
        state["copies"].append(str(dest))
        state["copy_secret"] = kw.get("encryption_secret")
        state["seen_journal"].append(volume_manager.pending())
        state["entered"].set()
        if state["gate"]:
            state["gate"].wait(5)
        if state["copy_error"]:
            raise state["copy_error"]
        if kw.get("should_stop") and kw["should_stop"]():
            raise libvirt_driver.MigrationCancelled("the copy of sda of mini-os-vm-1 was cancelled")
        on_pivot()
        state["seen_journal"].append(volume_manager.pending())
        state["source"] = str(dest)

    def save_disk(domain, target, path, max_iops=None, max_throughput=None, encryption_secret=None):
        state["save_secret"] = encryption_secret
        state["saved"].append((target, str(path)))
        if state["source"] == OLD_DEVICE and state["domain"] == "SHUTOFF":
            state["source"] = str(path)

    monkeypatch.setattr(libvirt_driver, "disk_source", disk_source)
    monkeypatch.setattr(libvirt_driver, "block_copy", block_copy)
    monkeypatch.setattr(libvirt_driver, "save_disk", save_disk)
    monkeypatch.setattr(libvirt_driver, "domain_state", lambda name: state["domain"])
    state["throttled"] = []
    monkeypatch.setattr(libvirt_driver, "set_live_throttle",
                        lambda domain, target, path, **limits: state["throttled"].append((target, str(path), limits)))
    return state


def payload(**kw):
    return {"id": "srv-1", "libvirt_domain_name": "mini-os-vm-1", "root": False,
            "volume": {"volume_id": VOLUME_ID, "path": "/dev/vg/vol-1", "backend": "lvm", "host": "comp01", "target_dev": "sda"},
            "new_volume": {"volume_id": VOLUME_ID, "path": NEW_DEVICE, "backend": "lvm", "host": "comp02"}, **kw}


def run(env, args, **kw):
    volume_manager.migrate_attached_volume(args, env["rpc"], update_server=lambda sid, fields: env["updates"].append((sid, fields)),
                                           **kw)


# ── a normal run ──────────────────────────────────────────────────────────────

def test_the_journal_knows_the_old_disk_before_the_copy_and_marks_the_pivot_before_it_happens(env):
    run(env, payload())

    before, at_pivot = env["seen_journal"]
    assert before[0]["_old_device"] == OLD_DEVICE and not before[0]["_pivoting"]
    assert at_pivot[0]["_pivoting"] is True and at_pivot[0]["_dest"] == NEW_DEVICE


def test_a_moved_root_disk_updates_the_servers_disk_path(env):
    run(env, payload(root=True))

    assert env["updates"] == [("srv-1", {"disk_path": NEW_DEVICE})]


def test_a_data_disk_leaves_the_disk_path_alone(env):
    run(env, payload())

    assert env["updates"] == []


# ── a cancel ──────────────────────────────────────────────────────────────────

def aborted(env):
    [(queue, method, body)] = env["rpc"].casts
    assert method == "abort_online_migration"
    return body


def test_a_copy_cancelled_before_it_starts_reaches_neither_the_new_volume_nor_libvirt(env, monkeypatch):
    connected = []
    monkeypatch.setattr(volume_manager, "connect", lambda volume, rpc: connected.append(volume) or Path(volume["path"]))

    run(env, payload(), should_stop=lambda: True)

    assert env["copies"] == [] and connected == []
    body = aborted(env)
    assert body["cancelled"] is True and body["new"]["path"] == NEW_DEVICE


def test_a_copy_cancelled_while_it_runs_asks_block_store_to_delete_the_new_volume(env):
    asked = []

    run(env, payload(), should_stop=lambda: asked.append(1) or len(asked) > 1)   # no at the start, yes during the copy

    assert env["copies"] == [NEW_DEVICE] and env["saved"] == [] and env["updates"] == []
    body = aborted(env)
    assert body["cancelled"] is True and "cancel" in body["error"]


def test_a_cancel_is_logged_as_such_and_not_as_an_error(env, caplog):
    caplog.set_level(logging.INFO)

    asked = []
    run(env, payload(), should_stop=lambda: asked.append(1) or len(asked) > 1)   # stopped during the copy

    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert any("cancelled on request" in r.getMessage() for r in caplog.records)


def test_a_failure_that_is_not_a_cancel_is_not_reported_as_one(env):
    env["copy_error"] = libvirt_driver.MigrationError("did not catch up")

    run(env, payload())

    assert not aborted(env).get("cancelled")


# ── NFS ───────────────────────────────────────────────────────────────────────

def test_a_new_nfs_file_this_node_does_not_see_fails_before_the_copy(env, tmp_path):
    missing = str(tmp_path / "vol-1.qcow2")

    run(env, payload(new_volume={"volume_id": VOLUME_ID, "path": missing, "backend": "nfs", "host": None}))

    assert env["copies"] == []
    body = aborted(env)
    assert missing in body["error"] and not body.get("cancelled")


def test_a_new_nfs_file_this_node_sees_is_copied_to(env, tmp_path):
    file = tmp_path / "vol-1.qcow2"
    file.touch()

    run(env, payload(new_volume={"volume_id": VOLUME_ID, "path": str(file), "backend": "nfs", "host": None}))

    assert env["copies"] == [str(file)] and env["rpc"].casts[0][1] == "finish_online_migration"


# ── encrypted ─────────────────────────────────────────────────────────────────

def sealed(**kw):
    p = payload(**kw)
    p["volume"]["encryption_key_id"] = "sec-1"
    return p


def test_an_encrypted_volume_is_copied_with_its_secret(env, monkeypatch):
    monkeypatch.setattr(volume_manager, "luks_secret_for", lambda volume: f"uuid-of-{volume['encryption_key_id']}")

    run(env, sealed())

    assert env["copy_secret"] == "uuid-of-sec-1" and env["rpc"].casts[0][1] == "finish_online_migration"


def test_a_key_that_cannot_be_read_fails_before_the_copy(env, monkeypatch):
    def no_key(volume):
        raise RuntimeError("key-manager unreachable")

    monkeypatch.setattr(volume_manager, "luks_secret_for", no_key)

    run(env, sealed())

    assert env["copies"] == [] and "key-manager" in aborted(env)["error"]


def test_a_restart_around_the_pivot_saves_the_disk_with_its_secret(env):
    env["source"] = NEW_DEVICE

    run(env, sealed(_old_device=OLD_DEVICE, _pivoting=True, _dest=NEW_DEVICE))

    assert env["copies"] == [] and env["save_secret"] == libvirt_driver.luks_secret_uuid("sec-1")


def test_the_worker_tells_the_size_the_guest_sees(monkeypatch):
    monkeypatch.setattr(libvirt_driver, "disk_size", lambda domain, target: 42 if (domain, target) == ("dom-1", "sdc") else 0)

    assert main.HANDLERS["guest_disk_size"]({"libvirt_domain_name": "dom-1", "target_dev": "sdc", "volume_id": VOLUME_ID}) == {"bytes": 42}


# ── after a restart ───────────────────────────────────────────────────────────

def resumed(**kw):
    return payload(**{"root": True, "_old_device": OLD_DEVICE, "_old_session": ["192.168.10.11:3260", IQN], "_pivoting": True,
                      "_dest": NEW_DEVICE, **kw})


def finished(env):
    [(queue, method, body)] = env["rpc"].casts
    assert (queue, method) == ("block-store.comp01", "finish_online_migration")
    return body


def test_a_copy_that_had_pivoted_is_reported_as_done_and_never_copied_again(env):
    env["source"] = NEW_DEVICE

    run(env, resumed())

    assert env["copies"] == [] and env["saved"] == [("sda", NEW_DEVICE)]
    assert not finished(env).get("keep_source")
    assert env["disconnects"] == [(VOLUME_ID, "comp01", ("192.168.10.11:3260", IQN))]
    assert env["updates"] == [("srv-1", {"disk_path": NEW_DEVICE})]


def test_a_guest_found_on_the_new_disk_after_a_restart_gets_the_throttle_of_that_disk(env):
    # the pivot left the old disk's <iotune> on the running guest, and the worker died before it could set the new one
    env["source"] = NEW_DEVICE

    run(env, resumed(volume={**payload()["volume"], "max_iops": 3000, "max_throughput": 125}))

    assert env["throttled"] == [("sda", NEW_DEVICE, {"max_iops": 3000, "max_throughput": 125})]


def test_a_guest_not_seen_on_the_new_disk_gets_no_live_throttle(env):
    env["domain"] = "SHUTOFF"

    run(env, resumed())

    assert env["throttled"] == []


def test_a_guest_found_shut_off_around_the_pivot_gets_the_new_disk_and_both_volumes_stay(env):
    env["domain"] = "SHUTOFF"

    run(env, resumed())

    assert env["copies"] == [] and env["saved"] == [("sda", NEW_DEVICE)]
    body = finished(env)
    assert body["keep_source"] is True and body["warning"]
    assert env["disconnects"] == []


def test_a_domain_that_is_gone_after_the_pivot_mark_never_leads_to_a_delete(env):
    env["source"] = RuntimeError("no domain with matching name")

    run(env, resumed())

    assert env["copies"] == [] and finished(env)["keep_source"] is True


def test_a_pivot_mark_with_the_guest_still_running_on_the_old_disk_copies_again(env):
    run(env, resumed())

    assert env["copies"] == [NEW_DEVICE]


def test_a_copy_that_had_not_reached_the_pivot_is_copied_again(env):
    run(env, payload(_old_device=OLD_DEVICE, _pivoting=False))

    assert env["copies"] == [NEW_DEVICE] and env["rpc"].casts[0][1] == "finish_online_migration"


# ── the handler and its thread ────────────────────────────────────────────────

@pytest.fixture
def handler(env, monkeypatch):
    monkeypatch.setattr(main, "RPCClient", lambda *a, **k: env["rpc"])
    monkeypatch.setattr(main, "conductor_update_server", lambda sid, fields: env["updates"].append((sid, fields)))
    main._volume_copies.clear()
    yield env
    if env["gate"]:
        env["gate"].set()
    for _server, thread in list(main._volume_copies.values()):
        thread.join(5)


def join():
    for _server, thread in list(main._volume_copies.values()):
        thread.join(5)


def test_the_handler_journals_returns_at_once_and_forgets_after_reporting(handler):
    handler["gate"] = threading.Event()

    main.handle_migrate_attached_volume(payload())

    assert handler["entered"].wait(5) and handler["rpc"].casts == []   # returned while the copy is running
    assert [e["volume"]["volume_id"] for e in volume_manager.pending()] == [VOLUME_ID]
    handler["gate"].set()
    join()
    assert handler["rpc"].casts[0][1] == "finish_online_migration" and volume_manager.pending() == []


def test_a_second_delivery_while_the_copy_runs_is_ignored(handler):
    handler["gate"] = threading.Event()
    main.handle_migrate_attached_volume(payload())
    assert handler["entered"].wait(5)

    main.handle_migrate_attached_volume(payload())

    handler["gate"].set()
    join()
    assert handler["copies"] == [NEW_DEVICE]


def test_a_report_that_fails_after_the_pivot_keeps_the_journal_and_deletes_nothing(handler):
    def broken(queue, method, body):
        if method == "finish_online_migration":
            raise RuntimeError("broker gone")
        handler["rpc"].casts.append((queue, method, body))

    handler["rpc"].cast = broken

    main.handle_migrate_attached_volume(payload())
    join()

    assert handler["rpc"].casts == []   # no abort: it would delete the volume the guest is on
    assert volume_manager.pending()[0]["_pivoting"] is True


@pytest.fixture
def api(handler, monkeypatch):
    """compute-api's list of servers, as a restarting worker reads it."""
    handler["servers"] = [{"id": "srv-1", "host": "comp02"}]

    class Reply:
        status_code = 200

        def json(self):
            return {"servers": handler["servers"]}

    def get(url, **k):
        if isinstance(handler["servers"], Exception):
            raise handler["servers"]
        return Reply()

    monkeypatch.setattr(main.requests, "get", get)
    monkeypatch.setattr(main.catalog, "url", lambda name: "http://compute")
    monkeypatch.setattr(main, "COMPUTE_HOST", "comp02")
    monkeypatch.setattr(main, "_rpc", handler["rpc"])
    monkeypatch.setattr(main.time, "sleep", lambda s: None)
    return handler


@pytest.mark.parametrize("servers", [[{"id": "srv-1", "host": "comp09"}], []])
def test_a_pivoted_copy_of_a_server_that_left_this_node_changes_nothing(api, servers, caplog):
    volume_manager.journal(resumed())
    api["servers"] = servers   # evacuated (rebuilt from the old volume) or deleted

    main.resume_volume_migrations()
    join()

    assert api["rpc"].casts == [] and api["copies"] == [] and api["saved"] == []
    assert volume_manager.pending() == [] and VOLUME_ID in caplog.text


def test_an_unpivoted_copy_of_a_server_that_left_this_node_is_given_up(api):
    volume_manager.journal(payload(_old_device=OLD_DEVICE, _pivoting=False))
    api["servers"] = [{"id": "srv-1", "host": "comp09"}]

    main.resume_volume_migrations()
    join()

    [(queue, method, _body)] = api["rpc"].casts
    assert (queue, method) == ("block-store.comp02", "abort_online_migration")
    assert api["copies"] == [] and volume_manager.pending() == []


def test_without_an_answer_from_compute_api_nothing_is_resumed_and_the_journal_stays(api):
    volume_manager.journal(resumed())
    api["servers"] = main.requests.ConnectionError("down")

    main.resume_volume_migrations()
    join()

    assert api["rpc"].casts == [] and len(volume_manager.pending()) == 1


def test_at_worker_start_what_the_journal_holds_is_resumed_and_a_broken_entry_is_skipped(api, caplog):
    handler = api
    volume_manager.journal(resumed())
    (volume_manager.JOURNAL_DIR / "broken.json").write_text("{not json")
    handler["source"] = NEW_DEVICE

    main.resume_volume_migrations()
    join()

    assert handler["rpc"].casts[0][1] == "finish_online_migration"
    assert "broken.json" in caplog.text and volume_manager.pending() == []


def test_waiting_for_a_servers_copies_returns_once_they_ended_and_the_volume_left_migrating(handler, monkeypatch):
    statuses = ["migrating", "migrating", "in-use"]
    asked = []

    class Reply:
        def __init__(self, status):
            self.status_code, self.body = 200, {"status": status}

        def json(self):
            return self.body

    monkeypatch.setattr(main.requests, "get", lambda url, **k: asked.append(url) or Reply(statuses.pop(0)))
    monkeypatch.setattr(main.time, "sleep", lambda s: None)
    handler["gate"] = threading.Event()
    main.handle_migrate_attached_volume(payload())
    assert handler["entered"].wait(5)
    threading.Timer(0.1, handler["gate"].set).start()

    main._wait_for_volume_copies("srv-1", "http://bs")

    assert handler["rpc"].casts and asked[-1] == f"http://bs/internal/volumes/{VOLUME_ID}" and statuses == []


def test_waiting_for_a_server_without_a_copy_asks_nothing(handler, monkeypatch):
    monkeypatch.setattr(main.requests, "get", lambda *a, **k: pytest.fail("nothing to wait for"))

    main._wait_for_volume_copies("srv-other", "http://bs")


@pytest.mark.parametrize("name", ["handle_delete_instance", "handle_relocate_out"])
def test_volumes_are_released_only_after_the_copies_of_the_server_ended(monkeypatch, name):
    steps = []
    monkeypatch.setattr(main.worker, "delete_server", lambda *a: steps.append("destroy"))
    monkeypatch.setattr(main, "_probe_block_store_url", lambda url: "http://bs")
    monkeypatch.setattr(main, "_wait_for_volume_copies", lambda server_id, url: steps.append(f"wait {server_id}"))
    monkeypatch.setattr(main, "_http_post", lambda url, body: steps.append("release") or {})
    monkeypatch.setattr(main, "_http_delete", lambda url: None)
    monkeypatch.setattr(main, "conductor_update_server", lambda *a: None)
    monkeypatch.setattr(main, "_notify_action_finish", lambda *a, **k: None)
    monkeypatch.setattr(main, "endpoint", lambda *a: "http://bs")
    monkeypatch.setattr(main, "_rpc", FakeRpc())

    getattr(main, name)({"id": "srv-1", "_target_host": "n2", "_build": {}})

    assert steps[:3] == ["destroy", "wait srv-1", "release"]


def test_a_journal_entry_is_replaced_whole(env):
    volume_manager.journal(payload())
    volume_manager.journal(payload(_pivoting=True))

    [path] = list(volume_manager.JOURNAL_DIR.iterdir())
    assert json.loads(path.read_text())["_pivoting"] is True
    volume_manager.forget(VOLUME_ID)
    volume_manager.forget(VOLUME_ID)   # twice is fine
    assert volume_manager.pending() == []


# ── cancel messages ───────────────────────────────────────────────────────────

def test_a_cancel_message_stops_the_running_copy(handler):
    handler["gate"] = threading.Event()
    main.handle_migrate_attached_volume(payload())
    assert handler["entered"].wait(5)

    main.handle_cancel_volume_migration({"volume_id": VOLUME_ID})
    handler["gate"].set()
    join()

    assert [c[1] for c in handler["rpc"].casts] == ["abort_online_migration"]
    assert handler["rpc"].casts[0][2]["cancelled"] is True and volume_manager.pending() == []


def test_a_cancel_that_arrives_before_the_copy_stops_it_at_its_start(handler):
    main.handle_cancel_volume_migration({"volume_id": VOLUME_ID})

    main.handle_migrate_attached_volume(payload())
    join()

    assert handler["copies"] == [] and handler["rpc"].casts[0][2]["cancelled"] is True


def test_a_used_cancel_does_not_stop_the_next_move_of_the_volume(handler):
    main.handle_cancel_volume_migration({"volume_id": VOLUME_ID})
    main.handle_migrate_attached_volume(payload())
    join()
    handler["rpc"].casts.clear()

    main.handle_migrate_attached_volume(payload())
    join()

    assert [c[1] for c in handler["rpc"].casts] == ["finish_online_migration"]


def test_a_cancel_older_than_an_hour_is_dropped(handler, monkeypatch):
    main.handle_cancel_volume_migration({"volume_id": VOLUME_ID})
    later = main.time.monotonic() + main.CANCEL_KEEP_SECONDS + 1
    monkeypatch.setattr(main.time, "monotonic", lambda: later)

    main.handle_migrate_attached_volume(payload())
    join()

    assert [c[1] for c in handler["rpc"].casts] == ["finish_online_migration"]


def test_a_cancel_without_a_volume_id_is_ignored(handler):
    main.handle_cancel_volume_migration({})

    assert main._cancelled_copies == {}
