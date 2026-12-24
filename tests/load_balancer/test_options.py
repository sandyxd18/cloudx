"""What a load balancer takes: every option of listeners, pools, members and monitors, and the reason when it is refused."""
import pytest


@pytest.fixture
def nlb(lbs):
    return lbs.nlb("nlb")


@pytest.fixture
def alb(lbs):
    lb = lbs.alb("alb")
    lbs.works()
    return lb


def listener(lbs, lb, status=201, protocol="TCP", port=80, **kw):
    return lbs.ok("POST", f"/load-balancers/{lb['id']}/listeners", status, name=f"l{port}", protocol=protocol, protocol_port=port, **kw)


def pool(lbs, ls, status=201, **kw):
    return lbs.ok("POST", f"/listeners/{ls['id']}/pools", status, **{"name": "p", "protocol_port": 8080, **kw})


def test_a_port_belongs_to_one_listener(lbs, nlb):
    listener(lbs, nlb)
    assert "belongs to the listener l80" in listener(lbs, nlb, 409)["detail"]
    listener(lbs, nlb, protocol="UDP")   # DNS has both


@pytest.mark.parametrize("bad", [{"protocol": "UDP"}, {"protocol": "HTTPS"}, {"insert_headers": ["X-Forwarded-Proto"]}, {"allowed_cidrs": ["fd00::/64"]},
                                 {"certificate_id": "x"}])
def test_an_alb_does_not_take(lbs, alb, bad):
    assert listener(lbs, alb, 404 if "certificate_id" in bad else 400, **bad)["detail"]


@pytest.mark.parametrize("option", [{"connection_limit": 9}, {"timeout_client": 9}, {"allowed_cidrs": ["10.0.0.0/8"]}])
def test_an_nlb_says_why_not(lbs, nlb, option):
    assert "needs an ALB" in listener(lbs, nlb, 400, **option)["detail"]
    ls = listener(lbs, nlb)
    assert "needs an ALB" in lbs.ok("PUT", f"/listeners/{ls['id']}", 400, **option)["detail"]


@pytest.mark.parametrize("bad", [{"port": 0}, {"port": 70000}, {"connection_limit": 0}, {"timeout_server": 0}, {"allowed_cidrs": ["x"]}, {"allowed_cidrs": []},
                                 {"allowed_cidrs": ["10.0.0.0/8"] * 41}, {"insert_headers": ["Host"]}, {"protocol": "SCTP"}])
def test_nonsense_is_a_422(lbs, alb, bad):
    listener(lbs, alb, 422, **bad)


def test_options_of_a_listener_change_and_go(lbs, alb):
    ls = listener(lbs, alb, protocol="HTTP", connection_limit=100, timeout_client=10, insert_headers=["X-Forwarded-Proto"], allowed_cidrs=["10.0.0.1/8"])
    assert (ls["connection_limit"], ls["timeout_client"], ls["timeout_server"], ls["allowed_cidrs"]) == (100, 10, None, ["10.0.0.0/8"])
    got = lbs.ok("PUT", f"/listeners/{ls['id']}", name="n", connection_limit=None, timeout_server=60)
    assert (got["name"], got["connection_limit"], got["timeout_client"], got["timeout_server"]) == ("n", None, 10, 60)
    assert lbs.ok("GET", f"/listeners/{ls['id']}") == got
    lbs.ok("PUT", f"/listeners/{ls['id']}", 422, name=None)
    lbs.ok("PUT", f"/listeners/{ls['id']}", 400, client_ca_pem="x")


def test_the_pool_that_gets_the_traffic(lbs, alb):
    http, tcp = listener(lbs, alb, protocol="HTTP"), listener(lbs, alb, port=81)
    one, two, other = pool(lbs, http), pool(lbs, http, name="q"), pool(lbs, tcp)
    now = lambda: lbs.ok("GET", f"/listeners/{http['id']}")["default_pool_id"]   # noqa: E731
    assert now() == one["id"]
    lbs.ok("PUT", f"/listeners/{http['id']}", default_pool_id=two["id"])
    assert now() == two["id"]
    assert "cannot lead to a TCP pool" in lbs.ok("PUT", f"/listeners/{http['id']}", 400, default_pool_id=other["id"])["detail"]
    lbs.ok("PUT", f"/listeners/{http['id']}", 400, default_pool_id="x")
    assert "cannot lead to a TCP pool" in lbs.ok("POST", f"/listeners/{http['id']}/l7policies", 400, name="x", redirect_pool_id=other["id"])["detail"]
    lbs.ok("PUT", f"/listeners/{http['id']}", default_pool_id=None)
    assert now() is None


def test_options_of_a_pool(lbs, alb, nlb):
    http = listener(lbs, alb, protocol="HTTP")
    p = pool(lbs, http, lb_algorithm="LEAST_CONNECTIONS", session_persistence={"type": "COOKIE", "cookie_name": "sid"}, proxy_protocol="V2")
    assert p["session_persistence"]["cookie_name"] == "sid" and p["protocol_port"] == 8080 and p["health_monitor"] is None
    got = lbs.ok("PUT", f"/pools/{p['id']}", session_persistence=None, protocol_port=9090, name="q")
    assert (got["session_persistence"], got["proxy_protocol"], got["protocol_port"], got["name"]) == (None, "V2", 9090, "q")
    pool(lbs, http, 422, session_persistence={"type": "SOURCE_IP", "cookie_name": "sid"})
    pool(lbs, http, 422, session_persistence={"type": "COOKIE", "cookie_name": "a b"})
    pool(lbs, listener(lbs, alb, port=81), 400, session_persistence={"type": "COOKIE"})
    ls = listener(lbs, nlb)
    for bad in ({"lb_algorithm": "LEAST_CONNECTIONS"}, {"session_persistence": {"type": "SOURCE_IP"}}, {"proxy_protocol": "V1"}):
        assert "ALB" in pool(lbs, ls, 400, **bad)["detail"]
    p = pool(lbs, ls)
    assert "SOURCE_IP" in lbs.ok("PUT", f"/pools/{p['id']}", 400, session_persistence={"type": "SOURCE_IP"})["detail"]


