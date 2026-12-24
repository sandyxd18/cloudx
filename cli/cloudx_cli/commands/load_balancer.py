"""cloudx load-balancer: NLB (L4) and ALB (L7). Load balancers, listeners and pools go by name or id."""
import time

import click

from cloudx_cli.app import cli
from cloudx_cli.common import DEFAULT_URLS, _api, _output

COLUMNS = ["id", "name", "lb_type", "vip_address", "vip_floating_ip", "provisioning_status", "operating_status", "status_reason"]
LISTENER = ["id", "name", "protocol", "protocol_port", "default_pool_id", "allowed_cidrs"]
POOL = ["id", "name", "protocol", "protocol_port", "lb_algorithm", "listener_id"]
MEMBER = ["id", "name", "address", "protocol_port", "weight", "backup", "operating_status"]
NONE = object()   # `none` on the command line: take the option away


TOPOLOGY = click.Choice(["single", "active-standby"], case_sensitive=False)


def _topology(value: str | None) -> str | None:
    return value and value.upper().replace("-", "_")


def _call(ctx, method: str, path: str, **kw):
    return _api(method, f"{DEFAULT_URLS['load-balancer']}{path}", ctx.obj["profile"], **kw)


class OrNone(click.ParamType):
    """A value, or `none` to take the option away."""

    def __init__(self, kind):
        self.kind = click.types.convert_type(kind)
        self.name = f"{self.kind.name}|none"

    def convert(self, value, param, ctx):
        return NONE if value == "none" else self.kind.convert(value, param, ctx)


def _given(**options) -> dict:
    """The body of a request: options that were given, null for `none`."""
    return {k: None if v is NONE else v for k, v in options.items() if v is not None and v != ()}


def _need(body: dict) -> dict:
    if not body:
        raise click.UsageError("nothing to change")
    return body


def _resolve(ctx, kind: str, ref: str, lb: str | None) -> str:
    """The id of a listener or pool. Names are unique in no scope, so a name that several have is refused."""
    if _uuid(ref):
        return ref
    rows = _call(ctx, "get", f"/{kind}s", params={"name": ref, **({"load_balancer": lb} if lb else {})})[f"{kind}s"]
    if len(rows) != 1:
        raise click.ClickException(f"no {kind} is named {ref}" if not rows else f"{len(rows)} {kind}s are named {ref}: use the id, or --load-balancer")
    return rows[0]["id"]


def _listener(ctx, ref: str) -> str:
    return _resolve(ctx, "listener", ref, ctx.obj.get("lb"))


def _pool(ctx, ref: str) -> str:
    return _resolve(ctx, "pool", ref, ctx.obj.get("lb"))


def _wait(ctx, ref: str, timeout: int, gone: bool = False) -> dict | None:
    """Until nothing is pending. Ends the command with an error when it failed or takes too long."""
    until = time.monotonic() + timeout
    while True:
        found = [x for x in _call(ctx, "get", "/load-balancers")["load_balancers"] if ref in (x["id"], x["name"])]
        if gone and not found:
            return None
        if len(found) != 1:
            raise click.ClickException(f"load balancer {ref} not found" if not found else f"{len(found)} load balancers are named {ref}: use the id")
        lb = found[0]
        if lb["provisioning_status"] == "ERROR" and not gone:
            raise click.ClickException(f"{lb['name']}: {lb.get('status_reason') or 'ERROR'} (it is tried again)")
        if lb["provisioning_status"] == "ACTIVE" and not gone:
            return lb
        if time.monotonic() > until:
            raise click.ClickException(f"{lb['name']} is still {lb['provisioning_status']} after {timeout} s: {lb.get('status_reason') or 'no reason given'}")
        time.sleep(1)


def _options(*options):
    def add(f):
        for option in reversed(options):
            f = option(f)
        return f
    return add


# ═══════════════════════════════════════════════════════════════════════════════
# LOAD BALANCER
# ═══════════════════════════════════════════════════════════════════════════════
@cli.group("load-balancer")
@click.option("--load-balancer", "--lb", "lb", help="look for the names of listeners and pools in this load balancer only")
@click.pass_context
def load_balancer(ctx, lb):
    """Manage load balancers (NLB L4 & ALB L7)"""
    ctx.obj["lb"] = lb


@load_balancer.command("list")
@click.pass_context
def lb_list(ctx):
    _output(_call(ctx, "get", "/load-balancers")["load_balancers"], ctx.obj["fmt"], COLUMNS)


@load_balancer.command("show")
@click.argument("ref")
@click.pass_context
def lb_show(ctx, ref):
    _output(_call(ctx, "get", f"/load-balancers/{ref}"), ctx.obj["fmt"])


