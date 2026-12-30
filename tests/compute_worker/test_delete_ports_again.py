"""The port of a deleted server is asked for again when networking could not delete it: nobody else ever would."""
import threading
import types

import pytest
import requests

pytest.importorskip("fastapi")
from services.compute_worker.app import main  # noqa: E402


@pytest.fixture
def net(monkeypatch):
    seen = types.SimpleNamespace(answers=[], asked=[], slept=[])

    def delete(url, **kwargs):
        seen.asked.append(url)
        a = seen.answers.pop(0)
        if isinstance(a, Exception):
            raise a
        return types.SimpleNamespace(status_code=a, text="")

    monkeypatch.setattr(main.requests, "delete", delete)
    monkeypatch.setattr(main.time, "sleep", seen.slept.append)
    return seen


def ask():
    if thread := main._delete_port("http://net/internal/ports/p1"):
        thread.join(5)


@pytest.mark.parametrize("answers", [[200], [404], [requests.ReadTimeout("slow"), 200], [502, requests.ReadTimeout("slow"), 404]])
def test_it_is_asked_until_the_port_is_gone(net, answers):
    net.answers = list(answers)
    ask()
    assert len(net.asked) == len(answers) and len(net.slept) == len(answers) - 1


def test_a_refusal_is_not_asked_again(net):
    net.answers = [401]
    ask()
    assert len(net.asked) == 1


def test_it_ends(net):
    net.answers = [502] * 50
    ask()
    assert len(net.asked) == 5


def test_the_queue_does_not_wait_for_it(net, monkeypatch):
    free = threading.Event()
    monkeypatch.setattr(main.time, "sleep", lambda s: free.wait(5))
    net.answers = [502, 200]
    thread = main._delete_port("http://net/internal/ports/p1")
    assert thread.is_alive() and len(net.asked) == 1
    free.set()
    thread.join(5)
    assert len(net.asked) == 2


@pytest.mark.parametrize("fails", [False, True])
def test_a_detached_port_is_let_go_of(net, monkeypatch, fails):
    def detach(data):
        assert net.asked == []   # first the interface, then the port
        if fails:
            raise RuntimeError("no domain")
    monkeypatch.setattr(main.worker, "detach_port", detach)
    net.answers = [200]
    main.handle_detach_port({"id": "s1", "port": {"id": "p1"}, "_networking_url": "http://net"})
    assert net.asked == ["http://net/internal/ports/p1/binding?device_id=s1"]
