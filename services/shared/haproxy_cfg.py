"""Render one load balancer's haproxy.cfg from the desired-state tree (load_balancer/app/state.py), for lb-worker, which writes the file and runs it.

listeners: [{id, protocol, protocol_port, default_pool_id, pools: [{id, lb_algorithm, members, health_monitor}], policies: [{action, position, rules}], ...}]
Every value that lands in the file goes through _safe(): whitespace or control characters would let a caller
inject extra directives.
"""
from __future__ import annotations

CONNECTIONS = 4096          # of a listener that does not say
CONNECT, IDLE = 5, 30       # seconds, of a listener that does not say
PEERS = 1024                # port of `peers`, or the next one that no listener has
STICK = 1800                # how long a client keeps its member after its last connection
COOKIE = "CLOUDXLB"
_HEADERS = {"X-Forwarded-Proto": "{proto}", "X-Forwarded-Port": "%[dst_port]"}   # what a client sends under these names is replaced
_BALANCE = {"LEAST_CONNECTIONS": "leastconn", "SOURCE_IP": "source"}
_SUFFIX = {"STARTS_WITH": "_beg", "ENDS_WITH": "_end", "EQUAL_TO": "", "CONTAINS": "_sub", "REGEX": "_reg"}

def _negated(r: dict) -> bool:
    """invert flag, flipped once more for SSL_CONN_HAS_CERT == FALSE."""
    return bool(r.get("invert")) != (r["type"] == "SSL_CONN_HAS_CERT" and str(r["value"]).upper() == "FALSE")

_SSL = ("SSL_CONN_HAS_CERT", "SSL_VERIFY_RESULT", "SSL_DN_FIELD")
_MATCH = {"STARTS_WITH": "beg", "ENDS_WITH": "end", "EQUAL_TO": "str", "CONTAINS": "sub", "REGEX": "reg"}

def _acl(r: dict, var: str) -> str:
    """haproxy ACL (fetch + value) for one L7 rule. `var` holds what the rule compares when that is not a plain fetch."""
    typ, cmp_ = r["type"], r["compare_type"]
    sfx = _SUFFIX.get(cmp_)
    val = _safe(r["value"], "l7 rule value")
    if sfx is None or typ not in ("PATH", "HOST_NAME", "FILE_TYPE", "HEADER", "COOKIE", *_SSL):
        raise ValueError(f"unsupported l7 rule {typ}/{cmp_}")
    if typ == "SSL_CONN_HAS_CERT":  # a boolean fetch; "FALSE" is the negated ACL (see _negated)
        return "ssl_c_used"
    if typ == "SSL_VERIFY_RESULT":
        if not val.isdigit():
            raise ValueError("SSL_VERIFY_RESULT takes a number")
        return f"ssl_c_verify -m int {val}"
    if typ == "SSL_DN_FIELD":
        return f"var({var}) -m {_MATCH[cmp_]} {val}"
    if typ == "PATH":
        return f"path{sfx} {val}"
    if typ == "HOST_NAME":
        return f"hdr{sfx}(host) -i {val}"
    if typ == "FILE_TYPE":
        if cmp_ == "EQUAL_TO":
            return f"path_end -i .{val}"
        if cmp_ == "REGEX":
            return f"path_reg -i [.]({val})$"
        raise ValueError("FILE_TYPE takes EQUAL_TO or REGEX")
    fetch = "hdr" if typ == "HEADER" else "cook"
    return f"{fetch}{sfx}({_safe(r.get('key') or '', 'l7 rule key')}) {val}"

def _safe(value, what: str) -> str:
    s = str(value)
    if not s or any(c.isspace() or not c.isprintable() for c in s):
        raise ValueError(f"unsafe {what} for haproxy config")
    return s


def _host(address) -> str:
    a = _safe(address, "address")
    return f"[{a}]" if ":" in a else a