@load_balancer.command("create")
@click.argument("name")
@click.option("--network", required=True, help="Network name or ID")
@click.option("--subnet", default=None, help="Subnet name or ID")
@click.option("--type", "lb_type", type=click.Choice(["nlb", "alb"], case_sensitive=False), default="nlb", show_default=True,
              help="nlb: TCP and UDP, in OVN on every node. alb: also HTTP and HTTPS, in HAProxy on one node")
@click.option("--floating-network", default=None, help="also give it a floating IP from this external network")
@click.option("--topology", type=TOPOLOGY, default=None, help="of an ALB: on one node, or on two of which one takes over; as good as the cloud can unless told")
@click.option("--wait", is_flag=True, help="until it works, up to 60 seconds")
@click.pass_context
def lb_create(ctx, name, network, subnet, lb_type, floating_network, topology, wait):
    body = _given(name=name, vip_network_id=network, lb_type=lb_type.upper(), vip_subnet_id=subnet, floating_network=floating_network, topology=_topology(topology))
    data = _call(ctx, "post", "/load-balancers", json=body, timeout=90)
    _output(_wait(ctx, data["id"], 60) if wait else data, ctx.obj["fmt"])


@load_balancer.command("update")
@click.argument("ref")
@click.option("--name", default=None)
@click.option("--managed-security-group", is_flag=True, default=None,
              help="let the security group of an ALB from before 2.0 follow its listeners, as it does for new ones; there is no way back")
@click.option("--topology", type=TOPOLOGY, default=None, help="run an ALB on two nodes, or on one again; interrupts it for some seconds")
@click.pass_context
def lb_update(ctx, ref, name, managed_security_group, topology):
    body = _need(_given(name=name, managed_security_group=managed_security_group, topology=_topology(topology)))
    _output(_call(ctx, "put", f"/load-balancers/{ref}", json=body), ctx.obj["fmt"])


@load_balancer.command("failover")
@click.argument("ref")
@click.pass_context
def lb_failover(ctx, ref):
    """Admin: move an ALB to its standby, or one that is on one node to another node"""
    _call(ctx, "post", f"/load-balancers/{ref}/failover")
    click.echo(f"✓ Load balancer {ref} moves to another node")


@load_balancer.command("stats")
@click.argument("ref")
@click.pass_context
def lb_stats(ctx, ref):
    """What was counted since it was made: in all, of each listener and of each member (ALB)"""
    data = _call(ctx, "get", f"/load-balancers/{ref}/stats")
    if ctx.obj["fmt"] == "json":
        return _output(data, "json")
    rows = [{"what": "load balancer", "name": ref, **data}]
    rows += [{"what": "listener", **x, "name": f"{x['name']} (:{x['protocol_port']})"} for x in data["listeners"]]
    rows += [{"what": "member", **x, "name": f"{x['name'] or x['address']} (:{x['protocol_port']})"} for x in data["members"]]
    _output(rows, ctx.obj["fmt"], ["what", "name", "operating_status", "active_connections", "total_connections", "requests", "errors", "bytes_in", "bytes_out"])


@load_balancer.command("wait")
@click.argument("ref")
@click.option("--timeout", type=int, default=60, show_default=True, help="seconds")
@click.pass_context
def lb_wait(ctx, ref, timeout):
    """Until the last change works; fails with the reason when it could not be applied"""
    _output(_wait(ctx, ref, timeout), ctx.obj["fmt"])


@load_balancer.command("delete")
@click.argument("ref")
@click.option("--wait", is_flag=True, help="until nothing is left of it, up to 90 seconds")
@click.pass_context
def lb_delete(ctx, ref, wait):
    data = _call(ctx, "delete", f"/load-balancers/{ref}")
    if wait and data["status"] != "deleted":
        _wait(ctx, data["id"], 90, gone=True)
        data["status"] = "deleted"
    click.echo(f"✓ Load balancer {ref} {'deleted' if data['status'] == 'deleted' else 'is being deleted'}")


# ── Certificates ─────────────────────────────────────────────────────────────
@load_balancer.group("certificate")
def lb_certificate():
    """Manage load balancer SSL/TLS certificates"""


def _read_pem_files(cert_path: str, key_path: str | None = None) -> tuple[str, str]:
    with open(cert_path, "r", encoding="utf-8") as f:
        cert_data = f.read()
    if key_path:
        with open(key_path, "r", encoding="utf-8") as f:
            key_data = f.read()
        return cert_data.strip(), key_data.strip()

    cert_lines = []
    key_lines = []
    in_key = False
    for line in cert_data.splitlines(keepends=True):
        if "BEGIN" in line and "KEY" in line:
            in_key = True
        if in_key:
            key_lines.append(line)
        else:
            cert_lines.append(line)
        if "END" in line and "KEY" in line:
            in_key = False

    cert_pem = "".join(cert_lines).strip()
    key_pem = "".join(key_lines).strip()
    if not key_pem:
        key_pem = cert_pem
    return cert_pem, key_pem


