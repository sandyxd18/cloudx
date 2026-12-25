from types import SimpleNamespace

import pytest



def test_compute_worker_auto_recovery(monkeypatch):
    import services.compute_worker.app.main as worker_main

    # Mock conductor call to return a server in ACTIVE state whose domain is SHUTOFF
    fake_servers = [
        {
            "id": "srv-1",
            "name": "test-vm-crash",
            "status": "ACTIVE",
            "libvirt_domain_name": "dom-test-1",
        }
    ]

    restarted_domains = []

    monkeypatch.setattr(worker_main._rpc, "call", lambda target, method, args, timeout=10: {"servers": fake_servers})
    monkeypatch.setattr(worker_main.libvirt_driver, "get_all_domain_states", lambda: {"dom-test-1": "SHUTOFF"})
    # Mock libvirt_driver.start
    monkeypatch.setattr(worker_main.libvirt_driver, "start", lambda name: restarted_domains.append(name))
    monkeypatch.setattr(worker_main, "AUTO_RECOVERY", True)

    worker_main.sync_power_states()

    assert "dom-test-1" in restarted_domains


@pytest.fixture
def node(monkeypatch):
    """A server whose guest stops again and again; `at(t)` is one look at it."""
    import services.compute_worker.app.main as w
    server = {"id": "s1", "name": "web", "status": "ACTIVE", "libvirt_domain_name": "d1", "project_id": "p1"}
    node = SimpleNamespace(starts=[], errors=[], events=[], updates=[], server=server, state="SHUTOFF", reason="crashed", w=w)
    monkeypatch.setattr(w._rpc, "call", lambda *a, **k: {"servers": [dict(server)]})
    monkeypatch.setattr(w._rpc, "publish_event", lambda kind, payload: node.events.append((kind, payload)))
    monkeypatch.setattr(w, "reconcile_stale_domains", lambda: None)
    monkeypatch.setattr(w, "AUTO_RECOVERY", True)
    monkeypatch.setattr(w, "_restarts", {})
    monkeypatch.setattr(w, "_node_goes_down", lambda: False, raising=False)
    monkeypatch.setattr(w, "conductor_mark_error", lambda sid, message: node.errors.append(message))
    monkeypatch.setattr(w, "conductor_update_server", lambda sid, fields: node.updates.append(fields))
    monkeypatch.setattr(w.libvirt_driver, "get_all_domain_states", lambda: {"d1": node.state})
    monkeypatch.setattr(w.libvirt_driver, "stop_reason", lambda name: node.reason)
    monkeypatch.setattr(w.libvirt_driver, "start", lambda name: node.starts.append(name))

    def at(t):
        monkeypatch.setattr(w.time, "monotonic", lambda: t)
        w.sync_power_states()
    node.at = at
    return node


def test_a_guest_that_crashed_is_started_and_its_owner_is_told(node):
    node.at(0)
    assert node.starts == ["d1"] and node.updates == node.errors == []
    assert node.events == [("server.auto_restart", {"server_id": "s1", "project_id": "p1", "reason": "crashed", "attempt": 1})]


def test_a_guest_that_keeps_crashing_is_not_started_for_ever(node):
    for t in (0, 30, 60, 90):
        node.at(t)
    assert len(node.starts) == 3
    assert len(node.errors) == 1 and "stopped 4 times in 10 minutes" in node.errors[0] and "crashed" in node.errors[0]


def test_a_crash_now_and_then_is_no_reason_to_give_up(node):
    for t in range(0, 6000, 400):
        node.at(t)
    assert len(node.starts) == 15 and node.errors == []


def test_a_guest_that_cannot_be_started_is_shown_as_stopped(node, monkeypatch):
    def refuse(name):
        raise RuntimeError("no such device")
    monkeypatch.setattr(node.w.libvirt_driver, "start", refuse)
    node.at(0)
    assert node.updates == [{"status": "SHUTOFF"}] and node.events == []


def test_a_guest_that_was_shut_down_from_inside_stays_off(node):
    node.reason = node.w.libvirt_driver.INSIDE
    node.at(0)
    assert node.starts == node.errors == [] and node.updates == [{"status": "SHUTOFF"}]
    assert node.events == [("server.guest_shutdown", {"server_id": "s1", "project_id": "p1"})]


def test_a_guest_that_goes_down_with_its_node_is_not_taken_for_one_that_was_shut_down(node, monkeypatch):
    """libvirt-guests asks every guest to shut down when the node does. They are started again after the reboot."""
    node.reason = node.w.libvirt_driver.INSIDE
    monkeypatch.setattr(node.w, "_node_goes_down", lambda: True)
    node.at(0)
    assert node.starts == node.updates == node.events == []


@pytest.mark.parametrize("said, down", [("stopping\n", True), ("running\n", False), ("degraded\n", False), ("", False)])
def test_the_node_goes_down_when_systemd_says_so(monkeypatch, said, down):
    import services.compute_worker.app.main as w
    monkeypatch.setattr(w, "run", lambda *a, **k: SimpleNamespace(stdout=said, returncode=1), raising=False)
    assert w._node_goes_down() is down
