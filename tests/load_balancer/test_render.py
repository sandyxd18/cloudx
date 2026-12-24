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
    assert "stick-table type ipv6 size 100k expire 1800s" in got and "stick on src" in got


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