def _uuid(ref: str) -> bool:
    return len(ref) == 36 and ref.count("-") == 4


def _certificates(ctx, lb_ref: str, refs: list[str]) -> list[str]:
    """The ids of certificates of a load balancer, given by name or id."""
    rows = [] if all(map(_uuid, refs)) else _call(ctx, "get", f"/load-balancers/{lb_ref}/certificates")["certificates"]
    out = []
    for ref in refs:
        found = [ref] if _uuid(ref) else [c["id"] for c in rows if c["name"] == ref]
        if len(found) != 1:
            raise click.ClickException(f"the load balancer has no certificate named {ref}" if not found else f"{len(found)} certificates are named {ref}: use the id")
        out += found
    return out


_certificate_source = _options(
    click.option("--cert", type=click.Path(exists=True, dir_okay=False), help="PEM file: the certificate, and its chain after it. May have the key too"),
    click.option("--key", type=click.Path(exists=True, dir_okay=False), help="PEM file of the private key, without a passphrase"),
    click.option("--container", "container_id", help="ID of a certificate container in key-manager, instead of files"),
)


def _certificate_body(name, cert, key, container_id) -> dict:
    if (key and not cert) or (cert and container_id):
        raise click.UsageError("give --cert (and --key), or --container")
    certificate_pem, private_key_pem = _read_pem_files(cert, key) if cert else (None, None)
    return _given(name=name, container_id=container_id, certificate_pem=certificate_pem, private_key_pem=private_key_pem)


@lb_certificate.command("create")
@click.argument("lb_ref")
@click.option("--name", help="needed with --cert; a container gives its own")
@_certificate_source
@click.pass_context
def cert_create(ctx, lb_ref, name, cert, key, container_id):
    """From files, which key-manager stores, or from a container that is there"""
    if not container_id and not (cert and name):
        raise click.UsageError("give --name and --cert (and --key), or --container")
    _output(_call(ctx, "post", f"/load-balancers/{lb_ref}/certificates", json=_certificate_body(name, cert, key, container_id)), ctx.obj["fmt"])


@lb_certificate.command("update")
@click.argument("lb_ref")
@click.argument("cert_ref")
@click.option("--name")
@_certificate_source
@click.pass_context
def cert_update(ctx, lb_ref, cert_ref, name, cert, key, container_id):
    """Renew it: the listeners that serve it take the new one, and no connection is lost"""
    body = _need(_certificate_body(name, cert, key, container_id))
    _output(_call(ctx, "put", f"/load-balancers/{lb_ref}/certificates/{_certificates(ctx, lb_ref, [cert_ref])[0]}", json=body), ctx.obj["fmt"])


@lb_certificate.command("list")
@click.argument("lb_ref")
@click.pass_context
def cert_list(ctx, lb_ref):
    _output(_call(ctx, "get", f"/load-balancers/{lb_ref}/certificates")["certificates"], ctx.obj["fmt"], ["id", "name", "dns_names", "not_after", "container_id", "listeners"])


@lb_certificate.command("show")
@click.argument("lb_ref")
@click.argument("cert_ref")
@click.pass_context
def cert_show(ctx, lb_ref, cert_ref):
    _output(_call(ctx, "get", f"/load-balancers/{lb_ref}/certificates/{_certificates(ctx, lb_ref, [cert_ref])[0]}"), ctx.obj["fmt"])


@lb_certificate.command("delete")
@click.argument("lb_ref")
@click.argument("cert_ref")
@click.pass_context
def cert_delete(ctx, lb_ref, cert_ref):
    _call(ctx, "delete", f"/load-balancers/{lb_ref}/certificates/{_certificates(ctx, lb_ref, [cert_ref])[0]}")
    click.echo(f"✓ Certificate {cert_ref} deleted")


# ── Listeners ────────────────────────────────────────────────────────────────
@load_balancer.group("listener")
def lb_listener():
    """Manage load balancer listeners"""


def _text(path: str | None) -> str | None:
    if path is None:
        return None
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except OSError as exc:
        raise click.UsageError(f"{path}: {exc.strerror}") from None


