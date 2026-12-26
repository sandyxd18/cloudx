"""
cloudx Dashboard — FastAPI reverse proxy + React static files server.

All /api/* requests are proxied to the appropriate backend service.
Auth token is passed through from the client's Authorization header.
WebSocket /ws/events passes live status events from RabbitMQ on to the logged-in users of their project.
"""
from shared.config import load_service_config
load_service_config("dashboard")

import asyncio
import datetime
import fcntl
import hmac
import json
import logging
import os
import pty
import re
import shutil
import struct
import termios
import threading
import uuid
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit


import httpx
import websockets
from fastapi import FastAPI, Request, Response, WebSocket, WebSocketDisconnect, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from pymemcache.client.base import PooledClient as MemcacheClient

# Import shared RPC EventConsumer
from shared import catalog, console_token, domain
from shared.refs import path_ref
from shared.rpc import EventConsumer
from shared.cors import cors_origins

log = logging.getLogger("dashboard")

AUTH_API_URL       = os.getenv("AUTH_API_URL",       "http://auth-api:8000").rstrip("/")
RABBITMQ_URL       = os.getenv("RABBITMQ_URL",       "amqp://cloudx:cloudx@127.0.0.1:5672/")
MEMCACHED_URL      = os.getenv("MEMCACHED_URL",      "memcached:11211")
SESSION_COOKIE_NAME = "cloudx_session"

# Route prefix → catalog service name (None = auth, which is always read from AUTH_API_URL)
_ROUTES: list[tuple[str, str | None]] = [
    ("/api/auth",          None),
    ("/api/compute",       "compute"),
    ("/api/networking",    "network"),
    ("/api/image",         "image"),
    ("/api/block-store",   "volume"),
    ("/api/placement",     "placement"),
    ("/api/object-store",  "object-store"),
    ("/api/load-balancer", "load-balancer"),
    ("/api/dns",           "dns"),
    ("/api/file-store",    "file-store"),
    ("/api/container",     "container"),
    ("/api/messaging",     "messaging"),
    ("/api/reservation",   "reservation"),
    ("/api/database",      "database"),
    ("/api/ha",            "ha"),
    ("/api/telemetry",     "telemetry"),
    ("/api/billing",       "billing"),
    ("/api/event",         "event"),
    ("/api/orchestration", "orchestration"),
    ("/api/key-manager",   "key-manager"),
    ("/api/k8s-engine",    "k8s-engine"),
]


def _backend_url(service: str | None) -> str:
    return AUTH_API_URL if service is None else catalog.url(service).rstrip("/")

STATIC_DIR = Path(__file__).parent / "static"

app = FastAPI(title="cloudx dashboard", version="1.0.0", docs_url=None, redoc_url=None)

app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins(),
    allow_methods=["*"],
    allow_headers=["*"],
    allow_credentials=True,
)


class StoredContentHeaders:
    """What the backends send through this origin is data, some of it uploaded by users with a content type of their choice. A page
    among it is shown without scripts and in an origin of its own, so it cannot use the login of whoever opens it."""
    HEADERS = {b"content-security-policy": b"sandbox", b"x-content-type-options": b"nosniff"}

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not scope["path"].startswith(("/api/", "/storage/")):
            return await self.app(scope, receive, send)

        async def with_headers(message):
            if message["type"] == "http.response.start":
                kept = [(k, v) for k, v in message.get("headers", []) if k.lower() not in self.HEADERS]
                message = {**message, "headers": [*kept, *self.HEADERS.items()]}
            await send(message)

        await self.app(scope, receive, with_headers)


app.add_middleware(StoredContentHeaders)

_http_client: httpx.AsyncClient | None = None
GATEWAY_TIMEOUT = httpx.Timeout(60.0, read=300.0)   # compute-api makes several servers one after another before it answers
_memcached: MemcacheClient | None = None

# ── WebSocket live events ─────────────────────────────────────────────────────

FEED_RECHECK = 60   # seconds between two looks at the login of a browser that follows the feed
_ws_clients: dict[WebSocket, list[str] | None] = {}   # browser -> the projects it may see, None = all
_event_consumer: EventConsumer | None = None
_event_loop: asyncio.AbstractEventLoop | None = None


def _on_amqp_event(msg: dict) -> None:
    """Called from EventConsumer background thread when an event arrives."""
    if not _ws_clients or not _event_loop:
        return
    # Schedule broadcast on the main asyncio loop
    asyncio.run_coroutine_threadsafe(_broadcast(msg), _event_loop)


async def _broadcast(msg: dict) -> None:
    """Send an event to the browsers that may see its project. One without a project is for those that see all."""
    payload = msg.get("payload")
    project = payload.get("project_id") if isinstance(payload, dict) else None
    text = json.dumps(msg)
    for ws, projects in list(_ws_clients.items()):
        if projects is not None and (not project or project not in projects):
            continue
        try:
            await ws.send_text(text)
        except Exception:  # best-effort: a failed send marks the client as dead
            _ws_clients.pop(ws, None)


def _foreign_page(ws: WebSocket) -> bool:
    """Whether a page of another site opened this WebSocket: the browser sends the user's cookie along, CORS does not apply.

    Names are compared without the port, as cookies are; a proxy in front that changes the name needs CORS_ORIGINS.
    """
    origin = ws.headers.get("origin")
    if not origin or origin.rstrip("/") in cors_origins():   # no Origin: not a browser
        return False
    try:
        return urlsplit(origin).hostname != urlsplit(f"//{ws.headers.get('host', '')}").hostname
    except ValueError:
        return True


async def _session_data(session_id: str | None) -> dict:
    """A dashboard session as it is in memcached now, not the copy that this process may still hold after a logout."""
    raw = await asyncio.to_thread(_memcached.get, f"session:{session_id}") if session_id and _memcached else None
    return json.loads(raw) if raw else {}


