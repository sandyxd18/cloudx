"""A long run asks its services all the time: one that is away for a moment, or a database that changes its primary, does not make
the whole stack fail and go back."""
import pytest
import requests

from services.orchestration.app import engine as eng


class Answer:
    content = b"{}"
    text = "down"

    def __init__(self, status): self.status_code = status
    def json(self): return {"status": "ACTIVE"}


@pytest.fixture
def service(monkeypatch):
    asked = []

    def answers(*todo):
        def request(method, url, **kw):
            asked.append(method)
            a = todo[min(len(asked), len(todo)) - 1]
            if isinstance(a, Exception):
                raise a
            return Answer(a)
        monkeypatch.setattr(eng.requests, "request", request)
        return asked
    monkeypatch.setattr(eng, "POLL", 0)
    monkeypatch.setattr(eng.catalog, "url", lambda name: "http://x")
    return answers


def api(long=True):
    a = eng.Api("Bearer t")
    a.renew = (lambda: "Bearer u") if long else None
    return a


def test_a_question_is_asked_again(service):
    asked = service(503, requests.ConnectionError("refused"), 500, 200)
    assert api().call("compute", "GET", "/servers/s") == {"status": "ACTIVE"} and len(asked) == 4


def test_nothing_is_made_twice(service):
    asked = service(502, 201)
    with pytest.raises(eng.ResourceFailure, match="502"):
        api().call("compute", "POST", "/servers", {})
    assert len(asked) == 1


def test_a_request_of_a_user_does_not_wait(service):
    asked = service(503, 200)
    with pytest.raises(eng.ResourceFailure, match="503"):
        api(long=False).call("compute", "GET", "/servers/s")
    assert len(asked) == 1


def test_it_ends(service, monkeypatch):
    monkeypatch.setattr(eng, "AWAY", 0.05)
    service(503)
    with pytest.raises(eng.ResourceFailure, match="503"):
        api().call("compute", "GET", "/servers/s")