def _backend(pool: dict, ls: dict) -> list[str]:
    http, hm, stick = ls["protocol"] in ("HTTP", "HTTPS"), pool.get("health_monitor"), pool.get("session_persistence") or {}
    out = [f"backend be_{_safe(pool['id'], 'pool id')}", f"    mode {'http' if http else 'tcp'}",
           f"    balance {_BALANCE.get(pool['lb_algorithm'], 'roundrobin')}",
           f"    timeout connect {int(ls.get('timeout_connect') or CONNECT)}s", f"    timeout server {int(ls.get('timeout_server') or IDLE)}s"]
    cookie = stick.get("type") == "COOKIE" and http
    if cookie:
        life = f" maxlife {int(stick['timeout'])}s" if stick.get("timeout") else ""
        out.append(f"    cookie {_safe(stick.get('cookie_name') or COOKIE, 'cookie name')} insert indirect nocache httponly{' secure' if ls['protocol'] == 'HTTPS' else ''}{life}")
    elif stick.get("type") == "SOURCE_IP":
        out += [f"    stick-table type ipv6 size 100k expire {int(stick.get('timeout') or STICK)}s peers sides", "    stick on src"]
    check = ""
    if hm:
        out.append(f"    timeout check {int(hm['timeout'])}s")
        if hm["type"] in ("HTTP", "HTTPS"):
            out.append(f"    option httpchk {_safe(hm.get('http_method') or 'GET', 'http_method')} {_safe(hm['url_path'], 'url_path')}")
            if hm.get("expected_codes"):
                out.append(f"    http-check expect status {_safe(hm['expected_codes'], 'expected_codes')}")
        check = f" check inter {int(hm['delay'])}s fall {int(hm['max_retries'])}" + (" check-ssl" + ("" if pool.get("member_tls") else " verify none") if hm["type"] == "HTTPS" else "")
    if any(m.get("backup") for m in pool["members"]):
        out.append("    option allbackups")
    tls, name = "", pool.get("member_tls_name")
    if pool.get("member_tls"):   # `verify` and the name count for the checks too
        tls = f" ssl verify required ca-file {_safe(pool['member_ca_path'], 'member_ca_path')}" if pool.get("member_ca_path") else " ssl verify none"
        tls += f" sni str({_safe(name, 'member_tls_name')}) check-sni {_safe(name, 'member_tls_name')}" if name else ""
        tls += f" verifyhost {name}" if name and pool.get("member_ca_path") else ""
    proxy = {"V1": " send-proxy", "V2": " send-proxy-v2"}.get(pool.get("proxy_protocol") or "", "")
    for m in pool["members"]:   # a weight of 0 gets no new sessions, but keeps those that stick to it
        own = (f" addr {_safe(m['monitor_address'], 'monitor_address')}" if m.get("monitor_address") else "") + (f" port {int(m['monitor_port'])}" if m.get("monitor_port") else "")
        out.append(f"    server m_{_safe(m['id'], 'member id')} {_host(m['address'])}:{int(m['protocol_port'])} weight {int(m['weight'])}{check}{own if check else ''}"
                   + tls + (" backup" if m.get("backup") else "") + proxy + (f" cookie {_safe(m['id'], 'member id')}" if cookie else ""))
    return [*out, ""]


def peers_port(listeners: list[dict]) -> int:
    """Where haproxy hears from the other side. The port of a listener is open for everybody, so it is none of those."""
    used = {int(ls["protocol_port"]) for ls in listeners}
    return next(p for p in range(PEERS, 65536) if p not in used)


def _peers(lb: dict, port: int) -> list[str]:
    """Who sticks to which member is told to the other side, and to the haproxy that takes over at a reload."""
    side, peer = lb.get("side"), lb.get("peer")
    if not side:
        return ["peers sides", f"    bind 127.0.0.1:{port}", "    server here", ""]
    return ["peers sides", f"    bind {_host(side['address'])}:{port}", f"    server {_safe(side['id'], 'side id')}",
            f"    server {_safe(peer['id'], 'side id')} {_host(peer['address'])}:{port}", ""]


