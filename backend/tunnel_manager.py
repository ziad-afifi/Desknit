"""Isolated Remote-Agent-Only listener (127.0.0.1:7741) and tunnel subprocess manager."""

from __future__ import annotations

import asyncio
import collections
import contextlib
import re
import shutil
import subprocess
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI
from starlette.types import ASGIApp, Receive, Scope, Send

from backend.api import routes_agent
from backend.config import DEFAULT_TUNNEL_PROVIDER, REMOTE_TUNNEL_PORT, VALID_TUNNEL_PROVIDERS
from backend.db import Database
from backend.os_adapters import OSAdapter
from backend.secrets_store import mask_secret
from backend.tool_installer import CLOUDFLARED_TOKEN_SECRET_KEY, find_cloudflared

_CLOUDFLARED_URL_RE = re.compile(r"https://[a-zA-Z0-9-]+\.trycloudflare\.com")
_TAILSCALE_URL_RE = re.compile(r"https://[a-zA-Z0-9.-]+\.ts\.net[^\s]*")
_STARTUP_TIMEOUT_SEC = 5.0
_STARTUP_POLL_INTERVAL_SEC = 0.05
_STOP_TIMEOUT_SEC = 5.0
_SHARED_STATE_ATTRS = (
    "db",
    "process_manager",
    "safe_tools",
    "approval_queue",
    "llm_manager",
    "token_manager",
    "secrets_store",
)
_INSTALL_HINTS = {
    "cloudflared": (
        "cloudflared is not installed. Install it from "
        "https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/ "
        "or run `sudo apt install cloudflared`."
    ),
    "tailscale": (
        "tailscale is not installed. Install it from https://tailscale.com/download "
        "and enable Funnel for your tailnet."
    ),
}


