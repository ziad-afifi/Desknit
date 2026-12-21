"""Live secondary LAN listener (<LAN_IP>:7740) with mandatory session authentication."""

from __future__ import annotations

import asyncio
import contextlib
import http.cookies
import ipaddress
import json
import socket
from collections.abc import Callable
from typing import Any

import uvicorn
from fastapi import FastAPI
from starlette.types import ASGIApp, Receive, Scope, Send

from backend.api.auth import LANAuthManager
from backend.config import LAN_SESSION_COOKIE_NAME, PORT

_EXEMPT_HTTP_PATHS = frozenset(
    {
        "/login",
        "/pair",
        "/api/lan/login",
        "/api/lan/logout",
        "/api/health",
    }
)
_MUTATING_HTTP_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_STARTUP_TIMEOUT_SEC = 5.0
_STARTUP_POLL_INTERVAL_SEC = 0.05
_STOP_TIMEOUT_SEC = 5.0


def detect_lan_ip() -> str | None:
    """Detect the primary non-loopback IPv4 address using a non-connecting UDP socket probe."""
    for target in (("10.255.255.255", 1), ("8.8.8.8", 80)):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect(target)
            candidate = sock.getsockname()[0]
            addr = ipaddress.IPv4Address(candidate)
            if not addr.is_loopback and not addr.is_unspecified:
                return str(addr)
        except (OSError, ValueError):
            continue
        finally:
            sock.close()
    return None


def _parse_session_cookie(scope: Scope) -> str | None:
    raw_cookie_header = ""
    for raw_key, raw_value in scope.get("headers") or ():
        if raw_key.lower() == b"cookie":
            raw_cookie_header = raw_value.decode("latin-1")
            break
    if not raw_cookie_header:
        return None
    cookie = http.cookies.SimpleCookie()
    try:
        cookie.load(raw_cookie_header)
    except http.cookies.CookieError:
        return None
    morsel = cookie.get(LAN_SESSION_COOKIE_NAME)
    if morsel is None or not morsel.value:
        return None
    return morsel.value


def _is_exempt_http_path(path: str) -> bool:
    if path in _EXEMPT_HTTP_PATHS:
        return True
    if path.startswith("/css/"):
        return True
    return path == "/js/clipboard.js"


async def _send_json_401(send: Send) -> None:
    body = json.dumps({"detail": "LAN authentication required"}).encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": 401,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("ascii")),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


async def _send_login_redirect(send: Send) -> None:
    await send(
        {
            "type": "http.response.start",
            "status": 302,
            "headers": [
                (b"location", b"/login"),
                (b"content-length", b"0"),
            ],
        }
    )
    await send({"type": "http.response.body", "body": b""})


class LANAuthASGIWrapper:
    """ASGI wrapper applied only to the secondary LAN listener to enforce session auth."""

    def __init__(self, app: ASGIApp, lan_auth_manager: LANAuthManager) -> None:
        self.app = app
        self.lan_auth_manager = lan_auth_manager

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        scope_type = scope.get("type")
        if scope_type not in {"http", "websocket"}:
            await self.app(scope, receive, send)
            return

        # Tag requests arriving on the LAN listener so loopback-only admin endpoints reject them.
        lan_scope = dict(scope)
        lan_scope["desknit_listener"] = "lan"

        if scope_type == "websocket":
            cookie_val = _parse_session_cookie(lan_scope)
            if self.lan_auth_manager.validate_session(cookie_val) is None:
                await send({"type": "websocket.close", "code": 4401})
                return
            await self.app(lan_scope, receive, send)
            return

        path = lan_scope.get("path", "")
        if _is_exempt_http_path(path):
            await self.app(lan_scope, receive, send)
            return

        cookie_val = _parse_session_cookie(lan_scope)
        session = self.lan_auth_manager.validate_session(cookie_val)
        if session is None:
            if path.startswith("/api/") or path in {"/mcp", "/mcp/"}:
                await _send_json_401(send)
            else:
                await _send_login_redirect(send)
            return

        method = str(lan_scope.get("method") or "").upper()
        if method not in _MUTATING_HTTP_METHODS or not path.startswith("/api/"):
            await self.app(lan_scope, receive, send)
            return

        # Exempt auth routes already returned above, so they never double-log.
        status_code: int | None = None

        async def _wrapped_send(message: dict[str, Any]) -> None:
            nonlocal status_code
            if message.get("type") == "http.response.start":
                raw_status = message.get("status")
                if isinstance(raw_status, int):
                    status_code = raw_status
            await send(message)

        try:
            await self.app(lan_scope, receive, _wrapped_send)
        finally:
            # Guard audit persistence and broadcast so logging failures never break LAN requests.
            try:
                client = lan_scope.get("client")
                client_ip = (
                    str(client[0]) if isinstance(client, (tuple, list)) and client else ""
                )
                audit_status = (
                    "ok"
                    if (status_code and status_code < 400)
                    else ("denied" if status_code in {401, 403} else "error")
                )
                row = self.lan_auth_manager.db.add_audit_log(
                    "LAN User",
                    f"{method} {path}",
                    token_scope="lan",
                    client_ip=client_ip,
                    arguments={"username": session.get("username", "")},
                    status=audit_status,
                    detail=f"HTTP {status_code}" if status_code else "",
                )
                process_manager = getattr(
                    getattr(self.app, "state", None), "process_manager", None
                )
                if process_manager is not None:
                    process_manager.broadcast_event({"type": "audit_log_added", "log": row})
            except Exception:
                pass


