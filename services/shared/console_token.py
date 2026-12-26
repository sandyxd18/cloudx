"""Signed, short-lived tokens that let a browser open one server's VNC console through the websockify on its compute node.

compute-api mints the token (issue_token); the compute node's websockify plugin checks it (verify_token) and learns the
loopback VNC port. The key is derived from the shared AUTH_SECRET_KEY, so a console token (which lives in a plain-http
URL and has no jti to revoke) is not accepted as a login token by any API, and a login token is not accepted here.
"""
import hashlib
import hmac
import os
import time

from jose import JWTError, jwt

ALGORITHM = "HS256"
TOKEN_TYPE = "console"
EXEC_TYPE = "container-exec"   # one command in a container; container-api makes these and takes them back once


KEY_PURPOSE = b"cloudx-console-token-v1"


def _secret() -> str:
    """The signing key, derived from AUTH_SECRET_KEY; a missing or blank one must fail closed, since a token signed with
    "" would verify against it."""
    secret = os.environ.get("AUTH_SECRET_KEY")
    if not secret:
        raise ValueError("AUTH_SECRET_KEY is not set")
    return hmac.new(secret.encode(), KEY_PURPOSE, hashlib.sha256).hexdigest()


def issue_token(server_id: str, host: str, vnc_port: int, ttl: int = 300, domain: str | None = None,
                proxy: str | None = None) -> str:
    """`domain` is the libvirt domain name that owns `vnc_port`; the node's proxy refuses a token without it, so
    compute-api always passes it. `proxy` is the base address of that node's noVNC proxy (`https://comp01:6080`): a central
    console proxy (the dashboard) reads it to know where to forward to, so it is only set when the link goes through one."""
    claims = {"typ": TOKEN_TYPE, "sid": server_id, "host": host, "port": vnc_port, "exp": int(time.time()) + ttl}
    if domain:
        claims["dom"] = domain
    if proxy:
        claims["px"] = proxy
    return jwt.encode(claims, _secret(), algorithm=ALGORITHM)


def issue_exec_token(session_id: str, proxy: str, ttl: int) -> str:
    """For the session `session_id` of container-api, on the node whose address is `proxy`."""
    return jwt.encode({"typ": EXEC_TYPE, "jti": session_id, "px": proxy, "exp": int(time.time()) + ttl}, _secret(), algorithm=ALGORITHM)


def decode(token: str, typ: str = TOKEN_TYPE) -> dict:
    """The claims of a genuine, unexpired token of that type whatever node it is for; ValueError otherwise. For a central
    proxy, which forwards the token to the node that does the real check (`verify_claims`)."""
    try:
        claims = jwt.decode(token, _secret(), algorithms=[ALGORITHM], options={"require_exp": True})
    except JWTError as e:
        raise ValueError(f"invalid console token: {e}") from e
    if claims.get("typ") != typ:
        raise ValueError("not a console token")
    return claims


def verify_claims(token: str, host: str) -> dict:
    """Return the claims of a console token for `host` (at least `port`; `dom` when it names a libvirt domain);
    ValueError if it is forged, expired or meant for anything else."""
    claims = decode(token)
    if claims.get("host") != host:
        raise ValueError("console token is for another host")
    port = claims.get("port")
    if not isinstance(port, int) or isinstance(port, bool):
        raise ValueError("console token has no port")
    return claims


def verify_token(token: str, host: str) -> int:
    """Return the VNC port the token grants on `host`; ValueError if it is forged, expired or meant for anything else."""
    return verify_claims(token, host)["port"]