_PEM = click.Path(exists=True, dir_okay=False)
_listener_options = _options(
    click.option("--certificate", "--certificate-id", "certificate_id", default=None, help="Name or ID of the certificate, for HTTPS"),
    click.option("--sni-certificate", "sni_certificate_ids", multiple=True, help="another certificate, for clients that ask for a name in it; can be given several times"),
    click.option("--tls-min-version", type=click.Choice(["1.2", "1.3", "none"]), help="(1.2)"),
    click.option("--tls-cipher", "tls_ciphers", multiple=True, help="only these; can be given several times"),
    click.option("--http2/--no-http2", default=None, help="offer HTTP/2 to HTTPS clients (yes)"),
    click.option("--client-authentication", type=click.Choice(["NONE", "OPTIONAL", "MANDATORY"]), default=None, help="Ask HTTPS clients for a certificate"),
    click.option("--client-ca-file", type=_PEM, default=None, help="PEM bundle of the CAs that sign client certificates"),
    click.option("--client-crl-file", type=_PEM, default=None, help="PEM CRL for those CAs"),
    click.option("--connection-limit", type=OrNone(int), help="connections at a time (4096)"),
    click.option("--timeout-client", type=OrNone(int), help="seconds that a client may be silent (30)"),
    click.option("--timeout-connect", type=OrNone(int), help="seconds until a member takes a connection (5)"),
    click.option("--timeout-server", type=OrNone(int), help="seconds that a member may be silent (30)"),
    click.option("--insert-header", "insert_headers", multiple=True, type=click.Choice(["X-Forwarded-Proto", "X-Forwarded-Port"]), help="tell the members; can be given twice"),
    click.option("--allow", "allowed_cidrs", multiple=True, metavar="CIDR", help="who may connect; can be given several times, `none` for everybody"),
)


def _listener_body(ctx, lb_ref, o: dict) -> dict:
    """`lb_ref`: gives the load balancer, for the names of its certificates."""
    o = dict(o, client_ca_pem=_text(o.pop("client_ca_file")), client_crl_pem=_text(o.pop("client_crl_file")))
    for several in ("allowed_cidrs", "sni_certificate_ids", "tls_ciphers"):
        if o[several] == ("none",):
            o[several] = NONE
    if o["tls_min_version"] == "none":
        o["tls_min_version"] = NONE
    first, more = o["certificate_id"], o["sni_certificate_ids"]
    if refs := [*([first] if first else []), *(more if isinstance(more, tuple) else [])]:
        ids = _certificates(ctx, None if all(map(_uuid, refs)) else lb_ref(), refs)
        o["certificate_id"] = ids.pop(0) if first else None
        if ids:
            o["sni_certificate_ids"] = tuple(ids)
    return _given(**{k: list(v) if isinstance(v, tuple) and v else v for k, v in o.items()})


@lb_listener.command("list")
@click.argument("lb_ref", required=False)
@click.pass_context
def listener_list(ctx, lb_ref):
    """Of one load balancer, or all that you may see"""
    _output(_call(ctx, "get", f"/load-balancers/{lb_ref}/listeners" if lb_ref else "/listeners")["listeners"], ctx.obj["fmt"], LISTENER)


@lb_listener.command("show")
@click.argument("listener_ref")
@click.pass_context
def listener_show(ctx, listener_ref):
    _output(_call(ctx, "get", f"/listeners/{_listener(ctx, listener_ref)}"), ctx.obj["fmt"])


@lb_listener.command("create")
@click.argument("lb_ref")
@click.option("--name", required=True, help="Listener name")
@click.option("--port", "protocol_port", required=True, type=int, help="Protocol port (e.g. 80, 443)")
@click.option("--protocol", type=click.Choice(["HTTP", "TCP", "UDP", "HTTPS"]), default="HTTP", show_default=True, help="Protocol")
@_listener_options
@click.pass_context
def listener_create(ctx, lb_ref, **options):
    _output(_call(ctx, "post", f"/load-balancers/{lb_ref}/listeners", json=_listener_body(ctx, lambda: lb_ref, options)), ctx.obj["fmt"])


@lb_listener.command("update")
@click.argument("listener_ref")
@click.option("--name", default=None)
@click.option("--default-pool", default=None, help="the pool that gets the traffic, or `none`")
@click.option("--clear-crl", is_flag=True, help="Remove the stored CRL")
@click.option("--clear-headers", is_flag=True, help="Insert no headers any more")
@_listener_options
@click.pass_context
def listener_update(ctx, listener_ref, default_pool, clear_crl, clear_headers, **options):
    """What is not given stays; `none` takes an option away"""
    listener = _listener(ctx, listener_ref)
    body = _listener_body(ctx, lambda: _call(ctx, "get", f"/listeners/{listener}")["load_balancer_id"], options)
    if default_pool:
        body["default_pool_id"] = None if default_pool == "none" else _pool(ctx, default_pool)
    if clear_crl:
        body.setdefault("client_crl_pem", None)
    if clear_headers:
        body.setdefault("insert_headers", None)
    _output(_call(ctx, "put", f"/listeners/{listener}", json=_need(body)), ctx.obj["fmt"])


