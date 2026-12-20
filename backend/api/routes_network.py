"""LAN authentication (/login, /pair, /api/lan/*) and loopback-only network management API."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel

from backend.api.auth import LANAuthManager, require_loopback_desktop
from backend.config import FRONTEND_DIR, LAN_SESSION_COOKIE_NAME, LAN_SESSION_TTL_SEC
from backend.db import Database
from backend.lan_manager import LANManager
from backend.tunnel_manager import TunnelManager

router = APIRouter(tags=["network-and-lan"])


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
            tunnel_status = await tunnel_manager.start(provider=payload.provider)
        except (RuntimeError, ValueError) as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc
        return {"tunnel": tunnel_status}

    tunnel_status = await tunnel_manager.stop()
    return {"tunnel": tunnel_status}