async def _session_claims(session_id: str | None) -> dict:
    """The claims of the login behind a dashboard session, as auth-api sees it now. PermissionError: there is none, or no longer."""
    token = (await _session_data(session_id)).get("token")
    if not token:
        raise PermissionError("no session")
    answer = await _http_client.get(f"{AUTH_API_URL}/auth/tokens/validate", headers={"authorization": f"Bearer {token}"})
    if answer.status_code in (401, 403):
        raise PermissionError("the token is not valid")
    if answer.status_code != 200:
        raise OSError(f"auth-api answered {answer.status_code}")
    claims = answer.json()
    if claims.get("mfa_enrolment"):
        raise PermissionError("the login is not complete")
    return claims


async def _feed_projects(ws: WebSocket) -> list[str] | None:
    """The projects this browser's login may see now (None = all)."""
    claims = await _session_claims(ws.cookies.get(SESSION_COOKIE_NAME))
    return await asyncio.to_thread(domain.visible_projects, claims)   # may ask auth-api for the projects of a domain


@app.websocket("/ws/events")
async def ws_events(ws: WebSocket):
    """What happens in the projects of the user. 4401: log in first; 1013: try again later."""
    await ws.accept()
    if _foreign_page(ws):
        return await ws.close(code=4403)
    try:
        while True:
            _ws_clients[ws] = await _feed_projects(ws)
            try:
                async with asyncio.timeout(FEED_RECHECK):
                    while True:
                        await ws.receive_text()   # the browser has nothing to say; this notices that it is gone
            except TimeoutError:
                pass
    except WebSocketDisconnect:
        pass
    except PermissionError:
        await ws.close(code=4401)
    except Exception as exc:
        log.warning("live feed closed, the login cannot be checked: %s", exc)
        await ws.close(code=1013)
    finally:
        _ws_clients.pop(ws, None)


# ── XShell and XIDE: who may ──────────────────────────────────────────────────
# Both give a shell on this machine (docs/dashboard-shells.md), so the operator has to turn them on, and they are for system
# admins only.

def _enabled(setting: str) -> bool:
    return os.getenv(setting, "").strip().lower() == "true"


async def _shell_user(setting: str, session_id: str | None) -> dict:
    """The claims of a system admin who may use what `setting` turns on; HTTPException for everyone else."""
    if not _enabled(setting):
        raise HTTPException(status_code=404, detail=f"not enabled on this cloud ({setting.lower()})")
    try:
        claims = await _session_claims(session_id)
    except PermissionError:
        raise HTTPException(status_code=401, detail="Not authenticated") from None
    except Exception as exc:
        log.warning("the login cannot be checked: %s", exc)
        raise HTTPException(status_code=502, detail="auth-api unreachable") from None
    if claims.get("role") != "admin" or claims.get("scope_type") == "domain":
        raise HTTPException(status_code=403, detail="for system admins only")
    return claims


async def _shell_user_ws(setting: str, ws: WebSocket) -> dict | None:
    """The same for a WebSocket: None after closing it. 4401: log in first; 4403: not for this user or page; 1013: try later."""
    if _foreign_page(ws):
        code = 4403
    else:
        try:
            return await _shell_user(setting, ws.cookies.get(SESSION_COOKIE_NAME))
        except HTTPException as exc:
            code = {401: 4401, 502: 1013}.get(exc.status_code, 4403)
    await ws.accept()
    await ws.close(code=code)
    return None


async def _until_refused(setting: str, session_id: str | None) -> int:
    """Looks at the login again and again; the close code once it is gone. An outage of auth-api does not end a shell."""
    while True:
        await asyncio.sleep(FEED_RECHECK)
        try:
            await _shell_user(setting, session_id)
        except HTTPException as exc:
            if exc.status_code < 500:
                return 4401 if exc.status_code == 401 else 4403


async def _while_allowed(setting: str, ws: WebSocket, *work) -> None:
    """Runs `work` until one of it is done or the login is gone; the latter closes the WebSocket."""
    watch = asyncio.create_task(_until_refused(setting, ws.cookies.get(SESSION_COOKIE_NAME)))
    tasks = [watch, *(asyncio.create_task(w) for w in work)]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        if watch.done():
            await ws.close(code=watch.result())
    finally:
        for t in tasks:
            t.cancel()


# ── XShell: WebSocket → PTY gateway ────────────────────────────────────────────
# Spawns bash with the `cloudx` CLI pre-configured for the session's user and project, and pipes terminal bytes over the
# WebSocket. Pure stdlib (pty/termios/fcntl), no extra dependencies.