@lb_listener.command("delete")
@click.argument("listener_ref")
@click.pass_context
def listener_delete(ctx, listener_ref):
    _call(ctx, "delete", f"/listeners/{_listener(ctx, listener_ref)}")
    click.echo(f"✓ Listener {listener_ref} deleted")


# ── Pools ────────────────────────────────────────────────────────────────────
@load_balancer.group("pool")
def lb_pool():
    """Manage load balancer pools and members"""


_ALGORITHM = click.Choice(["ROUND_ROBIN", "LEAST_CONNECTIONS", "SOURCE_IP"])
_pool_options = _options(
    click.option("--persistence", type=click.Choice(["cookie", "source-ip", "none"]), help="keep a client on its member (ALB; for an NLB use --algorithm SOURCE_IP)"),
    click.option("--cookie-name", default=None, help="with --persistence cookie (CLOUDXLB)"),
    click.option("--persistence-timeout", type=int, default=None, help="seconds: life of the cookie, or how long an address is remembered (1800)"),
    click.option("--proxy-protocol", type=click.Choice(["v1", "v2", "none"]), help="tell the members the client's address this way (ALB)"),
    click.option("--member-tls/--no-member-tls", default=None, help="speak TLS to the members (ALB)"),
    click.option("--member-ca-file", default=None, help="PEM file of the CA that must have signed their certificates, or `none` to take any"),
    click.option("--member-tls-name", type=OrNone(str), default=None, help="the name that their certificates must be for"),
)


def _pool_body(persistence, cookie_name, persistence_timeout, proxy_protocol, member_ca_file, **rest) -> dict:
    if not persistence and (cookie_name or persistence_timeout):
        raise click.UsageError("--cookie-name and --persistence-timeout go with --persistence")
    stick = None
    if persistence:
        stick = NONE if persistence == "none" else _given(type=persistence.replace("-", "_").upper(), cookie_name=cookie_name, timeout=persistence_timeout)
    proxy = NONE if proxy_protocol == "none" else proxy_protocol and proxy_protocol.upper()
    return _given(session_persistence=stick, proxy_protocol=proxy, member_ca_pem=NONE if member_ca_file == "none" else _text(member_ca_file), **rest)


@lb_pool.command("create")
@click.argument("listener_ref")
@click.option("--name", required=True, help="Pool name")
@click.option("--port", type=int, required=True, help="the port of its members, unless they say another")
@click.option("--algorithm", type=_ALGORITHM, default="ROUND_ROBIN", show_default=True)
@click.option("--server-group", default=None, help="Server Group ID to auto-sync members")
@click.option("--member", "members", multiple=True, metavar="ADDRESS[:PORT]", help="can be given several times")
@_pool_options
@click.pass_context
def pool_create(ctx, listener_ref, name, port, algorithm, server_group, members, **options):
    """The first pool of a listener gets its traffic, later ones are for L7 policies"""
    listed = []
    for m in members:
        address, _, own = m.rpartition(":") if m.count(":") == 1 or "]:" in m else (m, "", "")
        listed.append(_given(address=address.strip("[]"), protocol_port=int(own) if own else None))
    body = _pool_body(**options, name=name, protocol_port=port, lb_algorithm=algorithm, server_group_id=server_group, members=listed or None)
    _output(_call(ctx, "post", f"/listeners/{_listener(ctx, listener_ref)}/pools", json=body), ctx.obj["fmt"])


@lb_pool.command("list")
@click.argument("lb_ref", required=False)
@click.pass_context
def pool_list(ctx, lb_ref):
    """Of one load balancer, or all that you may see"""
    _output(_call(ctx, "get", "/pools", params={"load_balancer": lb_ref} if lb_ref else {})["pools"], ctx.obj["fmt"], POOL)


@lb_pool.command("show")
@click.argument("pool_ref")
@click.pass_context
def pool_show(ctx, pool_ref):
    _output(_call(ctx, "get", f"/pools/{_pool(ctx, pool_ref)}"), ctx.obj["fmt"])


@lb_pool.command("update")
@click.argument("pool_ref")
@click.option("--name", default=None)
@click.option("--port", type=int, default=None, help="for members that come later")
@click.option("--algorithm", type=_ALGORITHM, default=None)
@_pool_options
@click.pass_context
def pool_update(ctx, pool_ref, name, port, algorithm, **options):
    """What is not given stays; `none` takes an option away"""
    body = _need(_pool_body(**options, name=name, protocol_port=port, lb_algorithm=algorithm))
    _output(_call(ctx, "put", f"/pools/{_pool(ctx, pool_ref)}", json=body), ctx.obj["fmt"])


