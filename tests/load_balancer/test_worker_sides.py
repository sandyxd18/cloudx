"""lb-worker with a side on another node: keepalived next to haproxy, who speaks for the members, and what is counted."""
import pytest

from services.lb_worker.app import main as w
from tests.load_balancer.test_worker_report import LS, lb, node  # noqa: F401

SIDE = {"id": "s1", "host": "n1", "port_name": "lsp-s1", "mac": "fa:16:3e:00:00:01", "address": "10.0.0.6", "priority": 110}
PEER = {"id": "s2", "host": "n2", "port_name": "lsp-s2", "mac": "fa:16:3e:00:00:02", "address": "10.0.0.7", "priority": 100}


def half(revision=1, **kw):
    return {**lb(revision=revision), "vip_prefix": 24, "vip_port_name": "lsp-vip", "vip_mac": "fa:16:3e:00:00:09", "side": SIDE, "peer": PEER, "give_away": None, **kw}


@pytest.fixture
def side(node, monkeypatch):  # noqa: F811
    """`node.vip`: this side has the address. `node.kept`: keepalived runs."""
    node.vip, node.kept, real = False, False, w.sh

    def sh(*cmd, ok=False):
        real(*cmd, ok=ok)
        if "keepalived" in cmd:
            node.kept = True
        if cmd == ("kill", "7"):
            node.kept = node.vip = False
        return ""
    monkeypatch.setattr(w, "sh", sh)
    monkeypatch.setattr(w, "pid_of", lambda d, what="haproxy": 7 if what == "keepalived" and node.kept else 42 if what == "haproxy" and (d / "haproxy.cfg").exists() else None)
    monkeypatch.setattr(w, "addresses", lambda ns, dev: ["10.0.0.6/24", *(["10.0.0.5/24"] if node.vip else [])])
    for name in ("_yielded", "_raw", "_unsent"):
        monkeypatch.setattr(w, name, {})
    node.kills = lambda: [c for c in node.ran if c[0] == "kill"]
    return node


def test_keepalived_runs_next_to_haproxy_and_who_has_the_address_is_reported(side):
    side.want((half(), [LS]))
    w.tick()
    text = (side.root / "lb1" / "keepalived.cfg").read_text()
    for line in ("nopreempt", "priority 110", "unicast_src_ip 10.0.0.6", "10.0.0.7", "10.0.0.5/24 dev lblb1"):
        assert line in text
    assert side.posts[-1][1]["applied"] == {"lb1": {"revision": 1, "error": None, "active": False}}
    side.vip = True
    w.tick()
    assert side.posts[-1][1]["applied"]["lb1"]["active"] is True
    assert len([c for c in side.ran if "keepalived" in c]) == 1 and side.kills() == []


def test_another_peer_is_a_reload_that_keeps_the_address(side):
    side.want((half(), [LS]))
    w.tick()
    side.want((half(2, peer={**PEER, "id": "s3", "address": "10.0.0.8"}), [LS]))
    w.tick()
    assert side.kills() == [("kill", "-HUP", "7")] and "10.0.0.8" in (side.root / "lb1" / "keepalived.cfg").read_text()


def test_it_gives_the_address_away_once(side):
    side.want((half(), [LS]))
    w.tick()
    side.vip = True
    side.want((half(give_away="2026-12-24T10:00:00"), [LS]))
    w.tick()
    assert side.kills() == [("kill", "7")] and side.kept   # it is the standby now
    side.vip = True   # the other one died right after that
    w.tick()
    assert len(side.kills()) == 1


def test_one_side_becomes_two_and_one_again(side, monkeypatch):
    """The configuration of haproxy is the same, but the port of the namespace is another."""
    made = []
    monkeypatch.setattr(w, "ensure_netns", lambda x: made.append((x.get("side") or {}).get("port_name")))
    single = {k: v for k, v in half().items() if k not in ("side", "peer", "give_away")}
    side.want((single, [LS]))
    w.tick()
    side.want((half(2), [LS]))
    w.tick()
    assert made == [None, "lsp-s1"] and side.kept
    side.want(({**single, "revision": 3}, [LS]))
    w.tick()
    assert made == [None, "lsp-s1", None] and not side.kept and "active" not in side.posts[-1][1]["applied"]["lb1"]


def test_the_device_has_the_address_of_its_side(monkeypatch, tmp_path):
    ran, there = [], ["10.0.0.5/24"]
    monkeypatch.setattr(w, "ROOT", tmp_path)
    monkeypatch.setattr(w, "sh", lambda *c, ok=False: ran.append(" ".join(c)) or "")
    monkeypatch.setattr(w, "run", lambda *a, **k: type("R", (), {"returncode": 1}))
    monkeypatch.setattr(w, "addresses", lambda ns, dev: there)
    monkeypatch.setattr(w, "pid_of", lambda d, what="haproxy": None)
    w.ensure_netns(half())
    text = "\n".join(ran)
    assert "iface-id=lsp-s1" in text and "address fa:16:3e:00:00:01" in text and "ip_nonlocal_bind=1" in text
    assert text.index("addr del 10.0.0.5/24") < text.index("addr replace 10.0.0.6/24")
    ran.clear()
    monkeypatch.setattr(w, "pid_of", lambda d, what="haproxy": 7)   # keepalived put it there
    w.ensure_netns(half())
    assert "addr del" not in "\n".join(ran)