# What bash gets from the environment of this process. The rest holds the keys of the cloud (cloudx.conf).
SHELL_ENV = ("PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "LC_ALL", "TZ", "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE")


def _set_winsize(master_fd: int, cols: int, rows: int) -> None:
    try:
        fcntl.ioctl(master_fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
    except (OSError, struct.error):  # closed fd, or a size outside 0..65535 sent by the browser
        pass


@app.websocket("/ws/xshell")
async def ws_xshell(ws: WebSocket):
    """XShell terminal: bash on this controller, for system admins, when xshell_enabled = true."""
    claims = await _shell_user_ws("XSHELL_ENABLED", ws)
    if claims is None:
        return
    session = await _session_data(ws.cookies.get(SESSION_COOKIE_NAME))
    await ws.accept()
    user = session.get("user") or {}
    project = session.get("project") or {}
    token = session.get("token") or ""

    username = user.get("username", "user")
    who = f"{claims.get('username')} ({claims.get('sub')}) from {ws.client.host if ws.client else '?'}"
    project_name = project.get("name") or user.get("project_id", "")
    env_map = {
        "CLOUDX_AUTH_URL":       AUTH_API_URL,   # the CLI finds the other services through the catalog
        "CLOUDX_TOKEN":          token,
        "CLOUDX_USER":           username,
        "CLOUDX_PROJECT":        project_name,
        "PS1":                   r"\u@cloudx-xshell:\[\e[32m\]\w\[\e[0m\]\$ ",
        "TERM":                  "xterm-256color",
    }

    # Allocate PTY pair.  We keep master in the server, pass slave_fd to the
    # child.  Using asyncio.subprocess (instead of pty.fork) keeps Uvicorn's
    # event loop healthy on Linux: no locks inherited from the parent process.
    master_fd, slave_fd = pty.openpty()
    os.set_blocking(master_fd, False)

    env = {k: os.environ[k] for k in SHELL_ENV if k in os.environ}
    env.update(env_map)
    env["HOME"] = os.getenv("HOME", "/root")

    try:
        proc = await asyncio.create_subprocess_exec(
            "bash", "-i",
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            env=env,
            cwd=env["HOME"],
            preexec_fn=lambda: os.login_tty(slave_fd),
        )
    except Exception as exc:
        log.exception("XShell: failed to spawn bash")
        await ws.send_text(f"\r\n✗ Failed to spawn shell: {exc}\r\n")
        try:
            os.close(master_fd)
            os.close(slave_fd)
        except OSError:
            pass
        await ws.close(code=4500)
        return
    finally:
        # Slave is owned by the child now; close our copy.
        try:
            os.close(slave_fd)
        except OSError:
            pass

    loop = asyncio.get_event_loop()

    def _on_master_ready():
        try:
            data = os.read(master_fd, 4096)
            if data:
                asyncio.create_task(ws.send_bytes(data))
            else:
                loop.remove_reader(master_fd)
        except BlockingIOError:
            pass
        except OSError:
            try:
                loop.remove_reader(master_fd)
            except Exception:  # best-effort: reader already removed
                pass

    try:
        loop.add_reader(master_fd, _on_master_ready)
    except Exception:  # best-effort: event loop without reader support; the shell just stays unread
        pass

    banner = (
        f"\r\n  Welcome to XShell (CloudX cloud shell)\r\n"
        f"  Authenticated as '{username}' (Project: {project_name})\r\n"
        f"  `cloudx` CLI is ready — try `cloudx server list`.\r\n"
        f"  Ctrl+D to exit.\r\n\r\n"
    )
    await ws.send_text(banner)
    log.warning("XShell opened by %s", who)

    async def _keys():
        while True:
            try:
                msg = await ws.receive_text()
            except WebSocketDisconnect:
                break
            # Handle resize control messages (JSON {"type":"resize",cols,rows}).
            if msg.startswith("{") and '"type"' in msg:
                try:
                    ctl = json.loads(msg)
                    if ctl.get("type") == "resize":
                        _set_winsize(master_fd, int(ctl.get("cols", 80)), int(ctl.get("rows", 24)))
                except (ValueError, TypeError, AttributeError):  # not a control message
                    pass
                continue
            try:
                os.write(master_fd, msg.encode())
            except OSError:
                break

    try:
        await _while_allowed("XSHELL_ENABLED", ws, _keys())
    finally:
        try:
            loop.remove_reader(master_fd)
        except Exception:  # best-effort: reader already removed
            pass
        try:
            os.close(master_fd)
        except OSError:
            pass
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=2.0)
        except asyncio.TimeoutError:
            pass
        log.warning("XShell of %s ended", who)


# ── Lifecycle ─────────────────────────────────────────────────────────────────

@app.on_event("startup")
async def startup():
    global _http_client, _event_consumer, _event_loop, _memcached
    _http_client = httpx.AsyncClient(timeout=60.0, follow_redirects=True,
                                     limits=httpx.Limits(max_connections=None, max_keepalive_connections=50))   # a long download is one connection
    _event_loop = asyncio.get_event_loop()

    host, port = MEMCACHED_URL.split(":") if ":" in MEMCACHED_URL else (MEMCACHED_URL, 11211)
    _memcached = MemcacheClient((host, int(port)), max_pool_size=25, timeout=2.0, connect_timeout=2.0, ignore_exc=True)
    try:
        _memcached.version()
        log.info("Memcached connected at %s", MEMCACHED_URL)
    except Exception as exc:
        log.warning("Could not connect to Memcached at %s: %s", MEMCACHED_URL, exc)

    # Start AMQP event consumer in background thread
    if EventConsumer:
        try:
            _event_consumer = EventConsumer(_on_amqp_event, RABBITMQ_URL)
            _event_consumer.start()
            log.info("AMQP event consumer started")
        except Exception as exc:
            log.warning("Could not start AMQP event consumer: %s", exc)


@app.on_event("shutdown")
async def shutdown():
    if _http_client:
        await _http_client.aclose()
    if _event_consumer:
        _event_consumer.stop()
    if _memcached:
        _memcached.close()

# ── Session Endpoints & Storage ───────────────────────────────────────────────

_local_sessions: dict[str, dict] = {}
_session_lock = threading.Lock()


def _save_session(session_id: str, session_data: dict) -> None:
    with _session_lock:
        _local_sessions[session_id] = session_data
    if _memcached:
        try:
            _memcached.set(f"session:{session_id}", json.dumps(session_data).encode("utf-8"), expire=86400)
        except Exception as exc:
            log.warning("Memcached set failed: %s", exc)


def _get_session(session_id: str) -> dict | None:
    if not session_id:
        return None
    with _session_lock:
        local = _local_sessions.get(session_id)
        if local:
            return local

    if _memcached:
        try:
            raw = _memcached.get(f"session:{session_id}")
            if raw:
                data = json.loads(raw.decode("utf-8"))
                with _session_lock:
                    _local_sessions[session_id] = data
                return data
        except Exception as exc:
            log.warning("Memcached get failed: %s", exc)

    with _session_lock:
        return _local_sessions.get(session_id)


def _delete_session(session_id: str) -> None:
    if not session_id:
        return
    with _session_lock:
        _local_sessions.pop(session_id, None)
    if _memcached:
        try:
            _memcached.delete(f"session:{session_id}")
        except Exception as exc:
            log.warning("Memcached delete failed: %s", exc)


class LoginRequest(BaseModel):
    username: str
    password: str
    project: str | None = None
    totp: str | None = None   # second factor of a user with MFA (a TOTP code or a recovery code)


@app.post("/api/auth/session/login")
async def session_login(payload: LoginRequest, response: Response):
    """Authenticate with auth-api, store token in session store, return HTTPOnly cookie."""
    auth_payload = {"username": payload.username, "password": payload.password}
    if payload.project:
        auth_payload["project"] = payload.project
    if payload.totp:
        auth_payload["totp"] = payload.totp
    try:
        resp = await _http_client.post(
            f"{AUTH_API_URL}/auth/tokens",
            json=auth_payload,
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"auth-api unreachable: {exc}")
    
    if resp.status_code >= 400:
        detail = resp.json().get("detail", "Login failed")
        if detail == "mfa_required":   # the page asks for the second factor: say which ones the user has
            methods = (getattr(resp, "headers", {}) or {}).get("X-Cloudx-MFA-Methods", "") or "totp"
            return JSONResponse(status_code=401, content={"detail": detail, "methods": [m for m in methods.split(",") if m]})
        raise HTTPException(status_code=resp.status_code, detail=detail)
    return _open_session(resp.json(), response)


def _open_session(data: dict, response: Response) -> dict:
    """A session for the token auth-api gave (password login or security key), as an HTTPOnly cookie."""
    token = data.get("token")
    if not token:
        raise HTTPException(status_code=500, detail="No token returned from auth-api")
    enrolment = bool(data.get("mfa_enrolment_required"))   # mfa_required and no second factor yet: setup only
    session_id = str(uuid.uuid4())
    _save_session(session_id, {"token": token, "user": data.get("user"), "project": data.get("project"),
                               "mfa_enrolment": enrolment})
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=session_id,
        httponly=True,
        max_age=int(data.get("expires_in") or 86400),
        path="/",
        samesite="lax",
    )
    out = {"message": "ok", "token": token, "user": data.get("user"), "project": data.get("project")}
    if enrolment:
        out["mfa_enrolment_required"] = True
    return out