@lb_pool.command("delete")
@click.argument("pool_ref")
@click.pass_context
def pool_delete(ctx, pool_ref):
    """With its members and its health monitor"""
    _call(ctx, "delete", f"/pools/{_pool(ctx, pool_ref)}")
    click.echo(f"✓ Pool {pool_ref} deleted")


@lb_pool.command("sync")
@click.argument("pool_ref")
@click.pass_context
def pool_sync(ctx, pool_ref):
    """Make the members those of the pool's server group"""
    _output(_call(ctx, "post", f"/pools/{_pool(ctx, pool_ref)}/sync")["members"], ctx.obj["fmt"], MEMBER)


# ── Members ──────────────────────────────────────────────────────────────────
@load_balancer.group("member")
def lb_member():
    """Manage the members of a pool. MEMBER is its id, name or address, or the id of its server"""


_member_options = _options(
    click.option("--weight", type=int, default=None, help="0 to 256; 0 gets no new connections (NLB: 0 or 1)"),
    click.option("--backup/--no-backup", default=None, help="only when all others are down (ALB)"),
    click.option("--monitor-address", type=OrNone(str), default=None, help="check this address instead (ALB)"),
    click.option("--monitor-port", type=OrNone(int), default=None, help="check this port instead (ALB)"),
)


def _member(ctx, pool: str, ref: str) -> str:
    rows = _call(ctx, "get", f"/pools/{pool}/members")["members"]
    found = [m for m in rows if ref == m["id"]] or [m for m in rows if ref in (m["name"], m["address"], f"{m['address']}:{m['protocol_port']}", m["instance_id"])]
    if len(found) != 1:
        raise click.ClickException(f"the pool has no member {ref}" if not found else f"{len(found)} members are {ref}: use the id")
    return found[0]["id"]


@lb_member.command("list")
@click.argument("pool_ref")
@click.pass_context
def member_list(ctx, pool_ref):
    _output(_call(ctx, "get", f"/pools/{_pool(ctx, pool_ref)}/members")["members"], ctx.obj["fmt"], MEMBER)


@lb_member.command("add")
@click.argument("pool_ref")
@click.argument("address")
@click.option("--port", type=int, default=None, help="default: that of the pool")
@click.option("--name", default=None)
@click.option("--server", default=None, help="the id of the server that has the address")
@_member_options
@click.pass_context
def member_add(ctx, pool_ref, address, port, server, **options):
    body = _given(address=address, protocol_port=port, instance_id=server, **options)
    _output(_call(ctx, "post", f"/pools/{_pool(ctx, pool_ref)}/members", json=body), ctx.obj["fmt"])


@lb_member.command("show")
@click.argument("pool_ref")
@click.argument("member")
@click.pass_context
def member_show(ctx, pool_ref, member):
    pool = _pool(ctx, pool_ref)
    _output(_call(ctx, "get", f"/pools/{pool}/members/{_member(ctx, pool, member)}"), ctx.obj["fmt"])


@lb_member.command("update")
@click.argument("pool_ref")
@click.argument("member")
@click.option("--name", default=None)
@_member_options
@click.pass_context
def member_update(ctx, pool_ref, member, **options):
    """What is not given stays; `none` takes an option away"""
    body, pool = _need(_given(**options)), _pool(ctx, pool_ref)
    _output(_call(ctx, "put", f"/pools/{pool}/members/{_member(ctx, pool, member)}", json=body), ctx.obj["fmt"])


@lb_member.command("remove")
@click.argument("pool_ref")
@click.argument("member")
@click.pass_context
def member_remove(ctx, pool_ref, member):
    pool = _pool(ctx, pool_ref)
    _call(ctx, "delete", f"/pools/{pool}/members/{_member(ctx, pool, member)}")
    click.echo(f"✓ Member {member} removed")


# ── Health monitors ──────────────────────────────────────────────────────────
@load_balancer.group("monitor")
def lb_monitor():
    """Manage the health monitor of a pool"""


_KIND = click.Choice(["TCP", "UDP", "HTTP", "HTTPS"])
_monitor_options = _options(
    click.option("--delay", type=int, default=None, help="seconds between two checks (5)"),
    click.option("--timeout", type=int, default=None, help="seconds to wait for an answer, not more than --delay (5)"),
    click.option("--max-retries", type=int, default=None, help="failures until a member is offline (3)"),
    click.option("--url-path", default=None, help="HTTP and HTTPS: what is asked for (/)"),
    click.option("--http-method", type=click.Choice(["GET", "HEAD", "OPTIONS", "POST", "PUT"]), default=None, help="HTTP and HTTPS (GET)"),
    click.option("--expected-codes", type=OrNone(str), default=None, help="HTTP and HTTPS, such as 200-204,301 (2xx and 3xx)"),
)


