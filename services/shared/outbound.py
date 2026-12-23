"""HTTP requests to addresses that users give: webhooks, images to import.

A controller reaches much that users must not (the internal APIs, the database, the metadata address of the machine), so such a
request only goes to public addresses, and to the networks in OUTBOUND_ALLOWED_NETWORKS (CIDRs, separated by commas or spaces).
The address is looked up and checked once, and the connection goes to that address: a DNS that answers something else a moment
later changes nothing. A redirect is checked the same way, and only followed when the caller asks for it. Proxies from the
environment are not used. `deadline` limits the request as a whole, `timeout` one wait for the other side.

    with outbound.send("POST", url, json=body, timeout=10, deadline=20) as r:
        r.status_code, r.iter_content(65536)
"""
from __future__ import annotations

import functools
import http.client
import ipaddress
import logging
import os
import socket
import ssl
import threading
from urllib.parse import urljoin, urlsplit

import requests

log = logging.getLogger("cloudx.outbound")

REDIRECTS = (301, 302, 303, 307, 308)
NAT64 = ipaddress.ip_network("64:ff9b::/96")


class Refused(OSError):
    """The request is not made: the URL is wrong, or it leads to an address that is not public."""


@functools.lru_cache(maxsize=8)
def _networks(text: str) -> tuple:
    found = []
    for item in text.replace(",", " ").split():
        try:
            found.append(ipaddress.ip_network(item, strict=False))
        except ValueError:
            log.error("OUTBOUND_ALLOWED_NETWORKS: %r is not a network, ignored", item)
    return tuple(found)


def _inner(ip):
    """The IPv4 address that an IPv6 address stands for, if any."""
    if ip.version == 4:
        return ip
    if ip in NAT64 or (int(ip) >> 32 == 0 and int(ip) > 1):   # ::a.b.c.d, but not :: and ::1
        return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return ip.ipv4_mapped or ip.sixtofour or ip


def allowed(address: str) -> bool:
    ip = _inner(ipaddress.ip_address(address.split("%")[0]))
    if any(ip in net for net in _networks(os.getenv("OUTBOUND_ALLOWED_NETWORKS", ""))):
        return True
    return ip.is_global and not (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved
                                 or ip.is_unspecified or getattr(ip, "is_site_local", False))


def addresses(host: str, port: int, allow_private: bool = False) -> list[str]:
    """The addresses of `host`. Refused when one of them is not allowed, or when there is none."""
    try:
        found = list(dict.fromkeys(info[4][0] for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)))
    except (OSError, UnicodeError):
        found = []
    if not found:
        raise Refused("URL host cannot be resolved")
    if not allow_private and not all(allowed(ip) for ip in found):
        raise Refused("URL host resolves to a non-public address")
    return found


class _Deadline:
    """Ends the connection when the time is over, whatever it is doing (a handshake, the headers, the body)."""

    def __init__(self, seconds: float | None):
        self.over, self._sock = False, None
        self._lock = threading.Lock()
        self._timer = threading.Timer(seconds, self._end) if seconds else None
        if self._timer:
            self._timer.daemon = True
            self._timer.start()

    def watch(self, sock: socket.socket) -> None:
        with self._lock:
            self._forget()
            self._sock = sock.dup()   # TLS takes the socket over; the copy still ends the same connection
        if self.over:
            self._end()

    def _end(self) -> None:
        with self._lock:
            self.over = True
            if self._sock:
                try:
                    self._sock.shutdown(socket.SHUT_RDWR)
                except OSError:   # closed by the other side already
                    pass

    def _forget(self) -> None:
        if self._sock:
            self._sock.close()
            self._sock = None

    def cancel(self) -> None:
        if self._timer:
            self._timer.cancel()
        with self._lock:
            self._forget()

    def check(self) -> None:
        if self.over:
            raise TimeoutError("the request took too long")


class Answer:
    """The part of requests.Response the callers use. Close it, or use it with `with`."""

    def __init__(self, conn: http.client.HTTPConnection, raw: http.client.HTTPResponse, deadline: _Deadline):
        self._conn, self._raw, self._deadline = conn, raw, deadline
        self.status_code, self.headers = raw.status, raw.headers

    def iter_content(self, chunk_size: int):
        left = self._raw.length   # None when the answer does not say how long it is
        while True:
            try:
                chunk = self._raw.read(chunk_size)
            except (OSError, http.client.HTTPException) as exc:
                self._deadline.check()
                raise OSError(f"the answer ended early: {type(exc).__name__}") from exc
            self._deadline.check()
            if not chunk:
                if left:
                    raise OSError("the answer ended early")
                return
            if left is not None:
                left -= len(chunk)
            yield chunk

    def close(self) -> None:
        self._deadline.cancel()
        self._raw.close()
        self._conn.close()

    def __enter__(self) -> Answer:
        return self

    def __exit__(self, *exc) -> None:
        self.close()


def _connect(found: list[str], deadline: _Deadline):
    def create_connection(address, timeout, source_address=None):
        error = None
        for ip in found:
            deadline.check()
            try:
                sock = socket.create_connection((ip, address[1]), timeout)
            except OSError as exc:
                error = exc
                continue
            deadline.watch(sock)
            return sock
        raise error
    return create_connection


def _once(method: str, url: str, headers: dict | None, json, data: bytes | None, timeout: float, deadline: _Deadline, allow_private: bool) -> Answer:
    try:
        ready = requests.Request(method, url, headers=headers, json=json, data=data).prepare()   # quotes the path, takes a login out of the URL
        parts = urlsplit(ready.url)
        host, port = parts.hostname, parts.port or (443 if parts.scheme == "https" else 80)
    except (requests.RequestException, ValueError) as exc:
        raise Refused(f"not a valid URL: {exc}") from None
    if parts.scheme not in ("http", "https") or not host:
        raise Refused("the URL must be http:// or https://")
    found = addresses(host, port, allow_private)
    if parts.scheme == "https":
        conn = http.client.HTTPSConnection(host, port, timeout=timeout, context=ssl.create_default_context())
    else:
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
    conn._create_connection = _connect(found, deadline)   # the name stays, for TLS and the Host header
    try:
        conn.request(method, parts.path + (f"?{parts.query}" if parts.query else ""), body=ready.body, headers=dict(ready.headers))
        return Answer(conn, conn.getresponse(), deadline)
    except (OSError, http.client.HTTPException) as exc:
        conn.close()
        deadline.check()
        if isinstance(exc, http.client.HTTPException) and not isinstance(exc, OSError):
            raise OSError(f"not an HTTP answer: {type(exc).__name__}") from exc
        raise


def send(method: str, url: str, *, headers: dict | None = None, json=None, data: bytes | None = None, timeout: float = 10,
         deadline: float | None = None, redirects: int = 0, allow_private: bool = False) -> Answer:
    """Make the request. Refused (an OSError) when it may not be made, TimeoutError, or another OSError when it fails.

    `json` is written as JSON, `data` is sent as it is (for a body that is signed).
    `redirects`: how many redirects are followed, for GET; with 0 a redirect is an answer like any other."""
    if redirects and method != "GET":
        raise ValueError("redirects are followed for GET only")
    until, left = _Deadline(deadline), redirects
    try:
        while True:
            answer = _once(method, url, headers, json, data, timeout, until, allow_private)
            where = answer.headers.get("Location")
            if not redirects or answer.status_code not in REDIRECTS or not where:
                return answer
            answer._raw.close()
            answer._conn.close()
            if not left:
                raise Refused("too many redirects")
            left -= 1
            url, headers = urljoin(url, where), None
    except BaseException:
        until.cancel()
        raise
