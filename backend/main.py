"""FastAPI application factory, static UI serving, and PyWebView desktop launcher."""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import psutil
import uvicorn
from fastapi import FastAPI, HTTPException, Request, status
from fastapi.responses import FileResponse, HTMLResponse, Response

from backend.api import routes_actions, routes_agent, routes_approvals, routes_chat, routes_network
from backend.api.auth import LANAuthManager, TokenManager
from backend.config import APP_NAME, FRONTEND_DIR, HOST, PORT, ROOT_HELPER_PATH, get_db_path
from backend.db import Database
from backend.lan_manager import LANManager
from backend.llm_manager import LLMManager
from backend.mcp_server import MCPHttpAuthMiddleware, build_embedded_mcp_server
from backend.os_adapters import OSAdapter, get_os_adapter
from backend.process_manager import ProcessManager
from backend.secrets_store import SecretsStore
from backend.tools.approval_queue import ApprovalQueue
from backend.tools.registry import ToolRegistry
from backend.tools.safe_tools import SafeToolExecutor
from backend.tunnel_manager import TunnelManager

_SERVER_READY_TIMEOUT_SEC = 10.0
_SERVER_POLL_INTERVAL_SEC = 0.05
_SHUTDOWN_TIMEOUT_SEC = 10.0
# 1420px fits the full Phase 5 topbar in a single row on launch while staying inside 1080p screens.
_WINDOW_WIDTH = 1420
_WINDOW_HEIGHT = 820
_WINDOW_MIN_SIZE = (900, 600)
_WINDOW_BG_COLOR = "#0f1117"


def _serve_static_asset(base_dir: Path, relative_path: str) -> FileResponse:
    """Resolve and serve a static asset safely within base_dir."""
    rel_parts = Path(relative_path).parts
    if not rel_parts or ".." in rel_parts or Path(relative_path).is_absolute():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid asset path",
        )

    base_resolved = base_dir.resolve()
    target = (base_resolved / relative_path).resolve()
    try:
        target.relative_to(base_resolved)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid asset path",
        ) from exc

    if not target.is_file():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Asset not found",
        )
    return FileResponse(target)