@lb_monitor.command("create")
@click.argument("pool_ref")
@click.option("--type", "type_", type=_KIND, default="TCP", show_default=True, help="NLB: TCP, or UDP for a UDP listener. ALB: TCP, HTTP, HTTPS")
@_monitor_options
@click.pass_context
def monitor_create(ctx, pool_ref, type_, **options):
    _output(_call(ctx, "post", f"/pools/{_pool(ctx, pool_ref)}/health-monitors", json=_given(type=type_, **options)), ctx.obj["fmt"])


@lb_monitor.command("show")
@click.argument("pool_ref")
@click.pass_context
def monitor_show(ctx, pool_ref):
    _output(_call(ctx, "get", f"/pools/{_pool(ctx, pool_ref)}/health-monitors"), ctx.obj["fmt"])


@lb_monitor.command("update")
@click.argument("pool_ref")
@click.option("--type", "type_", type=_KIND, default=None)
@_monitor_options
@click.pass_context
def monitor_update(ctx, pool_ref, type_, **options):
    """What is not given stays"""
    _output(_call(ctx, "put", f"/pools/{_pool(ctx, pool_ref)}/health-monitors", json=_need(_given(type=type_, **options))), ctx.obj["fmt"])


@lb_monitor.command("delete")
@click.argument("pool_ref")
@click.pass_context
def monitor_delete(ctx, pool_ref):
    _call(ctx, "delete", f"/pools/{_pool(ctx, pool_ref)}/health-monitors")
    click.echo(f"✓ Health monitor of {pool_ref} deleted")


# ── L7 Policies ──────────────────────────────────────────────────────────────
@load_balancer.group("l7policy")
def lb_l7policy():
    """Manage L7 policies"""


@lb_l7policy.command("create")
@click.argument("listener_ref")
@click.option("--name", required=True, help="L7 policy name")
@click.option("--action", type=click.Choice(["REDIRECT_TO_POOL", "REJECT", "REDIRECT_TO_URL", "REDIRECT_PREFIX"]), default="REDIRECT_TO_POOL", help="Policy action")
@click.option("--redirect-pool", default=None, help="Target pool for REDIRECT_TO_POOL")
@click.option("--redirect-url", default=None, help="Target URL for REDIRECT_TO_URL")
@click.option("--redirect-prefix", default=None, help="Target prefix for REDIRECT_PREFIX")
@click.option("--redirect-http-code", type=int, default=None, help="301, 302 (default), 303, 307 or 308")
@click.option("--position", type=int, default=1, help="Policy evaluation position")
@click.option("--disable", is_flag=True, help="Create with admin_state_up=false")
@click.pass_context
def l7policy_create(ctx, listener_ref, name, action, redirect_pool, redirect_url, redirect_prefix, redirect_http_code, position, disable):
    payload = {"name": name, "action": action, "position": position, "admin_state_up": not disable}
    for k, v in (("redirect_pool_id", redirect_pool and _pool(ctx, redirect_pool)), ("redirect_url", redirect_url),
                 ("redirect_prefix", redirect_prefix), ("redirect_http_code", redirect_http_code)):
        if v is not None:
            payload[k] = v
    data = _call(ctx, "post", f"/listeners/{_listener(ctx, listener_ref)}/l7policies", json=payload)
    _output(data, ctx.obj["fmt"])


@lb_l7policy.command("list")
@click.argument("listener_ref")
@click.pass_context
def l7policy_list(ctx, listener_ref):
    data = _call(ctx, "get", f"/listeners/{_listener(ctx, listener_ref)}/l7policies")
    _output(data.get("l7policies", data.get("items", data)), ctx.obj["fmt"], ["id", "name", "action", "position", "redirect_pool_id", "redirect_url", "redirect_prefix", "admin_state_up"])

@lb_l7policy.command("show")
@click.argument("policy_ref")
@click.pass_context
def l7policy_show(ctx, policy_ref):
    _output(_call(ctx, "get", f"/l7policies/{policy_ref}"), ctx.obj["fmt"])