# ── SSO: the browser goes to the provider and comes back here with a code (OpenID Connect), or the provider POSTs
# its answer to the ACS, auth-api checks it and the browser goes on to the callback with a one-time code (SAML) ──
SSO_STATE_COOKIE = "cloudx_sso_state"
SSO_CALLBACK_PATH = "/api/auth/session/sso/callback"
SSO_ACS_PATH = "/api/auth/session/sso/saml/acs"


def _public_base(request: Request) -> str:
    """The dashboard's own address as the browser sees it: DASHBOARD_PUBLIC_URL, else the request (proxy headers first)."""
    configured = os.getenv("DASHBOARD_PUBLIC_URL", "").strip()
    if configured:
        return configured.rstrip("/")
    proto = request.headers.get("x-forwarded-proto", request.url.scheme).split(",")[0].strip()
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc
    return f"{proto}://{host.split(',')[0].strip()}"


def _login_error(message: str) -> RedirectResponse:
    resp = RedirectResponse(f"/login?{urlencode({'sso_error': message[:300]})}", status_code=302)
    resp.delete_cookie(SSO_STATE_COOKIE, path="/api/auth/session/sso")
    return resp


@app.get("/api/auth/session/sso/{idp}/start")
async def session_sso_start(idp: str, request: Request, project: str | None = None):
    base = _public_base(request)
    body = {"redirect_uri": base + SSO_CALLBACK_PATH, "acs_url": base + SSO_ACS_PATH, **({"project": project} if project else {})}
    try:
        resp = await _http_client.post(f"{AUTH_API_URL}/auth/sso/{quote(idp, safe='')}/authorize", json=body)
    except Exception as exc:
        return _login_error(f"auth-api unreachable: {exc}")
    if resp.status_code >= 400:
        return _login_error(str(resp.json().get("detail", "SSO sign-in failed")))
    data = resp.json()
    out = RedirectResponse(data["authorization_url"], status_code=302)
    # the state also lives in this browser: a code brought back by another browser (login CSRF) is refused
    out.set_cookie(SSO_STATE_COOKIE, data["state"], max_age=600, httponly=True, samesite="lax",
                   path="/api/auth/session/sso", secure=request.url.scheme == "https")
    return out


@app.post(SSO_ACS_PATH)
async def session_sso_saml_acs(request: Request):
    """The SAML provider's answer. It arrives as a cross-site POST, so the state cookie (SameSite=Lax) is not sent
    here; the 303 that follows is a top-level GET, which carries it, and the callback checks it as for OpenID Connect."""
    form = await request.form()
    answer, relay = form.get("SAMLResponse"), form.get("RelayState")
    if not isinstance(answer, str) or not answer or not isinstance(relay, str) or not relay:
        return _login_error("the identity provider's answer is incomplete; try again")
    try:
        resp = await _http_client.post(f"{AUTH_API_URL}/auth/sso/saml/acs",
                                       json={"saml_response": answer, "relay_state": relay, "acs_url": _public_base(request) + SSO_ACS_PATH})
    except Exception as exc:
        return _login_error(f"auth-api unreachable: {exc}")
    if resp.status_code >= 400:
        return _login_error(str(resp.json().get("detail", "SSO sign-in failed")))
    data = resp.json()
    return RedirectResponse(f"{SSO_CALLBACK_PATH}?{urlencode({'state': data['state'], 'code': data['code']})}", status_code=303)


@app.get("/api/auth/session/sso/callback")
async def session_sso_callback(request: Request, state: str = "", code: str = "", error: str = "", error_description: str = ""):
    if error:
        return _login_error(error_description or error)
    expected = request.cookies.get(SSO_STATE_COOKIE, "")
    if not state or not code or not expected or not hmac.compare_digest(expected, state):
        return _login_error("the sign-in did not start in this browser; try again")
    try:
        resp = await _http_client.post(f"{AUTH_API_URL}/auth/sso/callback",
                                       json={"state": state, "code": code, "redirect_uri": _public_base(request) + SSO_CALLBACK_PATH})
    except Exception as exc:
        return _login_error(f"auth-api unreachable: {exc}")
    if resp.status_code >= 400:
        return _login_error(str(resp.json().get("detail", "SSO sign-in failed")))
    out = RedirectResponse("/", status_code=302)
    _open_session(resp.json(), out)
    out.delete_cookie(SSO_STATE_COOKIE, path="/api/auth/session/sso")
    return out


class WebAuthnBeginRequest(BaseModel):
    username: str
    password: str
    project: str | None = None


class WebAuthnFinishRequest(BaseModel):
    challenge_id: str
    credential: dict


async def _auth_post(path: str, body: dict):
    try:
        return await _http_client.post(f"{AUTH_API_URL}{path}", json=body)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"auth-api unreachable: {exc}")


