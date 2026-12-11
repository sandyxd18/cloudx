"""A consistent group snapshot pauses the guests of the group's volumes for the moment the snapshots are taken. The compute
worker pauses a running guest only, resumes only a guest it paused itself, and resumes it on its own when nobody does."""
import threading

import pytest

pytest.importorskip("fastapi")

from services.compute_worker.app import guest_freeze, libvirt_driver, main  # noqa: E402


@pytest.fixture
def libvirt(monkeypatch):
    state = {"dom": "RUNNING"}
    calls = []

    def pause(name):
        calls.append(("pause", name))
        state[name] = "PAUSED"

    def resume(name):
        calls.append(("resume", name))
        state[name] = "RUNNING"

    monkeypatch.setattr(libvirt_driver, "domain_state", lambda name: state.get(name))
    monkeypatch.setattr(libvirt_driver, "pause", pause)
    monkeypatch.setattr(libvirt_driver, "resume", resume)
    guest_freeze.reset()
    yield state, calls
    guest_freeze.reset()


def test_a_running_guest_is_paused_and_resumed(libvirt):
    state, calls = libvirt
    assert guest_freeze.freeze({"libvirt_domain_name": "dom", "max_seconds": 60}) == {"paused": True}
    assert state["dom"] == "PAUSED" and guest_freeze.frozen() == {"dom"}
    assert guest_freeze.thaw({"libvirt_domain_name": "dom"}) == {"resumed": True}
    assert state["dom"] == "RUNNING" and guest_freeze.frozen() == set()
    assert calls == [("pause", "dom"), ("resume", "dom")]


@pytest.mark.parametrize("before", ["PAUSED", "SHUTOFF", "SUSPENDED", None])
def test_a_guest_that_does_not_run_is_left_alone_and_never_resumed(libvirt, before):
    state, calls = libvirt
    state["dom"] = before
    assert guest_freeze.freeze({"libvirt_domain_name": "dom"}) == {"paused": False}
    assert guest_freeze.thaw({"libvirt_domain_name": "dom"}) == {"resumed": False}
    assert calls == [] and state["dom"] == before   # a guest its user paused stays paused


def test_a_guest_nobody_resumes_is_resumed_when_its_time_is_up(libvirt):
    state, _ = libvirt
    assert guest_freeze.freeze({"libvirt_domain_name": "dom", "max_seconds": 0.05})["paused"]
    for t in threading.enumerate():
        if t.name.startswith("guest-thaw"):
            t.join(5)
    assert state["dom"] == "RUNNING" and guest_freeze.frozen() == set()
    assert guest_freeze.thaw({"libvirt_domain_name": "dom"}) == {"resumed": False}


def test_a_pause_that_fails_is_an_error_and_leaves_nothing_frozen(libvirt, monkeypatch):
    monkeypatch.setattr(libvirt_driver, "pause", lambda name: (_ for _ in ()).throw(RuntimeError("libvirt down")))
    with pytest.raises(RuntimeError):
        guest_freeze.freeze({"libvirt_domain_name": "dom"})
    assert guest_freeze.frozen() == set()


def test_the_handlers_answer_calls(libvirt):
    assert main.HANDLERS["freeze_guest"] is guest_freeze.freeze
    assert main.HANDLERS["thaw_guest"] is guest_freeze.thaw


def test_the_power_sync_leaves_a_frozen_guest_alone(libvirt, monkeypatch):
    state, _ = libvirt
    guest_freeze.freeze({"libvirt_domain_name": "dom", "max_seconds": 60})
    servers = [{"id": "srv-1", "name": "vm", "status": "ACTIVE", "libvirt_domain_name": "dom"}]
    monkeypatch.setattr(main, "reconcile_stale_domains", lambda: None)
    monkeypatch.setattr(main._rpc, "call", lambda *a, **kw: {"servers": servers})
    updates = []
    monkeypatch.setattr(main, "conductor_update_server", lambda sid, fields: updates.append((sid, fields)))
    monkeypatch.setattr(main.libvirt_driver, "get_all_domain_states", lambda: {"dom": "PAUSED"})
    main.sync_power_states()
    assert updates == []
    guest_freeze.thaw({"libvirt_domain_name": "dom"})
    main.sync_power_states()
    assert updates == [("srv-1", {"status": "PAUSED"})]   # libvirt still says PAUSED here: the sync works again
