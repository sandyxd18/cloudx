"""trigger_crash_dump injects an NMI. Whatever comes of it, the worker reports the action and leaves the status alone."""
import pytest

pytest.importorskip("fastapi")

from services.compute_worker.app import libvirt_driver, main  # noqa: E402

ARGS = {"id": "srv1", "libvirt_domain_name": "mini-os-vm1"}


@pytest.fixture
def seen(monkeypatch):
    seen = {"nmi": [], "closed": 0, "finish": [], "error": None}

    class Domain:
        def injectNMI(self, flags):
            if seen["error"]:
                raise seen["error"]
            seen["nmi"].append(flags)

    class Conn:
        def close(self):
            seen["closed"] += 1

    def status(*a, **k):
        raise AssertionError("the status must not change")

    monkeypatch.setattr(libvirt_driver, "lookup", lambda name: (Conn(), Domain()))
    monkeypatch.setattr(main, "conductor_update_server", status)
    monkeypatch.setattr(main, "conductor_mark_error", status)
    monkeypatch.setattr(main, "_notify_action_finish", lambda *a, **k: seen["finish"].append((a, k)))
    return seen


def test_the_guest_gets_one_nmi(seen):
    main.HANDLERS["trigger_crash_dump"](ARGS)

    assert (seen["nmi"], seen["closed"]) == ([0], 1)
    assert seen["finish"] == [(("srv1", "success"), {"action": "trigger-crash-dump"})]


def test_a_refused_nmi_fails_the_action_not_the_server(seen):
    seen["error"] = RuntimeError("domain is not running")

    main.HANDLERS["trigger_crash_dump"](ARGS)

    assert seen["closed"] == 1
    assert seen["finish"] == [(("srv1", "error", "domain is not running"), {"action": "trigger-crash-dump"})]