@app.post("/api/auth/session/webauthn/begin")
async def session_webauthn_begin(payload: WebAuthnBeginRequest):
    """Password first; the answer holds the options for navigator.credentials.get(). No session yet."""
    resp = await _auth_post("/auth/tokens/webauthn/begin", payload.model_dump(exclude_none=True))
    if resp.status_code >= 400:
        raise HTTPException(status_code=resp.status_code, detail=resp.json().get("detail", "Sign-in failed"))
    return resp.json()


@app.post("/api/auth/session/webauthn/finish")
async def session_webauthn_finish(payload: WebAuthnFinishRequest, response: Response):
    """The key's answer; auth-api checks it and the session opens like a password login."""
    resp = await _auth_post("/auth/tokens/webauthn/finish", payload.model_dump())
    if resp.status_code >= 400:
        raise HTTPException(status_code=resp.status_code, detail=resp.json().get("detail", "Sign-in failed"))
    return _open_session(resp.json(), response)


class SwitchProjectRequest(BaseModel):
    project_id: str


@app.post("/api/auth/session/switch-project")
async def session_switch_project(payload: SwitchProjectRequest, request: Request, response: Response):
    session_id = request.cookies.get(SESSION_COOKIE_NAME)
    session_data = _get_session(session_id) if session_id else {}
    token = session_data.get("token")
    if not token:
        auth = request.headers.get("authorization", "")
        if auth.lower().startswith("bearer "):
            token = auth.split(" ", 1)[1].strip()
    if not token:
        raise HTTPException(status_code=401, detail="Not authenticated")

    try:
        resp = await _http_client.post(
            f"{AUTH_API_URL}/session/switch-project",
            json={"project_id": payload.project_id},
            headers={"authorization": f"Bearer {token}"},
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"auth-api unreachable: {exc}")

    if resp.status_code >= 400:
        raise HTTPException(status_code=resp.status_code, detail=resp.json().get("detail", "Failed to switch project"))

    data = resp.json()
    new_token = data.get("token")
    if new_token:
        new_session_data = {
            "token": new_token,
            "user": data.get("user") or session_data.get("user"),
            "project": data.get("project") or session_data.get("project"),
        }
        if session_id:
            _save_session(session_id, new_session_data)
        else:
            session_id = str(uuid.uuid4())
            _save_session(session_id, new_session_data)
            response.set_cookie(
                key=SESSION_COOKIE_NAME,
                value=session_id,
                httponly=True,
                max_age=86400,
                path="/",
                samesite="lax",
            )
    return data


@app.post("/api/auth/session/logout")
async def session_logout(request: Request, response: Response):
    session_id = request.cookies.get(SESSION_COOKIE_NAME)
    if session_id:
        _delete_session(session_id)
    response.delete_cookie(SESSION_COOKIE_NAME, path="/")
    return {"message": "ok"}


def _shells_for(role: str | None) -> dict:
    """Which of the two the pages offer; whether the user gets them is decided when they are opened."""
    return {name: role == "admin" and _enabled(f"{name.upper()}_ENABLED") for name in ("xshell", "xide")}


@app.get("/api/auth/session/me")
async def session_me(request: Request):
    session_id = request.cookies.get(SESSION_COOKIE_NAME)
    data = _get_session(session_id) if session_id else None

    # Fallback to Authorization header if cookie is missing (e.g. Incognito mode blocking cookies)
    if not data:
        auth = request.headers.get("authorization")
        if auth and auth.lower().startswith("bearer "):
            token = auth.split(" ", 1)[1].strip()
            try:
                resp = await _http_client.get(
                    f"{AUTH_API_URL}/auth/tokens/validate",
                    headers={"authorization": f"Bearer {token}"}
                )
                if resp.status_code == 200:
                    val = resp.json()
                    return {
                        "username": val.get("username", ""),
                        "user_id": val.get("sub") or val.get("user_id", ""),
                        "role": val.get("role", "member"),
                        "domain_admin": bool(val.get("domain_admin")),
                        "project_id": val.get("project_id", ""),
                        "project_name": val.get("project_name", ""),
                        "mfa_enrolment": bool(val.get("mfa_enrolment")),
                        **_shells_for(val.get("role")),
                    }
            except Exception as exc:
                log.warning("Token validation failed in session_me: %s", exc)

    if not data:
        raise HTTPException(status_code=401, detail="Not authenticated")
    
    # Extract fields cleanly for frontend context
    user = data.get("user") or {}
    project = data.get("project") or {}
    
    return {
        "username": user.get("username", ""),
        "user_id": user.get("id", ""),
        "role": user.get("role", "member"),
        "domain_admin": bool(user.get("is_domain_admin")),
        "project_id": project.get("id") or user.get("project_id", ""),
        "project_name": project.get("name", ""),
        "mfa_enrolment": bool(data.get("mfa_enrolment")),
        **_shells_for(user.get("role")),
    }

# ── XIDE workspace management ─────────────────────────────────────────────────
# Lightweight workspace metadata stored under a JSON file on the shared volume.
# Each workspace is a subdirectory inside the code-server /home/coder tree.

XIDE_ROOT = Path(os.getenv("XIDE_WORKSPACE_ROOT", "/var/lib/xide-workspaces"))
XIDE_META_FILE = XIDE_ROOT / ".cloudx-xide-workspaces.json"


async def _xide_user(request: Request) -> str:
    """The name of the system admin behind the request; HTTPException for everyone else."""
    return (await _shell_user("XIDE_ENABLED", request.cookies.get(SESSION_COOKIE_NAME))).get("username") or ""


def _xide_dir(owner: str, name: str) -> Path | None:
    """The directory of a workspace, or None when the two names lead anywhere else than XIDE_ROOT/<owner>/<name>."""
    if not all(isinstance(n, str) and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9 ._@+-]{0,63}", n) for n in (owner, name)):
        return None
    root = XIDE_ROOT.resolve()
    path = root / owner / name
    return path if path.resolve() == path else None   # a link in the way: code-server can write there


def _xide_load_meta() -> list[dict]:
    _xide_ensure_dir()
    if XIDE_META_FILE.exists():
        try:
            return json.loads(XIDE_META_FILE.read_text())
        except (OSError, ValueError) as exc:
            log.warning("could not read workspace metadata, starting empty: %s", exc)
            return []
    return []