@lb_l7policy.command("update")
@click.argument("policy_ref")
@click.option("--name", default=None)
@click.option("--action", type=click.Choice(["REDIRECT_TO_POOL", "REJECT", "REDIRECT_TO_URL", "REDIRECT_PREFIX"]), default=None)
@click.option("--redirect-pool", default=None)
@click.option("--redirect-url", default=None)
@click.option("--redirect-prefix", default=None)
@click.option("--redirect-http-code", type=int, default=None)
@click.option("--position", type=int, default=None)
@click.option("--enable/--disable", "enabled", default=None)
@click.pass_context
def l7policy_update(ctx, policy_ref, name, action, redirect_pool, redirect_url, redirect_prefix, redirect_http_code, position, enabled):
    given = {"name": name, "action": action, "redirect_pool_id": redirect_pool and _pool(ctx, redirect_pool), "redirect_url": redirect_url,
             "redirect_prefix": redirect_prefix, "redirect_http_code": redirect_http_code, "position": position,
             "admin_state_up": enabled}
    data = _call(ctx, "put", f"/l7policies/{policy_ref}",
                json={k: v for k, v in given.items() if v is not None})
    _output(data, ctx.obj["fmt"])


@lb_l7policy.command("delete")
@click.argument("policy_ref")
@click.pass_context
def l7policy_delete(ctx, policy_ref):
    _call(ctx, "delete", f"/l7policies/{policy_ref}")
    click.echo(f"✓ L7 policy {policy_ref} deleted")


# ── L7 Rules ─────────────────────────────────────────────────────────────────
@load_balancer.group("l7rule")
def lb_l7rule():
    """Manage L7 rules"""


@lb_l7rule.command("create")
@click.argument("policy_ref")
@click.option("--type", "type_", type=click.Choice(["PATH", "HOST_NAME", "FILE_TYPE", "HEADER", "COOKIE", "SSL_CONN_HAS_CERT", "SSL_VERIFY_RESULT", "SSL_DN_FIELD"]), required=True, help="Match type")
@click.option("--compare-type", type=click.Choice(["STARTS_WITH", "ENDS_WITH", "EQUAL_TO", "CONTAINS", "REGEX"]), default="STARTS_WITH", help="Comparison type")
@click.option("--value", required=True, help="Match value")
@click.option("--key", default=None, help="Header / cookie name, or the DN field such as CN (HEADER, COOKIE, SSL_DN_FIELD only)")
@click.option("--invert", is_flag=True, help="Match when the condition is false")
@click.option("--disable", is_flag=True, help="Create with admin_state_up=false")
@click.pass_context
def l7rule_create(ctx, policy_ref, type_, compare_type, value, key, invert, disable):
    payload = {"type": type_, "compare_type": compare_type, "value": value, "invert": invert, "admin_state_up": not disable}
    if key:
        payload["key"] = key
    data = _call(ctx, "post", f"/l7policies/{policy_ref}/rules", json=payload)
    _output(data, ctx.obj["fmt"])


@lb_l7rule.command("list")
@click.argument("policy_ref")
@click.pass_context
def l7rule_list(ctx, policy_ref):
    data = _call(ctx, "get", f"/l7policies/{policy_ref}/rules")
    _output(data.get("rules", data.get("items", data)), ctx.obj["fmt"], ["id", "type", "compare_type", "key", "value", "invert", "admin_state_up"])

@lb_l7rule.command("show")
@click.argument("policy_ref")
@click.argument("rule_ref")
@click.pass_context
def l7rule_show(ctx, policy_ref, rule_ref):
    _output(_call(ctx, "get", f"/l7policies/{policy_ref}/rules/{rule_ref}"), ctx.obj["fmt"])

@lb_l7rule.command("update")
@click.argument("policy_ref")
@click.argument("rule_ref")
@click.option("--type", "type_", type=click.Choice(["PATH", "HOST_NAME", "FILE_TYPE", "HEADER", "COOKIE", "SSL_CONN_HAS_CERT", "SSL_VERIFY_RESULT", "SSL_DN_FIELD"]), default=None)
@click.option("--compare-type", type=click.Choice(["STARTS_WITH", "ENDS_WITH", "EQUAL_TO", "CONTAINS", "REGEX"]), default=None)
@click.option("--value", default=None)
@click.option("--key", default=None)
@click.option("--invert/--no-invert", default=None)
@click.option("--enable/--disable", "enabled", default=None)
@click.pass_context
def l7rule_update(ctx, policy_ref, rule_ref, type_, compare_type, value, key, invert, enabled):
    given = {"type": type_, "compare_type": compare_type, "value": value, "key": key, "invert": invert, "admin_state_up": enabled}
    data = _call(ctx, "put", f"/l7policies/{policy_ref}/rules/{rule_ref}",
                json={k: v for k, v in given.items() if v is not None})
    _output(data, ctx.obj["fmt"])


@lb_l7rule.command("delete")
@click.argument("policy_ref")
@click.argument("rule_ref")
@click.pass_context
def l7rule_delete(ctx, policy_ref, rule_ref):
    _call(ctx, "delete", f"/l7policies/{policy_ref}/rules/{rule_ref}")
    click.echo(f"✓ L7 rule {rule_ref} deleted")