def _tls(ls: dict) -> str:
    """What a listener speaks. TLS 1.3 has ciphers of its own, which haproxy takes apart from the others."""
    ciphers = [_safe(c, "tls_ciphers") for c in ls.get("tls_ciphers") or []]
    named = (("ciphers", [c for c in ciphers if not c.startswith("TLS_")]), ("ciphersuites", [c for c in ciphers if c.startswith("TLS_")]))
    return f" ssl-min-ver TLSv{_safe(ls.get('tls_min_version') or '1.2', 'tls_min_version')}" + "".join(f" {option} {':'.join(c)}" for option, c in named if c) \
        + (" alpn http/1.1" if ls.get("http2") is False else " alpn h2,http/1.1")


_DOWN = {"srv_op_state": "0", "srv_admin_state": "0", "srv_time_since_last_change": "0", "srv_check_health": "0", "srv_check_result": "2"}


def keep_state(state: str, listeners: list[dict]) -> str:
    """The members of haproxy's `show servers state` that are down and are still checked: one without a check would stay down for good.
    A new member of a pool that has others is down too, until its check passes; haproxy would send it requests while it still boots.
    haproxy takes the address and port of the check from here rather than from its configuration, so they are the ones of now."""
    pools = [p for ls in listeners for p in ls.get("pools", []) if p.get("health_monitor")]
    checked = {f"m_{m['id']}": m for p in pools for m in p["members"]}
    lines = state.splitlines()
    if lines[:1] != ["1"] or len(lines) < 2:
        return "1\n"
    names, down = lines[1].removeprefix("# ").split(), []
    rows = [dict(zip(names, line.split())) for line in lines[2:]]
    known, beside = {r.get("srv_name") for r in rows}, {r.get("be_name"): r for r in rows}
    for p in pools:
        if like := beside.get(f"be_{p['id']}"):
            rows += [{**like, "srv_name": f"m_{m['id']}", "srv_addr": m["address"], "srv_port": str(m["protocol_port"]), **dict.fromkeys(("srv_uweight", "srv_iweight"), str(m["weight"])), **_DOWN} for m in p["members"] if f"m_{m['id']}" not in known]
    for row in rows:
        if (m := checked.get(row.get("srv_name", ""))) and row["srv_op_state"] == "0":
            row["srv_check_port"], row["srv_check_addr"] = str(m.get("monitor_port") or 0), m.get("monitor_address") or "-"
            down.append(" ".join(row[n] for n in names))
    return "\n".join([*lines[:2], *down]) + "\n"


