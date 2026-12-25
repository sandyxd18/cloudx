"""A scaling group never grows because something else is broken."""
import pytest
from services.orchestration_worker.app import main as w

from tests.orchestration.test_scaling_requests import GROUP, when

ASKED = {**GROUP, "requested_action": "scale_out", "requested_reason": "Alarm hot"}


class Answer:
    def __init__(self, status, body=None):
        self.status_code, self.body, self.text = status, body, ""

    def json(self):
        return self.body


@pytest.fixture
def cloud(monkeypatch):
    """What the worker sent; `refuse` is a set of (method, end of the url)."""
    class C:
        sent, refuse = [], set()
    c = C()
    c.sent, c.refuse = [], set()

    def call(method):
        def f(url, **kw):
            c.sent.append((method, url.split("//x/")[1]))
            if any(method == m and url.split("?")[0].endswith(e) for m, e in c.refuse):
                return Answer(503)
            return Answer(200, [{"status": "active", "server_id": "s1", "created_at": "1"}] if url.endswith("/instances") else {"id": "new"})
        return f
    for m in ("get", "post", "delete"):
        monkeypatch.setattr(w.requests, m, call(m))
    monkeypatch.setattr(w, "_peer", lambda s: "http://x")
    monkeypatch.setattr(w, "_group_headers", lambda g: {})
    monkeypatch.setattr(w.time, "sleep", lambda s: None)
    return c


def test_a_server_that_cannot_be_recorded_does_not_stay(cloud):
    cloud.refuse = {("post", "/history")}
    w._check_group({**ASKED, "requested_at": when(5)})
    assert cloud.sent.count(("post", "servers")) == 1 and cloud.sent[-1] == ("delete", "servers/new")
    assert cloud.sent.count(("post", "scaling-groups/g1/history")) == 3


def test_a_recorded_server_stays(cloud):
    w._check_group({**ASKED, "requested_at": when(5)})
    assert not [s for s in cloud.sent if s[0] == "delete"]


def test_without_the_list_of_its_servers_a_group_does_not_change(cloud):
    cloud.refuse = {("get", "/instances")}
    w._check_group({**ASKED, "requested_at": when(5)})
    assert [m for m, _ in cloud.sent] == ["get"]