ROWS = [{"pxname": "fe_l1", "svname": "FRONTEND", "stot": "10", "req_tot": "20", "bin": "100", "bout": "1000", "hrsp_5xx": "1", "scur": "3", "status": "OPEN"},
        {"pxname": "fe_l2", "svname": "FRONTEND", "stot": "1", "req_tot": "", "bin": "5", "bout": "5", "hrsp_5xx": "", "scur": "1", "status": "OPEN"},
        {"pxname": "be_p", "svname": "m_a", "stot": "9", "req_tot": "19", "bin": "90", "bout": "900", "hrsp_5xx": "1", "econ": "2", "eresp": "1", "scur": "2", "status": "UP"},
        {"pxname": "be_p", "svname": "BACKEND", "stot": "9", "req_tot": "19", "bin": "90", "bout": "900", "hrsp_5xx": "1", "scur": "2", "status": "UP"}]


def test_only_the_active_side_speaks_for_the_members(side, monkeypatch):
    monkeypatch.setattr(w, "read_stats", lambda i: ROWS)
    side.want((half(), [LS]))
    w.tick()
    assert [p for p in side.posts if p[0] == "members"] == []
    side.vip = True
    w.tick()
    w.tick()
    assert [p[1] for p in side.posts if p[0] == "members"] == [{"statuses": {"a": "ONLINE"}}]


def test_what_is_counted_is_told_once(side, monkeypatch):
    w._raw["lb1"] = {}   # haproxy was started by this worker
    w.add_up("lb1", ROWS)
    assert w._unsent["lb1"]["lb1"] == {"total_connections": 11, "requests": 20, "bytes_in": 105, "bytes_out": 1005, "errors": 1, "active_connections": 4}
    assert (w._unsent["lb1"]["a"]["errors"], w._unsent["lb1"]["a"]["active_connections"]) == (4, 2) and set(w._unsent["lb1"]) == {"lb1", "l1", "l2", "a"}
    side.answer = 503
    with pytest.raises(w.requests.HTTPError):
        w.tell_statistics("http://lb")
    side.answer = 200
    w.add_up("lb1", [{**ROWS[0], "req_tot": "25"}])
    w.tell_statistics("http://lb")
    assert side.posts[-1][1]["load_balancers"]["lb1"]["l1"]["requests"] == 25   # with what did not arrive
    w.add_up("lb1", [{**ROWS[0], "req_tot": "26"}])
    w.tell_statistics("http://lb")
    assert side.posts[-1][1]["load_balancers"]["lb1"]["l1"]["requests"] == 1


def test_a_new_worker_does_not_count_again_what_the_last_one_told(side):
    w.add_up("lb1", ROWS)   # haproxy ran already
    assert w._unsent["lb1"]["l1"]["requests"] == 0 and w._unsent["lb1"]["l1"]["active_connections"] == 3
    w.add_up("lb1", [{**ROWS[0], "req_tot": "21"}])
    assert w._unsent["lb1"]["l1"]["requests"] == 1


def test_a_reload_starts_at_zero(side, monkeypatch):
    monkeypatch.setattr(w, "read_stats", lambda i: [ROWS[0]])
    monkeypatch.setattr(w, "_measured", w.time.monotonic())   # only the reload itself counts here
    side.want((half(), [LS]))
    w.tick()
    side.want((half(2), [{**LS, "protocol_port": 81}]))
    w.tick()   # the 20 of the first haproxy are counted before it goes
    w.add_up("lb1", [{**ROWS[0], "req_tot": "30"}])   # more than the first one had, but all of them are new
    assert w._unsent["lb1"]["l1"]["requests"] == 20 + 30


def test_an_address_that_comes_back_to_one_node_is_announced(monkeypatch, tmp_path):
    """The neighbours still had the MAC address of the side, and nobody could connect until they asked again."""
    told, there = [], ["10.0.0.6/24"]
    monkeypatch.setattr(w, "ROOT", tmp_path)
    monkeypatch.setattr(w, "sh", lambda *c, ok=False: "")
    monkeypatch.setattr(w, "run", lambda *a, **k: type("R", (), {"returncode": 1}))
    monkeypatch.setattr(w, "addresses", lambda ns, dev: there)
    monkeypatch.setattr(w, "announce", lambda *a: told.append(a))
    single = {k: v for k, v in half().items() if k not in ("side", "peer", "give_away")}
    w.ensure_netns(single)
    assert told == [("qlb-lb1", "lblb1", "fa:16:3e:00:00:09", "10.0.0.5")]
    there[:] = ["10.0.0.5/24"]
    w.ensure_netns(single)   # it was there already
    there[:] = []
    w.ensure_netns(half())   # keepalived does it for the VIP
    assert len(told) == 1


def test_what_an_announcement_looks_like(monkeypatch):
    sent = []

    class Socket:
        def __init__(self, *a): pass
        def bind(self, a): sent.append(a)
        def send(self, frame): sent.append(frame)
    monkeypatch.setattr(w.sys, "argv", ["-c", "lb1", "fa:16:3e:00:00:09", "10.0.0.5"])
    monkeypatch.setattr("socket.socket", Socket)
    monkeypatch.setattr("time.sleep", lambda s: None)
    exec(w.ANNOUNCE, {})
    mac, ip = bytes.fromhex("fa163e000009"), bytes([10, 0, 0, 5])
    assert sent[0] == ("lb1", 0x0806) and len(sent) == 6
    assert sent[1] == b"\xff" * 6 + mac + bytes.fromhex("0806" "0001080006040001") + mac + ip + b"\0" * 6 + ip