def _xide_save_meta(meta: list[dict]) -> None:
    _xide_ensure_dir()
    XIDE_META_FILE.write_text(json.dumps(meta, indent=2))


def _xide_ensure_dir() -> None:
    XIDE_ROOT.mkdir(parents=True, exist_ok=True)


@app.get("/api/xide/workspaces")
async def xide_list_workspaces(request: Request):
    """The XIDE workspaces of the caller."""
    username = await _xide_user(request)
    all_meta = _xide_load_meta()
    items = [w for w in all_meta if w.get("owner") == username]
    return {"items": items}


@app.post("/api/xide/workspaces")
async def xide_create_workspace(request: Request):
    """Create a new XIDE workspace under /home/coder/<username>/<workspace-name>."""
    username = await _xide_user(request)
    body = await request.json()
    name = (body.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Workspace name is required")
    description = (body.get("description") or "").strip()
    profile = (body.get("profile") or "default").strip()
    auto_stop = (body.get("auto_stop") or "1h").strip()

    ws_dir = _xide_dir(username, name)
    if ws_dir is None:
        raise HTTPException(status_code=400, detail="Workspace name: 1 to 64 letters, digits, spaces and . _ @ + -, not starting with a dot, a dash or a space")

    all_meta = _xide_load_meta()
    if any(w.get("owner") == username and w.get("name") == name for w in all_meta):
        raise HTTPException(status_code=409, detail=f"Workspace '{name}' already exists")

    ws_dir.mkdir(parents=True, exist_ok=True)

    ws_id = str(uuid.uuid4())[:12]
    entry = {
        "id": ws_id,
        "name": name,
        "owner": username,
        "description": description,
        "profile": profile,
        "auto_stop": auto_stop,
        "path": str(ws_dir),
        "created_at": datetime.datetime.utcnow().isoformat() + "Z",
    }

    all_meta.append(entry)
    _xide_save_meta(all_meta)
    return {"workspace": entry}


@app.delete("/api/xide/workspaces/{ws_id}")
async def xide_delete_workspace(ws_id: str, request: Request):
    """Delete an XIDE workspace including its directory on disk."""
    username = await _xide_user(request)
    all_meta = _xide_load_meta()
    entry = next((w for w in all_meta if w.get("id") == ws_id and w.get("owner") == username), None)
    if not entry:
        raise HTTPException(status_code=404, detail="Workspace not found")

    ws_path = _xide_dir(username, entry.get("name"))   # not the stored path: older versions took any
    if ws_path is None:
        log.warning("workspace %s has a directory outside %s, which is left alone", ws_id, XIDE_ROOT)
    else:
        shutil.rmtree(ws_path, ignore_errors=True)

    all_meta = [w for w in all_meta if w.get("id") != ws_id]
    _xide_save_meta(all_meta)
    return {"message": "ok"}


# ── XIDE reverse proxy → code-server container ─────────────────────────────────

XIDE_BACKEND = os.getenv("XIDE_BACKEND_URL", "http://127.0.0.1:8085").rstrip("/")
XIDE_WS_BACKEND = XIDE_BACKEND.replace("http://", "ws://").replace("https://", "wss://")
XIDE_PROXY_PREFIX = "/xide-proxy"


async def _xide_http_proxy(request: Request) -> Response:
    """Forward HTTP requests to code-server, for system admins."""
    await _xide_user(request)

    full_path = request.url.path
    rel_path = full_path[len(XIDE_PROXY_PREFIX):] if full_path.startswith(XIDE_PROXY_PREFIX) else full_path
    if not rel_path.startswith("/"):
        rel_path = f"/{rel_path}"
    qs = str(request.url.query)
    target = f"{XIDE_BACKEND}{rel_path}"
    if qs:
        target = f"{target}?{qs}"

    body = await request.body()

    fwd_headers = {}
    for hdr in ("content-type", "accept", "accept-language",
                "cache-control"):
        val = request.headers.get(hdr)
        if val:
            fwd_headers[hdr] = val

    resp = await _http_client.request(
        method=request.method,
        url=target,
        headers=fwd_headers,
        content=body if body else None,
    )

    return Response(
        content=resp.content,
        status_code=resp.status_code,
        headers={k: v for k, v in resp.headers.items()
                 if k.lower() not in ("transfer-encoding", "content-encoding")},
        media_type=resp.headers.get("content-type"),
    )


@app.api_route(f"{XIDE_PROXY_PREFIX}/{{path:path}}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"])
async def xide_proxy_route(path: str, request: Request):
    """Proxy all XIDE HTTP requests to code-server after session auth check.
    
    Uses request.url.path directly so the full /xide-proxy/... prefix reaches
    the upstream code-server (which expects it via --base-path).
    """
    return await _xide_http_proxy(request)


@app.get(XIDE_PROXY_PREFIX, include_in_schema=False)
@app.get(f"{XIDE_PROXY_PREFIX}/", include_in_schema=False)
async def xide_index_proxy(request: Request):
    """Proxy XIDE index (code-server entrypoint) with auth guard."""
    return await _xide_http_proxy(request)


@app.websocket(f"{XIDE_PROXY_PREFIX}/{{path:path}}")
async def ws_xide_proxy(ws: WebSocket, path: str = ""):
    """WebSocket proxy for code-server's real-time channel.

    Bridges the browser WebSocket through FastAPI → upstream code-server.
    Supports sub-paths (e.g. /socket) and forwards subprotocols + cookies.
    """
    if await _shell_user_ws("XIDE_ENABLED", ws) is None:
        return

    # Accept with the same subprotocol(s) the browser requested
    subprotocols = ws.scope.get("subprotocols", [])
    await ws.accept(subprotocol=subprotocols[0] if subprotocols else None)

    # Build upstream URL preserving sub-path and query string
    upstream_url = f"{XIDE_WS_BACKEND}/{path}"
    if ws.url.query:
        upstream_url = f"{upstream_url}?{ws.url.query}"

    try:
        async with websockets.connect(
            upstream_url,
            subprotocols=subprotocols or None,
        ) as upstream:   # without the cookies: code-server has its own login, and the session of the user is not its business
            async def client_to_upstream():
                try:
                    while True:
                        data = await ws.receive()
                        await upstream.send(data["text"] if data.get("text") is not None else data["bytes"])
                except Exception:  # best-effort: either side closing the websocket ends the proxy
                    pass

            async def upstream_to_client():
                try:
                    async for message in upstream:
                        if isinstance(message, bytes):
                            await ws.send_bytes(message)
                        else:
                            await ws.send_text(message)
                except Exception:  # best-effort: either side closing the websocket ends the proxy
                    pass

            await _while_allowed("XIDE_ENABLED", ws, client_to_upstream(), upstream_to_client())
    except Exception:  # best-effort: either side closing the websocket ends the proxy
        pass