class RemoteListenerASGIWrapper:
    """Marks every request on the isolated tunnel port with desknit_listener='remote'."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") in {"http", "websocket"}:
            remote_scope = dict(scope)
            remote_scope["desknit_listener"] = "remote"
            await self.app(remote_scope, receive, send)
            return
        await self.app(scope, receive, send)


def create_remote_agent_app(parent_app: FastAPI) -> Any:
    """Build a minimal ASGI app exposing only /api/health and /api/v1/* remote-agent routes."""
    remote_app = FastAPI(title="Desknit Remote Agent Listener")
    for attr in _SHARED_STATE_ATTRS:
        if hasattr(parent_app.state, attr):
            setattr(remote_app.state, attr, getattr(parent_app.state, attr))

    @remote_app.get("/api/health")
    async def remote_health() -> dict[str, str]:
        return {"status": "ok", "listener": "remote"}

    remote_app.include_router(routes_agent.agent_router)
    return RemoteListenerASGIWrapper(remote_app)


def _default_server_factory(asgi_app: ASGIApp, host: str, port: int) -> uvicorn.Server:
    # lifespan="off" shares parent_app.state without re-initializing DB/MCP/process manager.
    config = uvicorn.Config(asgi_app, host=host, port=port, log_level="warning", lifespan="off")
    return uvicorn.Server(config)


async def _default_process_launcher(argv: list[str]) -> asyncio.subprocess.Process:
    kwargs: dict[str, Any] = {
        "stdout": asyncio.subprocess.PIPE,
        "stderr": asyncio.subprocess.PIPE,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200)
    else:
        kwargs["start_new_session"] = True
    return await asyncio.create_subprocess_exec(*argv, **kwargs)


class TunnelManager:
    """Manages the isolated 127.0.0.1:7741 listener and cloudflared/tailscale tunnel CLI."""

    def __init__(
        self,
        parent_app: FastAPI,
        db: Database,
        os_adapter: OSAdapter,
        *,
        remote_port: int = REMOTE_TUNNEL_PORT,
        which_fn: Callable[[str], str | None] = shutil.which,
        process_launcher: Callable[[list[str]], Awaitable[Any]] | None = None,
        server_factory: Callable[[ASGIApp, str, int], Any] | None = None,
        url_wait_timeout: float = 6.0,
        secrets_store: Any = None,
        bin_dir: Path | None = None,
    ) -> None:
        self.parent_app = parent_app
        self.db = db
        self.os_adapter = os_adapter
        self.remote_port = remote_port
        self._which = which_fn
        self._process_launcher = process_launcher or _default_process_launcher
        self._server_factory = server_factory or _default_server_factory
        self._url_wait_timeout = url_wait_timeout
        self._secrets_store = secrets_store
        self._bin_dir = bin_dir

        self._server: Any = None
        self._server_task: asyncio.Task[Any] | None = None
        self._process: Any = None
        self._reader_tasks: list[asyncio.Task[Any]] = []
        self._url_event: asyncio.Event | None = None
        self._public_url: str | None = None
        self._active_provider: str | None = None
        self._active_secret_token: str | None = None
        self._error: str | None = None
        self._recent_lines: collections.deque[str] = collections.deque(maxlen=10)

    @property
    def is_running(self) -> bool:
        return self._process is not None and self._process.returncode is None

    def _get_configured_provider(self) -> str:
        settings = self.db.get_network_settings()
        provider = settings.get("tunnel_provider", DEFAULT_TUNNEL_PROVIDER)
        if provider in VALID_TUNNEL_PROVIDERS:
            return provider
        return DEFAULT_TUNNEL_PROVIDER

    def _get_secrets_store(self) -> Any:
        if self._secrets_store is not None:
            return self._secrets_store
        return getattr(self.parent_app.state, "secrets_store", None)

    def _get_named_token(self) -> str | None:
        store = self._get_secrets_store()
        if store is None or not hasattr(store, "get_secret"):
            return None
        try:
            value = store.get_secret(CLOUDFLARED_TOKEN_SECRET_KEY)
        except Exception:
            return None
        return value.strip() if isinstance(value, str) and value.strip() else None

    def _resolve_binary(self, provider: str) -> str | None:
        if provider == "cloudflared":
            return find_cloudflared(which_fn=self._which, bin_dir=self._bin_dir)
        return self._which(provider)

    def _redact(self, text: str) -> str:
        # Never leak the named tunnel token in buffered output or error strings.
        token = self._active_secret_token
        if token and token in text:
            return text.replace(token, "[REDACTED]")
        return text

    def _build_command(
        self,
        provider: str,
        binary: str,
        *,
        use_named_token: bool = False,
        named_token: str | None = None,
    ) -> tuple[list[str], re.Pattern[str]]:
        if provider == "cloudflared":
            if use_named_token:
                if not named_token:
                    raise ValueError("No named Cloudflare tunnel token is saved.")
                return (
                    [binary, "tunnel", "--no-autoupdate", "run", "--token", named_token],
                    _CLOUDFLARED_URL_RE,
                )
            return (
                [
                    binary,
                    "tunnel",
                    "--url",
                    f"http://127.0.0.1:{self.remote_port}",
                    "--no-autoupdate",
                ],
                _CLOUDFLARED_URL_RE,
            )
        if provider == "tailscale":
            return ([binary, "funnel", str(self.remote_port)], _TAILSCALE_URL_RE)
        raise ValueError(f"Unsupported tunnel provider: {provider!r}")

    def _broadcast_status(self) -> None:
        """Emit tunnel_updated to UI WebSockets without disrupting stream scanning."""
        try:
            pm = getattr(self.parent_app.state, "process_manager", None)
            if pm is not None and hasattr(pm, "broadcast_event"):
                pm.broadcast_event({"type": "tunnel_updated", "tunnel": self.get_status()})
        except Exception:
            pass

    async def _scan_stream(self, stream: Any, pattern: re.Pattern[str]) -> None:
        if stream is None:
            return
        try:
            while True:
                line_bytes = await stream.readline()
                if not line_bytes:
                    break
                line = self._redact(line_bytes.decode("utf-8", errors="replace").strip())
                if not line:
                    continue
                self._recent_lines.append(line)
                if self._public_url is None:
                    match = pattern.search(line)
                    if match:
                        # Tailscale prints a trailing slash (e.g. https://host.ts.net/), which
                        # would otherwise produce //api/v1/... 404s when callers append paths.
                        self._public_url = match.group(0).rstrip("/")
                        if self._url_event is not None:
                            self._url_event.set()
                    self._broadcast_status()
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

    async def start(
        self,
        provider: str | None = None,
        *,
        use_named_token: bool = False,
    ) -> dict[str, Any]:
        """Start the isolated remote listener and tunnel CLI for the chosen provider."""
        if self.is_running:
            return self.get_status()

        chosen_provider = provider or self._get_configured_provider()
        if chosen_provider not in VALID_TUNNEL_PROVIDERS:
            allowed = ", ".join(VALID_TUNNEL_PROVIDERS)
            raise ValueError(f"Invalid tunnel provider {chosen_provider!r}; expected: {allowed}")

        binary = self._resolve_binary(chosen_provider)
        if not binary:
            self._error = _INSTALL_HINTS[chosen_provider]
            raise RuntimeError(self._error)

        named_token: str | None = None
        if chosen_provider == "cloudflared" and use_named_token:
            named_token = self._get_named_token()
            if not named_token:
                self._error = "No named Cloudflare tunnel token is saved."
                raise ValueError(self._error)

        self._error = None
        self._public_url = None
        self._recent_lines.clear()
        self._active_provider = chosen_provider
        self._active_secret_token = named_token
        self._url_event = asyncio.Event()

        remote_app = create_remote_agent_app(self.parent_app)
        server = self._server_factory(remote_app, "127.0.0.1", self.remote_port)
        server_task = asyncio.create_task(
            server.serve(), name=f"desknit-remote-listener:{self.remote_port}"
        )
        self._server = server
        self._server_task = server_task

        loop = asyncio.get_running_loop()
        deadline = loop.time() + _STARTUP_TIMEOUT_SEC
        while loop.time() < deadline:
            if getattr(server, "started", False):
                break
            if server_task.done():
                exc = server_task.exception() if not server_task.cancelled() else None
                self._server = None
                self._server_task = None
                self._active_provider = None
                self._active_secret_token = None
                self._error = str(exc) if exc else "Remote agent listener exited before starting"
                raise RuntimeError(self._error)
            await asyncio.sleep(_STARTUP_POLL_INTERVAL_SEC)

        argv, url_pattern = self._build_command(
            chosen_provider,
            binary,
            use_named_token=use_named_token,
            named_token=named_token,
        )
        try:
            proc = await self._process_launcher(argv)
        except Exception as exc:
            err_msg = self._redact(f"Failed to launch {chosen_provider}: {exc}")
            await self.stop()
            self._error = err_msg
            raise RuntimeError(self._error) from None

        self._process = proc
        self._reader_tasks = [
            asyncio.create_task(self._scan_stream(getattr(proc, "stdout", None), url_pattern)),
            asyncio.create_task(self._scan_stream(getattr(proc, "stderr", None), url_pattern)),
        ]

        # Wait briefly for the public tunnel URL while keeping stream readers alive afterward.
        wait_deadline = loop.time() + self._url_wait_timeout
        while loop.time() < wait_deadline:
            if self._url_event.is_set():
                break
            if proc.returncode is not None:
                exit_code = proc.returncode
                # Capture output before stop() clears _recent_lines so the error stays actionable.
                tail = self._redact("\n".join(self._recent_lines).strip())
                await self.stop()
                self._error = (
                    f"{chosen_provider} exited early with code {exit_code}: {tail}"
                    if tail
                    else f"{chosen_provider} exited early with code {exit_code}"
                )
                raise RuntimeError(self._error)
            await asyncio.sleep(_STARTUP_POLL_INTERVAL_SEC)

        if proc.returncode is not None:
            exit_code = proc.returncode
            tail = self._redact("\n".join(self._recent_lines).strip())
            await self.stop()
            self._error = (
                f"{chosen_provider} exited early with code {exit_code}: {tail}"
                if tail
                else f"{chosen_provider} exited early with code {exit_code}"
            )
            raise RuntimeError(self._error)

        return self.get_status()

    async def stop(self) -> dict[str, Any]:
        """Cancel stream readers, terminate the tunnel process tree, and stop port 7741."""
        reader_tasks = list(self._reader_tasks)
        self._reader_tasks.clear()
        for task in reader_tasks:
            task.cancel()
        for task in reader_tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

        proc = self._process
        self._process = None
        if proc is not None:
            with contextlib.suppress(Exception):
                await self.os_adapter.kill_process_tree(proc)

        server = self._server
        server_task = self._server_task
        self._server = None
        self._server_task = None
        if server is not None:
            server.should_exit = True
        if server_task is not None and not server_task.done():
            try:
                await asyncio.wait_for(asyncio.shield(server_task), timeout=_STOP_TIMEOUT_SEC)
            except TimeoutError:
                server_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await server_task
            except Exception:
                pass

        self._public_url = None
        self._recent_lines.clear()
        self._active_provider = None
        self._active_secret_token = None
        self._url_event = None
        return self.get_status()

    def get_status(self) -> dict[str, Any]:
        """Return tunnel status and local CLI availability."""
        provider = self._active_provider or self._get_configured_provider()
        enabled = self.is_running
        cf_path = self._resolve_binary("cloudflared")
        named_token = self._get_named_token()
        return {
            "enabled": enabled,
            "provider": provider,
            "public_url": self._public_url if enabled else None,
            "recent_output": "\n".join(self._recent_lines),
            "remote_port": self.remote_port,
            "cloudflared_installed": cf_path is not None,
            "cloudflared_path": cf_path,
            "has_named_token": bool(named_token),
            "named_token_masked": mask_secret(named_token) if named_token else None,
            "tailscale_installed": self._which("tailscale") is not None,
            "error": self._error,
        }