def create_app(
    db_path: Path | None = None,
    os_adapter: OSAdapter | None = None,
    frontend_dir: Path | None = None,
    secrets_path: Path | None = None,
    tldr_cache_dir: Path | None = None,
    ollama_transport: httpx.AsyncBaseTransport | None = None,
    external_transport: httpx.AsyncBaseTransport | None = None,
    helper_path: Path | None = None,
) -> FastAPI:
    """Create and configure the Tether FastAPI application."""
    ui_dir = Path(frontend_dir) if frontend_dir is not None else FRONTEND_DIR
    mcp_server_holder: dict[str, Any] = {}

    @asynccontextmanager
    async def lifespan(fastapi_app: FastAPI):
        adapter = os_adapter if os_adapter is not None else get_os_adapter()
        db = Database(db_path if db_path is not None else get_db_path())
        db.init_db()
        pm = ProcessManager(os_adapter=adapter, action_resolver=db.get_action)
        secrets_store = SecretsStore(secrets_path=secrets_path)
        token_manager = TokenManager(secrets_store)
        token_manager.ensure_tokens()
        lan_auth_manager = LANAuthManager(db, secrets_store)
        lan_manager = LANManager(fastapi_app, lan_auth_manager)
        tunnel_manager = TunnelManager(fastapi_app, db, adapter)
        tool_executor = SafeToolExecutor(
            db=db,
            process_manager=pm,
            os_adapter=adapter,
            secrets_path=secrets_store.secrets_path,
            tldr_cache_dir=tldr_cache_dir,
        )
        approval_queue = ApprovalQueue(
            db=db,
            safe_tools=tool_executor,
            os_adapter=adapter,
            helper_path=helper_path or ROOT_HELPER_PATH,
            on_event=pm.broadcast_event,
        )
        tool_registry = ToolRegistry(tool_executor, approval_queue=approval_queue)
        llm_manager = LLMManager(
            db=db,
            secrets_store=secrets_store,
            tool_registry=tool_registry,
            ollama_transport=ollama_transport,
            external_transport=external_transport,
        )
        # Prime psutil's non-blocking CPU delta counter so the first telemetry poll is accurate.
        psutil.cpu_percent(interval=None)

        fastapi_app.state.frontend_dir = ui_dir
        fastapi_app.state.os_adapter = adapter
        fastapi_app.state.db = db
        fastapi_app.state.process_manager = pm
        fastapi_app.state.secrets_store = secrets_store
        fastapi_app.state.token_manager = token_manager
        fastapi_app.state.lan_auth_manager = lan_auth_manager
        fastapi_app.state.lan_manager = lan_manager
        fastapi_app.state.tunnel_manager = tunnel_manager
        fastapi_app.state.safe_tools = tool_executor
        fastapi_app.state.approval_queue = approval_queue
        fastapi_app.state.tool_registry = tool_registry
        fastapi_app.state.llm_manager = llm_manager
        mcp_server = mcp_server_holder["server"]
        try:
            # Start mcp 2.x StreamableHTTPSessionManager alongside the FastAPI lifespan.
            async with mcp_server.session_manager.run():
                yield
        finally:
            await tunnel_manager.stop()
            await lan_manager.stop()
            await pm.shutdown_all()

    fastapi_app = FastAPI(title=APP_NAME, lifespan=lifespan)

    @fastapi_app.middleware("http")
    async def _no_store_api_cache(request: Request, call_next):
        response = await call_next(request)
        # Defense-in-depth against browser/WebKitGTK caching dynamic API GET responses.
        if request.url.path.startswith("/api/"):
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    mcp_server, mcp_http_app = build_embedded_mcp_server(fastapi_app)
    mcp_server_holder["server"] = mcp_server
    fastapi_app.state.mcp_server = mcp_server
    fastapi_app.add_middleware(
        MCPHttpAuthMiddleware,
        fastapi_app=fastapi_app,
        mcp_http_app=mcp_http_app,
    )
    fastapi_app.include_router(routes_actions.router)
    fastapi_app.include_router(routes_approvals.router)
    fastapi_app.include_router(routes_chat.router)
    fastapi_app.include_router(routes_agent.agent_router)
    fastapi_app.include_router(routes_agent.admin_router)
    fastapi_app.include_router(routes_network.router)

    @fastapi_app.get("/", response_model=None)
    async def index() -> Response:
        index_file = ui_dir / "index.html"
        if index_file.is_file():
            return FileResponse(index_file)
        return HTMLResponse("<h1>Tether Backend Ready</h1>")

    @fastapi_app.get("/css/{asset_path:path}")
    async def serve_css(asset_path: str) -> FileResponse:
        return _serve_static_asset(ui_dir / "css", asset_path)

    @fastapi_app.get("/js/{asset_path:path}")
    async def serve_js(asset_path: str) -> FileResponse:
        return _serve_static_asset(ui_dir / "js", asset_path)

    return fastapi_app


app = create_app()


class PyWebViewBridge:
    """JavaScript-to-Python bridge exposed to the PyWebView window."""

    def __init__(self) -> None:
        self._window: Any = None

    def set_window(self, window: Any) -> None:
        self._window = window

    def pick_folder(self) -> str | None:
        """Open a native OS folder picker dialog and return the chosen path."""
        if self._window is None:
            return None
        import webview

        folder_dialog_type = (
            webview.FileDialog.FOLDER if hasattr(webview, "FileDialog") else webview.FOLDER_DIALOG
        )
        result = self._window.create_file_dialog(folder_dialog_type)
        if not result:
            return None
        return str(result[0])