# ── Reverse Proxy ─────────────────────────────────────────────────────────────


def _resolve_backend(path: str) -> tuple[str, str] | None:
    for prefix, service in _ROUTES:
        if path.startswith(prefix):
            rel = path[len(prefix):]
            if not rel.startswith("/"):
                rel = f"/{rel}"
            # Normalize paths for services whose backend routes have service-specific prefixes
            if prefix == "/api/telemetry" and not rel.startswith("/telemetry"):
                rel = f"/telemetry{rel}"
            elif prefix == "/api/billing" and not rel.startswith("/billing"):
                rel = f"/billing{rel}"
            elif prefix == "/api/event" and not rel.startswith("/events"):
                rel = f"/events{rel}"
            elif prefix == "/api/placement" and rel.startswith("/resource-providers"):
                rel = rel.replace("/resource-providers", "/resource_providers", 1)
            return _backend_url(service), rel
    return None


@app.api_route("/api/object-store/{path:path}", methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"])
async def object_store_proxy(path: str, request: Request):
    return await _object_store(request, f"/{_object_key(path)}")


@app.api_route("/api/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"])
async def proxy(path: str, request: Request):
    full_path = f"/api/{path}"
    try:
        resolved = await asyncio.to_thread(_resolve_backend, full_path)  # may fetch the catalog (blocking)
    except catalog.CatalogError as exc:
        return Response(content=f"service catalog error: {exc}", status_code=502)
    if resolved is None:
        return Response(content="unknown api prefix", status_code=404)
    backend_url, backend_path = resolved
    if not backend_path.startswith("/"):
        backend_path = f"/{backend_path}"

    # Forward query string
    qs = str(request.url.query)
    target = f"{backend_url}{backend_path}"
    if qs:
        target = f"{target}?{qs}"

    # Forward relevant headers (auth + content-type)
    fwd_headers = {}
    for hdr in ("x-auth-token", "content-type", "accept", "x-access-key-id", "x-secret-access-key"):
        val = request.headers.get(hdr)
        if val:
            fwd_headers[hdr] = val

    # Inject token from session store if available
    session_id = request.cookies.get(SESSION_COOKIE_NAME)
    if session_id:
        data = _get_session(session_id)
        if data and data.get("token"):
            fwd_headers["authorization"] = f"Bearer {data['token']}"
    
    # Fallback if authorization header was provided directly (e.g. CLI or tests)
    if not fwd_headers.get("authorization") and request.headers.get("authorization"):
        fwd_headers["authorization"] = request.headers.get("authorization")

    body = await request.body()

    resp = await _http_client.request(
        method=request.method,
        url=target,
        headers=fwd_headers,
        content=body if body else None,
        timeout=GATEWAY_TIMEOUT,
    )

    return Response(
        content=resp.content,
        status_code=resp.status_code,
        headers=dict(resp.headers),
        media_type=resp.headers.get("content-type"),
    )


def _object_key(key: str) -> str:
    """An object key quoted for the object-store path; dot segments and backslashes are refused (404)."""
    if "\\" in key or any(segment in (".", "..") for segment in key.split("/")):
        raise HTTPException(status_code=404, detail="object not found")
    return quote(key, safe="/")


OBJECT_HEADERS = {"accept", "content-type", "content-length", "range", "if-match", "if-none-match", "x-copy-from", "x-delete-at", "x-delete-after"}
CREDENTIALS = ("x-auth-token", "authorization", "x-access-key-id", "x-secret-access-key")
HOP_BY_HOP = {"connection", "keep-alive", "transfer-encoding", "te", "trailer", "upgrade", "date", "server"}
OBJECT_TIMEOUT = httpx.Timeout(60.0, read=3600.0)   # a copy of a large object answers when it is done


async def _object_store(request: Request, path: str) -> Response:
    """Pass a request on to object-store and its answer back, both piece by piece: an object can be larger than the memory."""
    try:
        store = await asyncio.to_thread(_backend_url, "object-store")
    except catalog.CatalogError as exc:
        return Response(content=f"storage gateway error: {exc}", status_code=502)
    headers = {k: v for k, v in request.headers.items() if k in OBJECT_HEADERS or k.startswith("x-object-meta-")}
    session = _get_session(session_id) if (session_id := request.cookies.get(SESSION_COOKIE_NAME)) else None
    if session and session.get("token"):
        headers["x-auth-token"] = session["token"]
    else:
        headers |= {k: request.headers[k] for k in CREDENTIALS if k in request.headers}
    has_body = "transfer-encoding" in request.headers or request.headers.get("content-length", "0") != "0"
    try:
        resp = await _http_client.send(_http_client.build_request(
            request.method, f"{store}{path}" + (f"?{request.url.query}" if request.url.query else ""), headers=headers,
            content=request.stream() if has_body else None, timeout=OBJECT_TIMEOUT), stream=True)
    except httpx.HTTPError as exc:
        log.error("object-store: %s", exc)
        return Response(content="storage gateway error: object-store does not answer", status_code=502)

    async def body():
        try:
            async for piece in resp.aiter_raw():
                yield piece
        finally:
            await resp.aclose()

    return StreamingResponse(body(), status_code=resp.status_code, headers={k: v for k, v in resp.headers.items() if k not in HOP_BY_HOP})