def _default_server_factory(asgi_app: ASGIApp, host: str, port: int) -> uvicorn.Server:
    # lifespan="off" prevents the secondary listener from re-running FastAPI startup/shutdown.
    config = uvicorn.Config(asgi_app, host=host, port=port, log_level="warning", lifespan="off")
    return uvicorn.Server(config)


class LANManager:
    """Starts and stops the optional secondary LAN Uvicorn listener on <LAN_IP>:<port>."""

    def __init__(
        self,
        app: FastAPI,
        lan_auth_manager: LANAuthManager,
        *,
        port: int = PORT,
        ip_detector: Callable[[], str | None] = detect_lan_ip,
        server_factory: Callable[[ASGIApp, str, int], Any] | None = None,
    ) -> None:
        self.app = app
        self.lan_auth_manager = lan_auth_manager
        self.port = port
        self._ip_detector = ip_detector
        self._server_factory = server_factory or _default_server_factory
        self._server: Any = None
        self._task: asyncio.Task[Any] | None = None
        self._lan_ip: str | None = None
        self._error: str | None = None

    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def start(self) -> dict[str, Any]:
        """Start the LAN listener if not already running and return its status payload."""
        if self.is_running:
            return self.get_status()

        self._error = None
        lan_ip = self._ip_detector()
        if not lan_ip:
            self._error = "No active LAN IPv4 interface detected"
            raise RuntimeError(self._error)

        _, initial_password = self.lan_auth_manager.ensure_credentials()
        wrapped_app = LANAuthASGIWrapper(self.app, self.lan_auth_manager)
        server = self._server_factory(wrapped_app, lan_ip, self.port)
        task = asyncio.create_task(server.serve(), name=f"desknit-lan-{lan_ip}:{self.port}")

        self._server = server
        self._task = task
        self._lan_ip = lan_ip

        loop = asyncio.get_running_loop()
        deadline = loop.time() + _STARTUP_TIMEOUT_SEC
        while loop.time() < deadline:
            if getattr(server, "started", False):
                break
            if task.done():
                exc = task.exception() if not task.cancelled() else None
                self._server = None
                self._task = None
                self._lan_ip = None
                self._error = str(exc) if exc else "LAN listener exited before starting"
                raise RuntimeError(self._error)
            await asyncio.sleep(_STARTUP_POLL_INTERVAL_SEC)

        status_payload = self.get_status()
        if initial_password is not None:
            status_payload["initial_password"] = initial_password
        return status_payload

    async def stop(self) -> dict[str, Any]:
        """Gracefully stop the secondary LAN listener if running."""
        server = self._server
        task = self._task
        self._server = None
        self._task = None
        self._lan_ip = None

        if server is not None:
            server.should_exit = True
        if task is not None and not task.done():
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=_STOP_TIMEOUT_SEC)
            except TimeoutError:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            except Exception:
                pass
        return self.get_status()

    def get_status(self) -> dict[str, Any]:
        """Return current LAN listener status without exposing passwords or session hashes."""
        enabled = self.is_running and self._lan_ip is not None
        lan_url = f"http://{self._lan_ip}:{self.port}" if enabled else None
        username = self.lan_auth_manager.get_username()
        active_sessions = len(self.lan_auth_manager.db.list_active_lan_sessions())
        return {
            "enabled": enabled,
            "lan_ip": self._lan_ip if enabled else None,
            "lan_url": lan_url,
            "port": self.port,
            "username": username,
            "active_sessions": active_sessions,
            "error": self._error,
        }