def _wait_for_health(
    host: str,
    port: int,
    server_thread: threading.Thread,
    timeout: float = _SERVER_READY_TIMEOUT_SEC,
) -> None:
    url = f"http://{host}:{port}/api/health"
    # Bypass HTTP_PROXY/http_proxy so local loopback health checks never route through a proxy.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not server_thread.is_alive():
            raise RuntimeError("Local backend server exited before becoming ready")
        try:
            with opener.open(url, timeout=0.5) as response:
                if response.status == 200:
                    return
        except (urllib.error.URLError, TimeoutError, OSError):
            pass
        time.sleep(_SERVER_POLL_INTERVAL_SEC)
    raise RuntimeError(f"Timed out waiting for Tether backend at {url}")


def _configure_linux_webview_env() -> None:
    """Disable WebKitGTK DMA-BUF rendering on Linux unless explicitly overridden."""
    if sys.platform.startswith("linux"):
        # Prevents blank WebKitGTK windows on Wayland + NVIDIA hybrid GPUs and avoids
        # unnecessary VRAM usage, while letting users override via env.
        os.environ.setdefault("WEBKIT_DISABLE_DMABUF_RENDERER", "1")
        # Stops GTK3 overlay scrollbars from painting in a compositor layer above open modals.
        os.environ.setdefault("GTK_OVERLAY_SCROLLING", "0")


def run_server_headless(port: int = PORT) -> None:
    """Run the local FastAPI backend bound strictly to 127.0.0.1."""
    uvicorn.run(create_app(), host=HOST, port=port, log_level="info")


def run_desktop(port: int = PORT, debug: bool = False) -> None:
    """Launch the background Uvicorn server and open the PyWebView desktop window."""
    fastapi_app = create_app()
    config = uvicorn.Config(fastapi_app, host=HOST, port=port, log_level="warning")
    server = uvicorn.Server(config)
    loop = asyncio.new_event_loop()

    def _run_server() -> None:
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(server.serve())
        finally:
            loop.close()

    server_thread = threading.Thread(target=_run_server, name="tether-server", daemon=True)
    server_thread.start()

    shutdown_lock = threading.Lock()
    shutdown_started = False

    def _shutdown_backend() -> None:
        nonlocal shutdown_started
        with shutdown_lock:
            if shutdown_started:
                return
            shutdown_started = True

        pm = getattr(fastapi_app.state, "process_manager", None)
        if pm is not None and loop.is_running():
            try:
                future = asyncio.run_coroutine_threadsafe(pm.shutdown_all(), loop)
                future.result(timeout=_SHUTDOWN_TIMEOUT_SEC)
            except Exception:
                pass
        server.should_exit = True
        server_thread.join(timeout=_SHUTDOWN_TIMEOUT_SEC)

    try:
        _wait_for_health(HOST, port, server_thread)
        _configure_linux_webview_env()
        import webview

        bridge = PyWebViewBridge()
        window = webview.create_window(
            APP_NAME,
            url=f"http://{HOST}:{port}",
            width=_WINDOW_WIDTH,
            height=_WINDOW_HEIGHT,
            min_size=_WINDOW_MIN_SIZE,
            js_api=bridge,
            background_color=_WINDOW_BG_COLOR,
        )
        bridge.set_window(window)
        window.events.closed += _shutdown_backend
        webview.start(debug=debug)
    finally:
        _shutdown_backend()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Tether Phase 1 local control center")
    parser.add_argument(
        "--headless",
        action="store_true",
        help="Run the FastAPI server without opening the PyWebView window.",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=PORT,
        help=f"Local loopback port to bind on {HOST} (default: {PORT}).",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Enable PyWebView developer tools and debug logging.",
    )
    args = parser.parse_args(argv)
    if args.headless:
        run_server_headless(port=args.port)
    else:
        run_desktop(port=args.port, debug=args.debug)


if __name__ == "__main__":
    main()