def render(lb: dict, listeners: list[dict], stats_socket: str | None = None, state_file: str | None = None) -> str:
    """haproxy keeps members whose health check fails out of rotation itself, so OFFLINE ones stay in the file. `state_file`: who was
    down before a reload (keep_state), else every member would get traffic until its checks have failed again."""
    room = min(sum(int(ls.get("connection_limit") or CONNECTIONS) for ls in listeners) or CONNECTIONS, 200_000)
    sticky = any((p.get("session_persistence") or {}).get("type") == "SOURCE_IP" for ls in listeners for p in ls["pools"])
    out = ["global", f"    maxconn {room}", *([f"    localpeer {_safe((lb.get('side') or {'id': 'here'})['id'], 'side id')}"] if sticky else [])] + ([f"    stats socket {_safe(stats_socket, 'socket')} mode 600 level user"] if stats_socket else [])
    out += ([f"    server-state-file {_safe(state_file, 'state file')}"] if state_file else []) + ["", "defaults", *(["    load-server-state-from-file global"] if state_file else []),
           f"    timeout connect {CONNECT}s", f"    timeout client {IDLE}s", f"    timeout server {IDLE}s", ""]
    out += _peers(lb, peers_port(listeners)) if sticky else []
    vip = _host(lb["vip_address"])
    for ls in listeners:
        lid = _safe(ls["id"], "listener id")
        http = ls["protocol"] in ("HTTP", "HTTPS")
        mode = "http" if http else "tcp"
        bind = f"    bind {vip}:{int(ls['protocol_port'])}"
        if ls["protocol"] == "HTTPS" and ls.get("ssl_cert_path"):
            bind += " ssl " + (f"crt-list {_safe(ls['crt_list_path'], 'crt_list_path')}" if ls.get("crt_list_path") else f"crt {_safe(ls['ssl_cert_path'], 'ssl_cert_path')}") + _tls(ls)
            mode_ = {"OPTIONAL": "optional", "MANDATORY": "required"}.get(ls.get("client_authentication"))
            if mode_ and ls.get("client_ca_path"):
                # optional + crt-ignore-err: a bad client cert still connects, so SSL_VERIFY_RESULT rules can route it
                bind += f" ca-file {_safe(ls['client_ca_path'], 'client_ca_path')} verify {mode_}" + (f" crl-file {_safe(ls['client_crl_path'], 'client_crl_path')}" if ls.get("client_crl_path") else "") + (" crt-ignore-err all" if mode_ == "optional" else "")
        out += [f"frontend fe_{lid}", bind, f"    mode {mode}", f"    maxconn {int(ls.get('connection_limit') or CONNECTIONS)}",
                f"    timeout client {int(ls.get('timeout_client') or IDLE)}s"]
        if ls.get("allowed_cidrs"):   # the security group of the address says the same; this holds whatever groups the port has
            out.append(f"    tcp-request connection reject unless {{ src {' '.join(_safe(c, 'allowed_cidrs') for c in ls['allowed_cidrs'])} }}")
        if http:
            out += ["    option forwardfor", "    option idle-close-on-response"]   # after a reload an idle client hears `Connection: close` with its next answer
            out += [f"    http-request set-header {h} {_HEADERS[h].format(proto=ls['protocol'].lower())}" for h in ls.get("insert_headers") or []]
        default = ls.get("default_pool_id")
        pooled = False
        for i, pol in enumerate(sorted(ls.get("policies", []), key=lambda p: p["position"])):
            conds = []
            for j, r in enumerate(pol["rules"]):
                if r["type"] == "SSL_DN_FIELD":
                    # with client_authentication OPTIONAL anybody can present any name: it counts only when a CA of the listener signed it
                    out.append(f"    http-request set-var(txn.p{i}r{j}) ssl_c_s_dn({_safe(r.get('key') or '', 'l7 rule key')}) if {{ ssl_c_used }} {{ ssl_c_verify 0 }}")
                out.append(f"    acl p{i}r{j} {_acl(r, f'txn.p{i}r{j}')}")
                conds.append(("!" if _negated(r) else "") + f"p{i}r{j}")
            # first matching policy wins: once a pool policy matched, txn.pool is set and later rules are skipped
            cond = " if " + " ".join(conds + ["!{ var(txn.pool) -m found }"])
            if pol["action"] == "REJECT":
                out.append(f"    http-request deny{cond}")
            elif pol["action"] in ("REDIRECT_TO_URL", "REDIRECT_PREFIX"):
                kind, url = ("location", pol.get("redirect_url")) if pol["action"] == "REDIRECT_TO_URL" else ("prefix", pol.get("redirect_prefix"))
                out.append(f"    http-request redirect {kind} {_safe(url, 'redirect target')} code {int(pol.get('redirect_http_code') or 302)}{cond}")
            elif pol.get("redirect_pool_id"):
                out.append(f"    http-request set-var(txn.pool) str(be_{_safe(pol['redirect_pool_id'], 'pool id')}){cond}")
                pooled = True
        if pooled:
            out.append("    use_backend %[var(txn.pool)] if { var(txn.pool) -m found }")
        if default:
            out.append(f"    default_backend be_{_safe(default, 'pool id')}")
        out.append("")
    owners = {ls["id"]: ls for ls in listeners}
    pools = {pool["id"]: (pool, owners.get(pool.get("listener_id"), ls)) for ls in listeners for pool in ls["pools"]}
    for pool, ls in pools.values():   # each once: the L7 policies of several listeners may lead to the same pool
        out += _backend(pool, ls)
    return "\n".join(out)
