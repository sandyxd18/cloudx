"""haproxy.cfg of the options of 2.0."""
import shutil
import subprocess

import pytest
from shared.haproxy_cfg import render

LB = {"vip_address": "10.0.0.5"}


def member(i, **kw):
    return {"id": f"m{i}", "address": f"10.0.0.{i}", "protocol_port": 80, "weight": 1, **kw}


def pool(i="p", listener="l", members=(), **kw):
    return {"id": i, "listener_id": listener, "protocol": "HTTP", "lb_algorithm": "ROUND_ROBIN", "members": list(members), "health_monitor": None, **kw}


def listener(i="l", port=80, protocol="HTTP", pools=(), **kw):
    return {"id": i, "protocol": protocol, "protocol_port": port, "default_pool_id": pools[0]["id"] if pools else None, "pools": list(pools), "policies": [], **kw}


def lines(*listeners, tmp=None):
    text = render(LB, list(listeners))
    if shutil.which("haproxy"):   # where there is one, it has the last word
        subprocess.run(["haproxy", "-c", "-f", "/dev/stdin"], input=text, text=True, check=True, capture_output=True)
    return [ln.strip() for ln in text.splitlines()]


def test_limits_and_times():
    got = lines(listener(pools=[pool()], connection_limit=100, timeout_client=11, timeout_connect=2, timeout_server=60))
    for want in ("maxconn 100", "timeout client 11s", "timeout connect 2s", "timeout server 60s"):
        assert want in got[got.index("frontend fe_l"):]
    got = lines(listener("a", connection_limit=100), listener("b", 81))
    assert got[1] == "maxconn 4196"   # room for all of them


def test_who_gets_in_and_what_the_members_hear():
    got = lines(listener(allowed_cidrs=["10.0.0.0/8", "192.0.2.1/32"], insert_headers=["X-Forwarded-Proto", "X-Forwarded-Port"]))
    assert "tcp-request connection reject unless { src 10.0.0.0/8 192.0.2.1/32 }" in got
    assert "http-request set-header X-Forwarded-Proto http" in got and "http-request set-header X-Forwarded-Port %[dst_port]" in got


def test_persistence():
    got = lines(listener(pools=[pool(members=[member(7)], session_persistence={"type": "COOKIE", "cookie_name": None, "timeout": 60})]))
    assert "cookie CLOUDXLB insert indirect nocache httponly maxlife 60s" in got and "server m_m7 10.0.0.7:80 weight 1 cookie m7" in got
    got = lines(listener(protocol="TCP", pools=[pool(members=[member(7)], session_persistence={"type": "SOURCE_IP", "timeout": None})]))
    assert "stick-table type ipv6 size 100k expire 1800s peers sides" in got and "stick on src" in got


def test_members():
    p = pool(members=[member(7, weight=0), member(8, backup=True, monitor_port=9000, monitor_address="10.0.0.9"), member(9, address="fd00::9")], proxy_protocol="V2",
             health_monitor={"type": "TCP", "delay": 5, "timeout": 2, "max_retries": 3, "url_path": "/"})
    got = lines(listener(pools=[p]))
    check = " check inter 5s fall 3"
    assert "timeout check 2s" in got and "option allbackups" in got
    assert [ln for ln in got if ln.startswith("server")] == [f"server m_m7 10.0.0.7:80 weight 0{check} send-proxy-v2",
                                                             f"server m_m8 10.0.0.8:80 weight 1{check} addr 10.0.0.9 port 9000 backup send-proxy-v2",
                                                             f"server m_m9 [fd00::9]:80 weight 1{check} send-proxy-v2"]


@pytest.mark.parametrize("kind", ["HTTP", "HTTPS"])
def test_a_monitor_that_asks(kind):
    hm = {"type": kind, "delay": 5, "timeout": 2, "max_retries": 3, "url_path": "/up", "http_method": "HEAD", "expected_codes": "200-204,301"}
    got = lines(listener(pools=[pool(members=[member(7)], health_monitor=hm)]))
    assert "option httpchk HEAD /up" in got and "http-check expect status 200-204,301" in got
    assert got[-2 if got[-1] == "" else -1].endswith("check inter 5s fall 3" + (" check-ssl verify none" if kind == "HTTPS" else ""))


def test_a_pool_of_two_listeners_is_there_once():
    """The L7 policy of one may lead to the pool of the other; haproxy refuses a second backend of the same name."""
    p = pool("shared", "b")
    policy = {"action": "REDIRECT_TO_POOL", "redirect_pool_id": "shared", "position": 1, "rules": []}
    got = lines(listener("a", pools=[pool("own", "a"), p], policies=[policy]), listener("b", 81, pools=[p], timeout_server=99))
    assert got.count("backend be_shared") == 1 and "timeout server 99s" in got[got.index("backend be_shared"):]