@app.api_route("/storage/{bucket_name}", methods=["GET", "HEAD"], include_in_schema=False)
@app.api_route("/storage/{bucket_name}/", methods=["GET", "HEAD"], include_in_schema=False)
async def storage_gateway_list(bucket_name: str, request: Request):
    """List objects in a bucket via the storage gateway."""
    return await _object_store(request, f"/buckets/{path_ref(bucket_name)}/objects")


@app.api_route("/storage/{bucket_name}/{key:path}", methods=["GET", "HEAD"], include_in_schema=False)
async def storage_gateway(bucket_name: str, key: str, request: Request):
    """Path-style gateway for object downloads: /storage/<bucket>/<key>, with the login of the dashboard for a private bucket."""
    return await _object_store(request, f"/buckets/{path_ref(bucket_name)}/objects/{_object_key(key)}")


# ── Console proxy: one address for every server's noVNC console ────────────────
# compute-api signs a console token that names the node's own noVNC proxy (claim `px`). The browser opens
# /console/<token>/vnc.html here; the page, its files and the WebSocket are forwarded to that node, so only the dashboard has
# to be reachable from the browser. The node's proxy checks the token again (node, port, libvirt domain), so this adds a
# route, not a way around its check.

def _console_target(token: str, typ: str = console_token.TOKEN_TYPE) -> str | None:
    """The base address of the node proxy a genuine console token names, or None."""
    try:
        px = console_token.decode(token, typ).get("px")
    except ValueError:
        return None
    return px.rstrip("/") if isinstance(px, str) and px.startswith(("http://", "https://")) else None


@app.get("/console/{token}/{path:path}", include_in_schema=False)
async def console_page(token: str, path: str, request: Request):
    base = _console_target(token)
    if base is None:
        return Response(content="invalid or expired console link", status_code=403)
    if ".." in path.split("/") or "\\" in path:
        return Response(content="bad path", status_code=400)
    target = f"{base}/{path}"
    if request.url.query:
        target = f"{target}?{request.url.query}"
    try:
        resp = await _http_client.get(target, headers={})
    except Exception as exc:
        log.warning("console proxy: %s did not answer: %s", base, exc)
        return Response(content="the console proxy of the server's node did not answer", status_code=502)
    return Response(content=resp.content, status_code=resp.status_code, media_type=resp.headers.get("content-type"),
                    headers={"Cache-Control": "no-store"})


@app.websocket("/console/{token}/websockify")
async def console_websocket(ws: WebSocket, token: str):
    base = _console_target(token)
    if base is None:
        await ws.close(code=4403)
        return
    await ws.accept(subprotocol="binary" if "binary" in ws.scope.get("subprotocols", []) else None)
    await _pipe(ws, f"{base.replace('http', 'ws', 1)}/websockify?token={token}", subprotocols=["binary"])


@app.websocket("/container-exec/{token}")
async def container_exec(ws: WebSocket, token: str):
    """A command in a container: the same way to its node, which has container-api check the token."""
    base = _console_target(token, console_token.EXEC_TYPE)
    if base is None:
        await ws.close(code=4403)
        return
    await ws.accept()
    await _pipe(ws, f"{base.replace('http', 'ws', 1)}/exec/{token}")


async def _pipe(ws: WebSocket, upstream_url: str, **how) -> None:
    """Everything from the browser to the node and back, until one of them ends it. Why the node did, the browser hears."""
    code, reason = 1000, ""
    try:
        async with websockets.connect(upstream_url, max_size=None, **how) as upstream:
            async def to_node():
                while True:
                    msg = await ws.receive()
                    if msg["type"] == "websocket.disconnect":
                        return
                    await upstream.send(msg["bytes"] if msg.get("bytes") is not None else msg.get("text", ""))

            async def to_browser():
                async for data in upstream:
                    if isinstance(data, bytes):
                        await ws.send_bytes(data)
                    else:
                        await ws.send_text(data)

            tasks = [asyncio.ensure_future(to_node()), asyncio.ensure_future(to_browser())]
            _, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
            code, reason = getattr(upstream, "close_code", None) or 1000, getattr(upstream, "close_reason", None) or ""
    except Exception as exc:
        code, reason = 1011, "the node did not answer"
        log.info("console proxy to %s ended: %s", upstream_url.split("/", 3)[2], type(exc).__name__)   # the address without the token
    finally:
        try:
            await ws.close(code if code in (1000, 1008, 1011, 1013) else 1000, reason)
        except Exception:  # best-effort: the browser may already have closed its side
            pass


# ── Serve React SPA ───────────────────────────────────────────────────────────

if STATIC_DIR.exists():
    app.mount("/assets", StaticFiles(directory=STATIC_DIR / "assets"), name="assets")

# NOTE: /xide/* routes are defined above (before SPA fallback) so they take
# priority over the catch-all /{full_path:path} below.

@app.api_route("/downloads/{filename}", methods=["GET", "HEAD"], include_in_schema=False)
async def download_release(filename: str):
    """Serve release tarball packages for node deployments."""
    if not (filename.endswith(".tar.gz") or filename.endswith(".sha256")):
        return Response(content="Invalid file requested", status_code=400)

    possible_paths = [
        Path("/opt/cloudx/dist") / filename,
        Path(__file__).resolve().parents[3] / "dist" / filename,
        STATIC_DIR / "downloads" / filename,
    ]
    for p in possible_paths:
        if p.exists() and p.is_file():
            media_type = "application/gzip" if filename.endswith(".tar.gz") else "text/plain"
            return FileResponse(p, media_type=media_type, filename=filename)

    return Response(content=f"Release artifact {filename} not found", status_code=404)

@app.get("/{full_path:path}", include_in_schema=False)
async def spa_fallback(full_path: str, request: Request):
    """Serve index.html for all non-API routes (SPA client-side routing)."""
    if full_path.startswith("xide-proxy") or (full_path.startswith("console/") and full_path.count("/") >= 2):  # /console/<id> is the SPA page, /console/<token>/... the console proxy
        return Response(content="Not found", status_code=404)
    index = STATIC_DIR / "index.html"
    if not index.exists():
        return Response(content="Dashboard not built yet", status_code=503)
    return FileResponse(index, headers={"Cache-Control": "no-cache, no-store, must-revalidate"})
