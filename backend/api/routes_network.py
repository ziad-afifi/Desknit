"""LAN authentication (/login, /pair, /api/lan/*) and loopback-only network management API."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

import httpx
from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel

from backend.api.auth import LANAuthManager, require_loopback_desktop
from backend.config import (
    FRONTEND_DIR,
    LAN_SESSION_COOKIE_NAME,
    LAN_SESSION_TTL_SEC,
    OLLAMA_DEFAULT_BASE_URL,
)
from backend.db import Database
from backend.lan_manager import LANManager
from backend.secrets_store import SecretsStore
from backend.tool_installer import (
    CLOUDFLARED_TOKEN_SECRET_KEY,
    download_cloudflared,
    get_tailscale_status,
    start_tailscale_login,
)
from backend.tunnel_manager import TunnelManager

router = APIRouter(tags=["network-and-lan"])

_EXTERNAL_API_KEY_SECRET = "external_api_key"
_OLLAMA_PROBE_TIMEOUT_SEC = 1.5
_WORKER_MODEL_PREFIXES = ("desknit-worker", "qwen2.5-coder:3b")


class LANLoginRequest(BaseModel):
    username: str
    password: str


class LANToggleRequest(BaseModel):
    enabled: bool


class TunnelConfigRequest(BaseModel):
    provider: Literal["cloudflared", "tailscale"]


class TunnelToggleRequest(BaseModel):
    enabled: bool
    provider: Literal["cloudflared", "tailscale"] | None = None
    use_named_token: bool = False


class TunnelTokenRequest(BaseModel):
    token: str | None = None
    clear: bool = False


def _client_ip(request: Request) -> str:
    if request.client is None or not request.client.host:
        return ""
    return request.client.host


def _get_db(request: Request) -> Database:
    return request.app.state.db


def _get_lan_auth(request: Request) -> LANAuthManager:
    return request.app.state.lan_auth_manager


def _get_lan_manager(request: Request) -> LANManager:
    return request.app.state.lan_manager


def _get_tunnel_manager(request: Request) -> TunnelManager:
    return request.app.state.tunnel_manager


def _get_secrets_store(request: Request) -> SecretsStore:
    return request.app.state.secrets_store


def _normalize_base_url(raw_url: str) -> str:
    cleaned = (raw_url or OLLAMA_DEFAULT_BASE_URL).strip().rstrip("/")
    if not cleaned.startswith(("http://", "https://")):
        cleaned = f"http://{cleaned}"
    return cleaned


def _model_matches_worker(model_name: str) -> bool:
    name = model_name.strip().lower()
    for prefix in _WORKER_MODEL_PREFIXES:
        if name == prefix or name.startswith(f"{prefix}:"):
            return True
    return False


def _get_ui_dir(request: Request) -> Path:
    return getattr(request.app.state, "frontend_dir", FRONTEND_DIR)


def _record_audit(
    request: Request,
    *,
    caller_identity: str,
    token_scope: str,
    endpoint_or_tool: str,
    arguments: Any,
    audit_status: str,
    detail: str = "",
) -> None:
    try:
        row = _get_db(request).add_audit_log(
            caller_identity=caller_identity,
            endpoint_or_tool=endpoint_or_tool,
            token_scope=token_scope,
            client_ip=_client_ip(request),
            arguments=arguments,
            status=audit_status,
            detail=detail,
        )
    except Exception:
        return

    pm = getattr(request.app.state, "process_manager", None)
    if pm is not None:
        try:
            pm.broadcast_event({"type": "audit_log_added", "log": row})
        except Exception:
            pass


def _broadcast_lan_sessions(request: Request) -> None:
    """Broadcast the active LAN session count so open desktop modals stay in sync."""
    pm = getattr(request.app.state, "process_manager", None)
    if pm is None:
        return
    try:
        active_sessions = len(_get_db(request).list_active_lan_sessions())
        pm.broadcast_event(
            {
                "type": "lan_sessions_updated",
                "active_sessions": active_sessions,
            }
        )
    except Exception:
        # Broadcast failures must never fail session HTTP endpoints.
        pass


def _set_lan_session_cookie(response: RedirectResponse | JSONResponse, raw_token: str) -> None:
    response.set_cookie(
        key=LAN_SESSION_COOKIE_NAME,
        value=raw_token,
        httponly=True,
        samesite="strict",
        path="/",
        max_age=int(LAN_SESSION_TTL_SEC),
    )


@router.get("/login")
async def lan_login_page(request: Request) -> FileResponse:
    login_file = _get_ui_dir(request) / "login.html"
    if not login_file.is_file():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Login page not found",
        )
    return FileResponse(login_file)


@router.get("/pair")
async def lan_pair(code: str, request: Request) -> RedirectResponse:
    lan_auth = _get_lan_auth(request)
    if not lan_auth.consume_pairing_code(code):
        _record_audit(
            request,
            caller_identity="LAN User",
            token_scope="lan",
            endpoint_or_tool="GET /pair",
            arguments={"code_provided": bool(code)},
            audit_status="denied",
            detail="Invalid or expired pairing code",
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid or expired pairing code",
        )

    username = lan_auth.get_username()
    user_agent = request.headers.get("User-Agent", "")
    raw_token, _session = lan_auth.create_session(username, _client_ip(request), user_agent)
    _broadcast_lan_sessions(request)
    _record_audit(
        request,
        caller_identity="LAN User",
        token_scope="lan",
        endpoint_or_tool="GET /pair",
        arguments={"username": username},
        audit_status="ok",
    )
    response = RedirectResponse(url="/", status_code=status.HTTP_302_FOUND)
    _set_lan_session_cookie(response, raw_token)
    return response


@router.post("/api/lan/login")
async def lan_login(payload: LANLoginRequest, request: Request) -> JSONResponse:
    lan_auth = _get_lan_auth(request)
    client_ip = _client_ip(request)
    ok, rate_limited = lan_auth.verify_login(payload.username, payload.password, client_ip)
    if rate_limited:
        _record_audit(
            request,
            caller_identity="LAN User",
            token_scope="lan",
            endpoint_or_tool="POST /api/lan/login",
            arguments={"username": payload.username},
            audit_status="denied",
            detail="Too many failed login attempts",
        )
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many failed login attempts. Try again later.",
        )
    if not ok:
        _record_audit(
            request,
            caller_identity="LAN User",
            token_scope="lan",
            endpoint_or_tool="POST /api/lan/login",
            arguments={"username": payload.username},
            audit_status="denied",
            detail="Invalid LAN credentials",
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid username or password",
        )

    user_agent = request.headers.get("User-Agent", "")
    raw_token, _session = lan_auth.create_session(payload.username, client_ip, user_agent)
    _broadcast_lan_sessions(request)
    _record_audit(
        request,
        caller_identity="LAN User",
        token_scope="lan",
        endpoint_or_tool="POST /api/lan/login",
        arguments={"username": payload.username},
        audit_status="ok",
    )
    response = JSONResponse({"ok": True, "username": payload.username})
    _set_lan_session_cookie(response, raw_token)
    return response


@router.post("/api/lan/logout")
async def lan_logout(request: Request) -> JSONResponse:
    raw_cookie = request.cookies.get(LAN_SESSION_COOKIE_NAME)
    if raw_cookie:
        session = _get_lan_auth(request).validate_session(raw_cookie)
        if session is not None:
            _get_db(request).revoke_lan_session(session["id"])
            _broadcast_lan_sessions(request)
    response = JSONResponse({"ok": True})
    response.delete_cookie(key=LAN_SESSION_COOKIE_NAME, path="/")
    return response


@router.get("/api/network/status")
async def network_status(request: Request) -> dict[str, Any]:
    require_loopback_desktop(request)
    return {
        "lan": _get_lan_manager(request).get_status(),
        "tunnel": _get_tunnel_manager(request).get_status(),
    }


@router.post("/api/network/lan/toggle")
async def lan_toggle(payload: LANToggleRequest, request: Request) -> dict[str, Any]:
    require_loopback_desktop(request)
    lan_manager = _get_lan_manager(request)
    if payload.enabled:
        try:
            lan_status = await lan_manager.start()
        except RuntimeError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc
        initial_password = lan_status.pop("initial_password", None)
        pairing = _get_lan_auth(request).create_pairing_code(lan_status["lan_url"])
        return {
            "lan": lan_status,
            "pairing": pairing,
            "initial_password": initial_password,
        }

    lan_status = await lan_manager.stop()
    return {"lan": lan_status, "pairing": None, "initial_password": None}


@router.post("/api/network/lan/qr")
async def lan_generate_qr(request: Request) -> dict[str, Any]:
    require_loopback_desktop(request)
    lan_status = _get_lan_manager(request).get_status()
    if not lan_status.get("enabled") or not lan_status.get("lan_url"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Enable LAN access before generating a pairing QR code",
        )
    return _get_lan_auth(request).create_pairing_code(lan_status["lan_url"])


@router.post("/api/network/lan/credentials/regenerate")
async def lan_regenerate_credentials(request: Request) -> dict[str, Any]:
    require_loopback_desktop(request)
    username, password = _get_lan_auth(request).regenerate_credentials()
    _broadcast_lan_sessions(request)
    _record_audit(
        request,
        caller_identity="User",
        token_scope="desktop",
        endpoint_or_tool="lan.credentials.regenerate",
        arguments={"username": username},
        audit_status="ok",
    )
    return {
        "username": username,
        "password": password,
        "lan": _get_lan_manager(request).get_status(),
    }


@router.get("/api/network/lan/sessions")
async def lan_list_sessions(request: Request) -> dict[str, Any]:
    require_loopback_desktop(request)
    return {"sessions": _get_db(request).list_active_lan_sessions()}


@router.post("/api/network/lan/sessions/{session_id}/revoke")
async def lan_revoke_session(session_id: int, request: Request) -> dict[str, Any]:
    require_loopback_desktop(request)
    db = _get_db(request)
    if not db.revoke_lan_session(session_id):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Active LAN session {session_id} not found",
        )
    _broadcast_lan_sessions(request)
    return {"revoked": True, "sessions": db.list_active_lan_sessions()}


@router.post("/api/network/lan/sessions/revoke-all")
async def lan_revoke_all_sessions(request: Request) -> dict[str, Any]:
    require_loopback_desktop(request)
    count = _get_db(request).revoke_all_lan_sessions()
    _broadcast_lan_sessions(request)
    return {"revoked_count": count, "sessions": []}


@router.put("/api/network/tunnel/config")
async def tunnel_update_config(payload: TunnelConfigRequest, request: Request) -> dict[str, Any]:
    require_loopback_desktop(request)
    tunnel_manager = _get_tunnel_manager(request)
    if tunnel_manager.is_running:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Stop the remote tunnel before changing its provider",
        )
    _get_db(request).update_network_settings({"tunnel_provider": payload.provider})
    return {"tunnel": tunnel_manager.get_status()}


@router.post("/api/network/tunnel/toggle")
async def tunnel_toggle(payload: TunnelToggleRequest, request: Request) -> dict[str, Any]:
    require_loopback_desktop(request)
    tunnel_manager = _get_tunnel_manager(request)
    if payload.enabled:
        if payload.provider is not None and not tunnel_manager.is_running:
            _get_db(request).update_network_settings({"tunnel_provider": payload.provider})
        try:
            tunnel_status = await tunnel_manager.start(
                provider=payload.provider,
                use_named_token=payload.use_named_token,
            )
        except (RuntimeError, ValueError) as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc
        return {"tunnel": tunnel_status}

    tunnel_status = await tunnel_manager.stop()
    return {"tunnel": tunnel_status}


@router.post("/api/network/tunnel/install-cloudflared")
async def tunnel_install_cloudflared(request: Request) -> dict[str, Any]:
    require_loopback_desktop(request)
    try:
        install_result = await download_cloudflared()
    except ValueError as exc:
        _record_audit(
            request,
            caller_identity="User",
            token_scope="desktop",
            endpoint_or_tool="tunnel.install_cloudflared",
            arguments={},
            audit_status="error",
            detail=str(exc),
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    except (httpx.HTTPError, OSError, RuntimeError) as exc:
        _record_audit(
            request,
            caller_identity="User",
            token_scope="desktop",
            endpoint_or_tool="tunnel.install_cloudflared",
            arguments={},
            audit_status="error",
            detail=str(exc),
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Failed to download cloudflared: {exc}",
        ) from exc

    _record_audit(
        request,
        caller_identity="User",
        token_scope="desktop",
        endpoint_or_tool="tunnel.install_cloudflared",
        arguments={"bytes": install_result.get("bytes"), "sha256": install_result.get("sha256")},
        audit_status="ok",
    )
    return {
        "install": install_result,
        "tunnel": _get_tunnel_manager(request).get_status(),
    }


@router.put("/api/network/tunnel/token")
async def tunnel_update_token(payload: TunnelTokenRequest, request: Request) -> dict[str, Any]:
    require_loopback_desktop(request)
    secrets_store = _get_secrets_store(request)
    if payload.clear:
        secrets_store.delete_secret(CLOUDFLARED_TOKEN_SECRET_KEY)
    elif payload.token is not None and payload.token.strip():
        secrets_store.set_secret(CLOUDFLARED_TOKEN_SECRET_KEY, payload.token.strip())
    else:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Provide a non-empty token or set clear=true",
        )
    # Never echo the plaintext token back in the HTTP response.
    return {"tunnel": _get_tunnel_manager(request).get_status()}


@router.get("/api/network/tunnel/tailscale-status")
async def tunnel_tailscale_status(request: Request) -> dict[str, Any]:
    require_loopback_desktop(request)
    return await get_tailscale_status()


@router.post("/api/network/tunnel/tailscale-up")
async def tunnel_tailscale_up(request: Request) -> dict[str, Any]:
    require_loopback_desktop(request)
    return await start_tailscale_login()


@router.get("/api/setup/status")
async def setup_status(request: Request) -> dict[str, Any]:
    require_loopback_desktop(request)
    db = _get_db(request)
    secrets_store = _get_secrets_store(request)
    llm_settings = db.get_llm_settings()
    base_url = _normalize_base_url(llm_settings.get("ollama_base_url", OLLAMA_DEFAULT_BASE_URL))

    ollama_reachable = False
    worker_ready = False
    installed_models: set[str] = set()
    try:
        # Disable trust_env so local loopback probes never detour through HTTP_PROXY.
        async with httpx.AsyncClient(
            timeout=_OLLAMA_PROBE_TIMEOUT_SEC,
            trust_env=False,
        ) as client:
            res = await client.get(f"{base_url}/api/tags")
            if res.status_code == 200:
                ollama_reachable = True
                body = res.json()
                models = body.get("models") if isinstance(body, dict) else None
                if isinstance(models, list):
                    for item in models:
                        if isinstance(item, dict):
                            name = str(item.get("name") or item.get("model") or "").strip()
                            if name:
                                installed_models.add(name)
                                if _model_matches_worker(name):
                                    worker_ready = True
    except Exception:
        ollama_reachable = False
        worker_ready = False
        installed_models = set()

    return {
        "ollama_reachable": ollama_reachable,
        "desknit_worker_ready": worker_ready,
        "ollama_models": sorted(installed_models),
        "current_ollama_model": llm_settings.get("ollama_model", ""),
        "has_external_api_key": secrets_store.has_secret(_EXTERNAL_API_KEY_SECRET),
        "ui": db.get_ui_settings(),
    }


@router.post("/api/setup/skip-llm")
async def setup_skip_llm(request: Request) -> dict[str, Any]:
    require_loopback_desktop(request)
    db = _get_db(request)
    llm_manager = request.app.state.llm_manager
    await llm_manager.set_enabled(False)
    ui = db.update_ui_settings({"onboarding_completed": True})
    return {
        "ok": True,
        "ui": ui,
        "llm_status": await llm_manager.get_status(),
    }