# ── TLS ───────────────────────────────────────────────────────────────────────

def _bind(**ls):
    text = render({"vip_address": "10.0.0.5"}, [{"id": "l1", "protocol": "HTTPS", "protocol_port": 443, "ssl_cert_path": "/a.pem", "pools": [], "policies": [], "default_pool_id": None, **ls}])
    return next(ln.strip() for ln in text.splitlines() if ln.startswith("    bind"))


@pytest.mark.parametrize("ls, end", [
    ({}, "crt /a.pem ssl-min-ver TLSv1.2 alpn h2,http/1.1"),
    ({"tls_min_version": "1.3", "http2": False}, "crt /a.pem ssl-min-ver TLSv1.3 alpn http/1.1"),
    ({"tls_ciphers": ["ECDHE-RSA-AES128-GCM-SHA256", "TLS_AES_128_GCM_SHA256", "AES256-GCM-SHA384"]},
     "crt /a.pem ssl-min-ver TLSv1.2 ciphers ECDHE-RSA-AES128-GCM-SHA256:AES256-GCM-SHA384 ciphersuites TLS_AES_128_GCM_SHA256 alpn h2,http/1.1"),
    ({"crt_list_path": "/l.list"}, "crt-list /l.list ssl-min-ver TLSv1.2 alpn h2,http/1.1")])
def test_what_a_listener_speaks(ls, end):
    assert _bind(**ls) == f"bind 10.0.0.5:443 ssl {end}"


@pytest.mark.parametrize("pool, kind, want", [
    ({"member_tls": True}, "TCP", "check inter 5s fall 3 ssl verify none"),
    ({"member_tls": True}, "HTTPS", "check inter 5s fall 3 check-ssl ssl verify none"),
    ({"member_tls": True, "member_ca_path": "/ca.pem"}, "HTTPS", "check inter 5s fall 3 check-ssl ssl verify required ca-file /ca.pem"),
    ({"member_tls": True, "member_ca_path": "/ca.pem", "member_tls_name": "a.test", "proxy_protocol": "V2"}, None,
     "ssl verify required ca-file /ca.pem sni str(a.test) check-sni a.test verifyhost a.test send-proxy-v2"),
    ({"member_tls": True, "member_tls_name": "a.test"}, None, "ssl verify none sni str(a.test) check-sni a.test")])
def test_tls_to_the_members(pool, kind, want):
    hm = {"type": kind, "delay": 5, "timeout": 5, "max_retries": 3, "url_path": "/"} if kind else None
    text = render({"vip_address": "10.0.0.5"}, [{"id": "l1", "protocol": "HTTP", "protocol_port": 80, "policies": [], "default_pool_id": "p", "pools": [
        {"id": "p", "lb_algorithm": "ROUND_ROBIN", "members": [{"id": "m", "address": "10.0.0.9", "protocol_port": 443, "weight": 1}], "health_monitor": hm, **pool}]}])
    line = next(ln.strip() for ln in text.splitlines() if ln.startswith("    server"))
    assert line == f"server m_m 10.0.0.9:443 weight 1 {want}"


def test_a_reload_tells_a_kept_connection_before_it_closes_it():
    """Without it the old haproxy closes idle connections at once, and the next request of a client fails."""
    assert "option idle-close-on-response" in lines(listener(protocol="HTTP"))
    assert "option idle-close-on-response" not in lines(listener(protocol="TCP"))


def test_who_sticks_to_which_member_is_known_on_both_sides():
    pool = {"id": "p", "lb_algorithm": "ROUND_ROBIN", "members": [], "health_monitor": None, "session_persistence": {"type": "SOURCE_IP"}}
    ls = {"id": "l1", "protocol": "HTTP", "protocol_port": 1024, "pools": [pool], "policies": [], "default_pool_id": "p"}
    lb = {"id": "lb1", "vip_address": "10.0.0.5"}
    two = render({**lb, "side": {"id": "s1", "address": "10.0.0.6"}, "peer": {"id": "s2", "address": "10.0.0.7"}}, [ls])
    assert "    localpeer s1\n" in two and "peers sides\n    bind 10.0.0.6:1025\n    server s1\n    server s2 10.0.0.7:1025\n" in two
    one = render(lb, [ls])
    assert "    localpeer here\n" in one and "peers sides\n    bind 127.0.0.1:1025\n    server here\n" in one
    assert "peers" not in render(lb, [{**ls, "pools": [{**pool, "session_persistence": None}]}])
