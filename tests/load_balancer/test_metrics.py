"""Samples of load balancers: an ALB from haproxy's statistics, an NLB from the health of its members."""
from types import SimpleNamespace

import pytest

from services.lb_worker.app import main as lbw
from tests.stack import fresh_service

HEAD = "# pxname,svname,scur,bin,bout,status,hrsp_5xx,req_tot,"
LB = {"id": "lb1", "project_id": "p1"}


def rows(tmp_path, monkeypatch, *lines):
    """What read_stats makes of the text that haproxy writes to its socket."""
    text = "\n".join([HEAD, *lines, "", ""]).encode()

    class Socket:
        parts = [text[:50], text[50:], b""]
        def settimeout(self, s): pass
        def connect(self, path): assert path.endswith("lb1/stats.sock")
        def sendall(self, data): assert data == b"show stat\n"
        def recv(self, n): return self.parts.pop(0)
        def close(self): pass
    monkeypatch.setattr(lbw.socket, "socket", lambda family: Socket())
    return lbw.read_stats("lb1")


def test_who_was_not_checked_yet_is_neither_healthy_nor_broken():
    row = lambda i, status, check: {"svname": f"m_{i}", "status": status, "check_status": check}   # noqa: E731
    assert lbw.member_status([row("a", "UP", "INI"), row("b", "UP", "UNK"), row("c", "UP", "L7OK"), row("d", "UP 1/3", "* L4TOUT"), row("e", "DOWN", "INI"), row("f", "no check", "")]) == {
        "c": "ONLINE", "d": "ONLINE", "e": "OFFLINE", "f": "ONLINE"}


def test_an_alb(tmp_path, monkeypatch):
    got = []
    monkeypatch.setattr(lbw, "rates", lbw.Rates())
    monkeypatch.setattr(lbw, "samples", SimpleNamespace(add=lambda *a: got.append(a)))
    members = ["be_1,m_a,0,0,0,UP,0,0,", "be_1,m_b,0,0,0,DOWN 1/2,0,0,", "be_1,m_c,0,0,0,no check,0,0,", "be_1,BACKEND,9,9,9,UP,9,9,"]
    first = rows(tmp_path, monkeypatch, "fe_1,FRONTEND,2,1000,2000,OPEN,1,10,", "fe_2,FRONTEND,1,0,0,OPEN,,,", *members)
    assert lbw.member_status(first) == {"a": "ONLINE", "b": "OFFLINE", "c": "ONLINE"}
    lbw.measure(LB, first, 100.0)
    lbw.measure(LB, rows(tmp_path, monkeypatch, "fe_1,FRONTEND,5,4000,2000,OPEN,4,70,", "fe_2,FRONTEND,0,3000,0,OPEN,,,", *members), 130.0)
    count = {"lb_members_total": 3, "lb_members_healthy": 2}
    assert got[0][:4] == ("load_balancer", "lb1", "p1", {"lb_connections": 3, **count})
    assert got[1][3] == {"lb_connections": 5, **count, "lb_requests": 2, "lb_bytes_in": 200, "lb_bytes_out": 0, "lb_errors_5xx": 0.1}


def test_a_tick_measures_every_thirty_seconds(monkeypatch):
    clock, seen = SimpleNamespace(now=1000.0), []
    monkeypatch.setattr(lbw.catalog, "url", lambda s: "http://lb")
    monkeypatch.setattr(lbw.requests, "get", lambda url, **kw: SimpleNamespace(raise_for_status=lambda: None, json=lambda: {
        "load_balancers": [{"lb": LB, "listeners": []}, {"lb": {**LB, "id": "lb2"}, "listeners": []}]}))
    monkeypatch.setattr(lbw, "apply_lb", lambda lb, listeners: None)
    monkeypatch.setattr(lbw, "sh", lambda *a, **kw: "")
    monkeypatch.setattr(lbw, "_applied", {})
    monkeypatch.setattr(lbw, "tell", lambda *a: None)
    monkeypatch.setattr(lbw, "_measured", float("-inf"))

    def read(lb_id):
        if lb_id == "lb2":
            raise OSError("not up yet")
        return []
    monkeypatch.setattr(lbw, "read_stats", read)
    monkeypatch.setattr(lbw, "measure", lambda lb, rows, at: seen.append((lb["id"], at)))
    monkeypatch.setattr(lbw, "samples", SimpleNamespace(flush=lambda: seen.append("flush")))
    monkeypatch.setattr(lbw.time, "monotonic", lambda: clock.now)
    for _ in range(13):
        lbw.tick()
        clock.now += 5
    assert seen == ["flush" if x is None else ("lb1", x) for x in (1000, None, 1030, None, 1060, None)]


@pytest.fixture
def lbs(monkeypatch, tmp_path):
    return fresh_service("load_balancer", monkeypatch, tmp_path).controller


def test_an_nlb_once_in_thirty_seconds(lbs, monkeypatch):
    m, got = lbs, []
    need = lambda model, **kw: model(**{**{c.name: "x" for c in model.__table__.columns if not c.nullable and c.default is None and c.server_default is None}, **kw})  # noqa: E731
    with m.SessionLocal() as db:
        db.add_all([need(m.LoadBalancer, id="n1", lb_type="NLB", project_id="p1"), need(m.LoadBalancer, id="a1", lb_type="ALB", project_id="p1"),
                    need(m.LoadBalancer, id="n2", lb_type="NLB", project_id="p2"), need(m.Pool, id="po", load_balancer_id="n1"),
                    *(need(m.Member, id=f"m{i}", pool_id="po", address=f"10.0.0.{i}", protocol_port=80, instance_id=f"i{i}", operating_status=s)
                      for i, s in enumerate(("ONLINE", "OFFLINE", "ONLINE")))])
        db.commit()
    monkeypatch.setattr(m, "_samples", SimpleNamespace(add=lambda *a, **kw: got.append((*a, kw)), flush=lambda: None))
    now = SimpleNamespace(t=6001.0)
    monkeypatch.setattr(m.time, "time", lambda: now.t)
    for t in (6001, 6011, 6029, 6031):
        now.t = t
        m.measure()
    assert sorted((a[1], a[2], a[3]["lb_members_healthy"], a[3]["lb_members_total"], a[4]["at"]) for a in got) == [
        ("n1", "p1", 2, 3, 6000), ("n1", "p1", 2, 3, 6030), ("n2", "p2", 0, 0, 6000), ("n2", "p2", 0, 0, 6030)]
