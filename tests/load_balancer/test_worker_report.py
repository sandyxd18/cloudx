"""lb-worker keeps the configuration that works, and tells load-balancer-api what it runs."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from services.lb_worker.app import main as w

LS = {"id": "l1", "protocol": "HTTP", "protocol_port": 80, "pools": [], "policies": [], "default_pool_id": None}


def lb(i="lb1", revision=1):
    return {"id": i, "vip_address": "10.0.0.5", "project_id": "p", "revision": revision}


@pytest.fixture
def node(monkeypatch, tmp_path):
    """A node on which haproxy refuses what `bad` says."""
    n = SimpleNamespace(state={"load_balancers": [], "deleting": []}, posts=[], bad=lambda text: False, answer=200, root=tmp_path / "lb", netns=set(), ran=[])

    def sh(*cmd, ok=False):
        n.ran.append(cmd)
        if cmd[:2] == ("haproxy", "-c") and n.bad(open(cmd[-1]).read()):
            raise RuntimeError("haproxy failed: line 9")
        if cmd == ("ip", "netns", "list"):
            return "".join(f"{x} (id: 1)\n" for x in n.netns)
        if cmd[:3] == ("ip", "netns", "del"):
            n.netns.discard(cmd[3])
        return ""

    def post(url, json=None, **kw):
        n.posts.append((url.rsplit("/", 1)[1], deepcopy(json)))

        def check():
            if n.answer >= 400:
                raise w.requests.HTTPError(str(n.answer))
        return SimpleNamespace(status_code=n.answer, raise_for_status=check)
    for name, value in {"ROOT": n.root, "HOST": "n1", "_applied": {}, "_told": None, "_reported": {}, "sh": sh, "ensure_netns": lambda x: n.netns.add(w.names(x["id"])[0]),
                        "pid_of": lambda d, what="haproxy": 42 if what == "haproxy" and (d / "haproxy.cfg").exists() else None, "read_stats": lambda i: [], "measure": lambda *a: None,
                        "samples": SimpleNamespace(flush=lambda: None)}.items():
        monkeypatch.setattr(w, name, value)
    monkeypatch.setattr(w.catalog, "url", lambda s: "http://lb")
    monkeypatch.setattr(w.requests, "get", lambda url, params=None, **kw: SimpleNamespace(raise_for_status=lambda: None, json=lambda: n.state if params else {}))
    monkeypatch.setattr(w.requests, "post", post)
    n.want = lambda *items: n.state.update(load_balancers=[{"lb": x, "listeners": ls} for x, ls in items])
    return n


def test_a_revision_is_reported_once(node):
    node.want((lb(), [LS]))
    w.tick()
    w.tick()
    assert node.posts == [("report", {"applied": {"lb1": {"revision": 1, "error": None}}, "running": ["lb1"]})]
    node.want((lb(revision=2), [LS]))   # a change that haproxy does not see: a name
    w.tick()
    assert node.posts[1:] == [("report", {"applied": {"lb1": {"revision": 2, "error": None}}, "running": ["lb1"]})]
    assert len([c for c in node.ran if "-D" in c]) == 1


def test_what_haproxy_refuses_does_not_replace_what_it_runs(node):
    node.want((lb(), [LS]), (lb("lb2"), [LS]))
    w.tick()
    works = (node.root / "lb1" / "haproxy.cfg").read_text()
    node.bad = lambda text: ":81" in text
    node.want((lb(revision=2), [{**LS, "protocol_port": 81}]), (lb("lb2", 2), [{**LS, "protocol_port": 82}]))
    w.tick()
    assert (node.root / "lb1" / "haproxy.cfg").read_text() == works and ":82" in (node.root / "lb2" / "haproxy.cfg").read_text()
    assert node.posts[-1][1]["applied"] == {"lb1": {"revision": 2, "error": "haproxy failed: line 9"}, "lb2": {"revision": 2, "error": None}}


def test_a_report_that_does_not_arrive_is_sent_again(node):
    node.want((lb(), [LS]))
    node.answer = 503
    with pytest.raises(w.requests.HTTPError):
        w.tick()
    node.answer = 200
    w.tick()
    w.tick()
    assert len(node.posts) == 2


def test_an_older_load_balancer_api(node):
    node.want((lb(), [LS]))
    node.answer = 404
    w.tick()
    w.tick()
    assert len(node.posts) == 1


def test_it_says_when_something_is_gone_also_when_it_never_had_it(node):
    node.want((lb("aaaaaaaa-1"), [LS]))
    w.tick()
    node.state = {"load_balancers": [], "deleting": ["aaaaaaaa-1", "bbbbbbbb-1"]}
    w.tick()
    assert node.posts[-1] == ("report", {"applied": {}, "running": []}) and not (node.root / "aaaaaaaa-1").exists()
    w.tick()
    assert len(node.posts) == 3   # it is still asked
    node.state["deleting"] = []
    w.tick()
    assert len(node.posts) == 3


def test_what_does_not_go_is_not_called_gone(node, monkeypatch):
    node.netns = {"qlb-aaaaaaaa"}
    monkeypatch.setattr(w, "remove_lb", lambda i: None)
    node.state = {"load_balancers": [], "deleting": ["aaaaaaaa-1"]}
    w.tick()
    assert "aaaaaaaa-1" in node.posts[-1][1]["running"]


def test_the_number_of_another_process_is_not_haproxy(monkeypatch, tmp_path):
    """After a reboot the pid file is still there: whoever has the number now was sent the signal to stop."""
    monkeypatch.setattr(w, "PROC", tmp_path / "proc")
    d = tmp_path / "lb1"
    d.mkdir()
    assert w.pid_of(d) is None
    (d / "haproxy.pid").write_text("77\n")
    assert w.pid_of(d) is None
    (tmp_path / "proc" / "77").mkdir(parents=True)
    (tmp_path / "proc" / "77" / "cmdline").write_bytes(b"postgres\0")
    assert w.pid_of(d) is None
    (tmp_path / "proc" / "77" / "cmdline").write_bytes(f"haproxy\0-D\0-f\0{d}/haproxy.cfg\0-p\0{d}/haproxy.pid\0".encode())
    assert w.pid_of(d) == 77


HEAD = "1\n# be_id be_name srv_id srv_name srv_addr srv_op_state srv_admin_state srv_check_port srv_check_addr\n"
STATE = HEAD + "3 be_p 1 m_a 10.0.0.1 2 0 0 -\n3 be_p 2 m_b 10.0.0.2 0 0 82 -\n4 be_q 1 m_c 10.0.0.3 0 0 0 -\n"


def test_who_was_down_is_still_down_after_a_reload(node, monkeypatch):
    """A reload forgot it, and members that do not work got requests until their checks failed again."""
    asked = []
    monkeypatch.setattr(w, "ask", lambda i, command: asked.append((i, command)) or STATE)
    member = lambda i: {"id": i, "address": "10.0.0.1", "protocol_port": 80, "weight": 1}   # noqa: E731
    pool = {"id": "p", "lb_algorithm": "ROUND_ROBIN", "members": [member("a"), member("b") | {"monitor_port": 8080}], "health_monitor": {"type": "TCP", "delay": 5, "timeout": 5, "max_retries": 3, "url_path": "/"}}
    unchecked = {"id": "q", "lb_algorithm": "ROUND_ROBIN", "members": [member("c")], "health_monitor": None}
    node.want((lb(), [{**LS, "pools": [pool, unchecked]}]))
    w.tick()
    kept = node.root / "lb1" / "servers.state"
    assert not asked and kept.read_text() == "1\n"   # the first start
    text = (node.root / "lb1" / "haproxy.cfg").read_text()
    assert f"server-state-file {kept}" in text and "load-server-state-from-file global" in text
    node.want((lb(revision=2), [{**LS, "protocol_port": 81, "pools": [pool, unchecked]}]))
    w.tick()
    assert asked == [("lb1", "show servers state")]
    assert kept.read_text() == HEAD + "3 be_p 2 m_b 10.0.0.2 0 0 8080 -\n"   # the port of the check is the new one, not what haproxy had; c has no check any more: nothing would bring it back


def test_a_new_member_next_to_others_gets_nothing_until_its_check_passes(node, monkeypatch):
    """haproxy starts everybody as healthy, so a server that was still booting got requests."""
    monkeypatch.setattr(w, "ask", lambda i, command: STATE)
    member = lambda i, n: {"id": i, "address": f"10.0.0.{n}", "protocol_port": 80, "weight": 1}   # noqa: E731
    monitor = {"type": "TCP", "delay": 5, "timeout": 5, "max_retries": 3, "url_path": "/"}
    pool = {"id": "p", "lb_algorithm": "ROUND_ROBIN", "members": [member("a", 1), member("b", 2)], "health_monitor": monitor}
    first = {"id": "r", "lb_algorithm": "ROUND_ROBIN", "members": [member("y", 8), member("z", 9)], "health_monitor": monitor}
    node.want((lb(), [{**LS, "pools": [pool]}]))
    w.tick()
    pool["members"].append(member("n", 7) | {"monitor_port": 9090, "monitor_address": "10.0.0.77"})
    node.want((lb(revision=2), [{**LS, "pools": [pool, first]}]))
    w.tick()
    names = HEAD.splitlines()[1].removeprefix("# ").split()
    rows = {r["srv_name"]: r for r in (dict(zip(names, line.split())) for line in (node.root / "lb1" / "servers.state").read_text().splitlines()[2:])}
    assert set(rows) == {"m_b", "m_n"}   # in a pool that is new altogether somebody has to begin
    assert {k: rows["m_n"][k] for k in ("be_name", "srv_addr", "srv_op_state", "srv_check_port", "srv_check_addr")} == {
        "be_name": "be_p", "srv_addr": "10.0.0.7", "srv_op_state": "0", "srv_check_port": "9090", "srv_check_addr": "10.0.0.77"}


def test_a_haproxy_that_does_not_answer_is_replaced_all_the_same(node, monkeypatch):
    def ask(*a):
        raise TimeoutError("timed out")
    monkeypatch.setattr(w, "ask", ask)
    node.want((lb(), [LS]))
    w.tick()
    node.want((lb(revision=2), [{**LS, "protocol_port": 81}]))
    w.tick()
    assert node.posts[-1][1]["applied"] == {"lb1": {"revision": 2, "error": None}} and (node.root / "lb1" / "servers.state").read_text() == "1\n"


# ── Certificates ──────────────────────────────────────────────────────────────

@pytest.fixture
def tls(node, monkeypatch):
    """load-balancer-api has `keys`: certificate id -> file."""
    node.keys, node.asked, node.refuse = {"a": "KEY a", "b": "KEY b"}, [], None

    def get(url, params=None, **kw):
        if "/certificates/" not in url:
            assert params["certificates"] == "fetch"
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: node.state)
        cert = url.rsplit("/", 1)[1]
        node.asked.append(cert)
        return SimpleNamespace(status_code=503 if node.refuse else 200, json=lambda: {"detail": node.refuse} if node.refuse else {"pem": node.keys[cert]})
    monkeypatch.setattr(w.requests, "get", get)

    def served(cert):
        digest = w.hashlib.sha256(node.keys[cert].encode()).hexdigest()
        return {"id": cert, "digest": digest, "path": str(node.root / "lb1" / f"{cert}-{digest[:12]}.pem")}

    def want(*certs, revision=1, **ls):
        files = [served(c) for c in certs]
        node.want((lb(revision=revision), [{**LS, "protocol": "HTTPS", "certificates": files, "ssl_cert_path": files[0]["path"], **ls}]))
        w.tick()
        return node.posts[-1][1]["applied"]["lb1"]["error"]
    node.serve = want
    node.files = lambda: sorted(p.name.split("-")[0] for p in (node.root / "lb1").glob("*.pem"))
    node.starts = lambda: len([c for c in node.ran if "-D" in c])
    return node


def test_a_key_is_asked_for_once(tls):
    assert tls.serve("a") is None
    tls.serve("a")
    assert tls.asked == ["a"] and tls.starts() == 1
    (file,) = (tls.root / "lb1").glob("*.pem")
    assert file.read_text() == "KEY a" and file.stat().st_mode & 0o777 == 0o600
    w._applied.clear()   # lb-worker starts again: what is on the disk is right
    tls.serve("a")
    assert tls.asked == ["a"]
    file.write_text("half")
    w._applied.clear()
    tls.serve("a")
    assert tls.asked == ["a", "a"] and file.read_text() == "KEY a"


def test_another_certificate_replaces_the_file_of_the_first(tls):
    tls.serve("a")
    tls.keys["a"] = "KEY new"
    assert tls.serve("a", revision=2) is None
    (file,) = (tls.root / "lb1").glob("*.pem")
    assert file.read_text() == "KEY new" and tls.starts() == 2


def test_several_certificates_are_in_a_list(tls):
    tls.serve("a", "b")
    (lst,) = (tls.root / "lb1").glob("*.list")
    assert [w.Path(p).read_text() for p in lst.read_text().split()] == ["KEY a", "KEY b"] and f"crt-list {lst}" in (tls.root / "lb1" / "haproxy.cfg").read_text()
    tls.serve("b", "a", revision=2)
    (other,) = (tls.root / "lb1").glob("*.list")
    assert other != lst and tls.starts() == 2
    tls.serve("a", revision=3)
    assert tls.files() == ["a"] and not list((tls.root / "lb1").glob("*.list"))


def test_what_runs_goes_on_while_the_key_is_not_there(tls):
    tls.serve("a")
    works = (tls.root / "lb1" / "haproxy.cfg").read_text()
    tls.refuse = "key-manager does not answer"
    assert "key-manager does not answer" in tls.serve("b", revision=2)
    assert (tls.root / "lb1" / "haproxy.cfg").read_text() == works and tls.files() == ["a"] and tls.starts() == 1
    tls.refuse = None
    assert tls.serve("b", revision=2) is None and tls.files() == ["b"]


def test_what_haproxy_refuses_leaves_the_files_of_what_it_runs(tls):
    tls.serve("a")
    tls.bad = lambda text: "/b-" in text
    assert tls.serve("b", revision=2) and "a" in tls.files()


def test_the_ca_of_the_members_is_written_and_a_new_one_loads_again(tls):
    pool = lambda ca: {"id": "p", "lb_algorithm": "ROUND_ROBIN", "members": [], "health_monitor": None, "member_tls": True, "member_ca_pem": ca, "member_ca_path": str(tls.root / "lb1" / "p-ca.pem")}   # noqa: E731
    tls.serve("a", pools=[pool("one")])
    tls.serve("a", pools=[pool("two")])
    assert (tls.root / "lb1" / "p-ca.pem").read_text() == "two" and tls.starts() == 2