def test_options_of_a_member(lbs, alb, nlb):
    p = pool(lbs, listener(lbs, alb, protocol="HTTP"), members=[{"address": "10.3.0.7", "weight": 5, "backup": True}, {"address": "10.3.0.8", "protocol_port": 81}])
    assert [(m["protocol_port"], m["weight"], m["backup"]) for m in p["members"]] == [(8080, 5, True), (81, 1, False)]
    m = lbs.ok("POST", f"/pools/{p['id']}/members", 201, address="10.3.0.9", name="c", monitor_port=9000, monitor_address="10.3.0.10")
    assert m["protocol_port"] == 8080 and lbs.ok("GET", f"/pools/{p['id']}/members/{m['id']}") == m
    got = lbs.ok("PUT", f"/pools/{p['id']}/members/{m['id']}", weight=0, monitor_address=None)
    assert (got["weight"], got["monitor_address"], got["monitor_port"], got["name"]) == (0, None, 9000, "c")
    for status, bad in ((422, {"address": "x"}), (422, {"address": "127.0.0.1"}), (422, {"address": "169.254.169.254"}), (400, {"address": "fd00::1"}),
                        (400, {"address": alb["vip_address"]}), (422, {"address": "10.3.0.1", "weight": 257}), (422, {"address": "10.3.0.1", "protocol_port": 0})):
        lbs.ok("POST", f"/pools/{p['id']}/members", status, **bad)
    p = pool(lbs, listener(lbs, nlb))
    for bad in ({"weight": 2}, {"backup": True}, {"monitor_port": 9}):
        lbs.ok("POST", f"/pools/{p['id']}/members", 400, address="10.3.0.9", **bad)


def test_autoscaling_may_ask_twice(lbs, nlb):
    p = pool(lbs, listener(lbs, nlb))
    ask = lambda: lbs.ok("POST", f"/pools/{p['id']}/members", 201, address="10.3.0.9", instance_id="i1")   # noqa: E731
    assert ask() == ask() and len(lbs.ok("GET", f"/pools/{p['id']}/members")["members"]) == 1
    lbs.ok("DELETE", f"/pools/{p['id']}/members/i1", 204)
    lbs.ok("DELETE", f"/pools/{p['id']}/members/i1", 404)


@pytest.mark.parametrize("kind, protocol, can", [("NLB", "TCP", ["TCP"]), ("NLB", "UDP", ["UDP"]), ("ALB", "TCP", ["TCP", "HTTP", "HTTPS"]), ("ALB", "HTTP", ["TCP", "HTTP", "HTTPS"])])
def test_monitors(lbs, kind, protocol, can):
    lb = lbs.nlb() if kind == "NLB" else lbs.alb()
    p = pool(lbs, listener(lbs, lb, protocol=protocol))
    path = f"/pools/{p['id']}/health-monitors"
    lbs.ok("GET", path, 404)
    for t in ("TCP", "UDP", "HTTP", "HTTPS"):
        lbs.ok("POST", path, 201 if t in can else 400, type=t)
        lbs.ok("POST", path, 409 if t in can else 400, type=t) if t in can else None
        lbs.ok("DELETE", path, 204 if t in can else 404)
    assert "TCP" in str(lbs.ok("POST", path, 422, type="PING"))


def test_options_of_a_monitor(lbs, alb):
    p = pool(lbs, listener(lbs, alb, protocol="HTTP"))
    path = f"/pools/{p['id']}/health-monitors"
    for bad in ({"type": "TCP", "url_path": "/x"}, {"type": "HTTP", "delay": 2, "timeout": 3}, {"type": "HTTP", "expected_codes": "600"},
                {"type": "HTTP", "expected_codes": "299-200"}, {"type": "HTTP", "http_method": "DELETE"}, {"type": "HTTP", "max_retries": 0}):
        lbs.ok("POST", path, 422, **bad)
    lbs.ok("POST", path, 201, type="HTTP", url_path="/up", expected_codes="200-204,301", http_method="HEAD", delay=10, timeout=2)
    got = lbs.ok("PUT", path, delay=20, expected_codes=None)
    assert got == lbs.ok("GET", path) == lbs.ok("GET", f"/pools/{p['id']}")["health_monitor"]
    assert (got["delay"], got["timeout"], got["url_path"], got["expected_codes"]) == (20, 2, "/up", None)
    lbs.ok("PUT", path, 422, timeout=30)
    got = lbs.ok("PUT", path, type="TCP")
    assert (got["type"], got["url_path"], got["http_method"]) == ("TCP", "/", "GET")


def test_a_listener_with_pools_and_a_pool_with_policies_stay(lbs, alb):
    ls = listener(lbs, alb, protocol="HTTP")
    pool(lbs, ls)
    q = pool(lbs, ls, name="q")
    pol = lbs.ok("POST", f"/listeners/{ls['id']}/l7policies", 201, name="x", redirect_pool_id=q["id"])
    lbs.ok("DELETE", f"/pools/{q['id']}", 409)
    lbs.ok("DELETE", f"/listeners/{ls['id']}", 409)
    lbs.ok("DELETE", f"/l7policies/{pol['id']}", 204)
    lbs.ok("DELETE", f"/pools/{q['id']}", 204)
