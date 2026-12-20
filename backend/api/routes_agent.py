"""Agent REST API (/api/v1/*), audit log query, and desktop token management routes."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from backend.api.auth import (
    CallerContext,
    TokenManager,
    authenticate_agent_request,
    extract_token_from_request,
    require_loopback_desktop,
)
from backend.config import HOST, PORT
from backend.db import Database
from backend.llm_manager import LLMError, LLMManager
from backend.tools.approval_queue import ApprovalQueue
from backend.tools.safe_tools import SafeToolExecutor

# Split into two routers so the isolated remote tunnel listener can mount only
# agent_router without ever exposing desktop admin/token management endpoints.
agent_router = APIRouter(tags=["agent-v1"])
admin_router = APIRouter(tags=["audit-and-tokens"])

_MIN_LOG_TAIL = 1
_MAX_LOG_TAIL = 500
_MIN_AUDIT_LIMIT = 1
_MAX_AUDIT_LIMIT = 500


class LLMCompleteRequest(BaseModel):
    prompt: str | None = None
    messages: list[dict[str, Any]] | None = None
    system_prompt: str | None = None
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    max_tokens: int | None = Field(default=None, ge=1, le=8192)


class AgentProposeRequest(BaseModel):
    command: str
    cwd: str
    reason: str = ""
    requires_sudo: bool = False


class AgentFsRequest(BaseModel):
    operation: Literal["list_dir", "create_dir", "read_file", "write_file"]
    path: str
    content: str | None = None


class AgentDeleteRequest(BaseModel):
    path: str
    reason: str = ""


class TokenScopeRequest(BaseModel):
    scope: Literal["local", "remote"]


def _get_db(request: Request) -> Database:
    return request.app.state.db


def _get_safe_tools(request: Request) -> SafeToolExecutor:
    safe_tools = getattr(request.app.state, "safe_tools", None)
    if safe_tools is not None:
        return safe_tools
    return request.app.state.tool_registry.executor


def _get_approval_queue(request: Request) -> ApprovalQueue:
    return request.app.state.approval_queue


def _get_llm_manager(request: Request) -> LLMManager:
    return request.app.state.llm_manager


def _get_token_manager(request: Request) -> TokenManager:
    return request.app.state.token_manager


def _client_ip(request: Request) -> str:
    if request.client is None or not request.client.host:
        return ""
    return request.client.host


def _clamp(value: int, low: int, high: int) -> int:
    return max(low, min(high, value))


def _record_audit(
    request: Request,
    caller_identity: str,
    token_scope: str,
    client_ip: str,
    endpoint_or_tool: str,
    arguments: Any,
    audit_status: str,
    detail: str = "",
) -> dict[str, Any] | None:
    """Persist an audit row and emit a best-effort live SSE event."""
    db: Database = _get_db(request)
    try:
        row = db.add_audit_log(
            caller_identity=caller_identity,
            endpoint_or_tool=endpoint_or_tool,
            token_scope=token_scope,
            client_ip=client_ip,
            arguments=arguments,
            status=audit_status,
            detail=detail,
        )
    except Exception:
        # Audit persistence errors must not crash the API response path.
        return None

    pm = getattr(request.app.state, "process_manager", None)
    if pm is not None:
        try:
            pm.broadcast_event({"type": "audit_log_added", "log": row})
        except Exception:
            # Broadcast failures (e.g., closed subscribers) must never fail the caller.
            pass
    return row


def _auth_and_audit(
    request: Request,
    *,
    endpoint_or_tool: str,
    capability: str,
    allow_remote: bool = True,
    arguments: Any = None,
) -> CallerContext:
    """Authenticate an agent request and record a denied audit row on 401/403."""
    try:
        return authenticate_agent_request(
            request,
            allow_remote=allow_remote,
            required_capability=capability,
        )
    except HTTPException as exc:
        token_manager: TokenManager | None = getattr(request.app.state, "token_manager", None)
        caller_identity = "User"
        token_scope = "unknown"
        if token_manager is not None:
            matched = token_manager.verify_token(extract_token_from_request(request))
            if matched is not None:
                caller_identity, token_scope = matched
        _record_audit(
            request,
            caller_identity=caller_identity,
            token_scope=token_scope,
            client_ip=_client_ip(request),
            endpoint_or_tool=endpoint_or_tool,
            arguments=arguments,
            audit_status="denied",
            detail=str(exc.detail),
        )
        raise


def _llm_error_response(exc: LLMError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": str(exc), "error_code": exc.error_code},
    )


@agent_router.post("/api/v1/llm/complete", response_model=None)
async def llm_complete(
    payload: LLMCompleteRequest,
    request: Request,
) -> dict[str, Any] | JSONResponse:
    audit_args: dict[str, Any] = {
        "has_prompt": payload.prompt is not None,
        "message_count": len(payload.messages) if payload.messages is not None else 0,
        "temperature": payload.temperature,
        "max_tokens": payload.max_tokens,
    }
    caller = _auth_and_audit(
        request,
        endpoint_or_tool="POST /api/v1/llm/complete",
        capability="llm_complete",
        allow_remote=True,
        arguments=audit_args,
    )
    llm_caller = "remote_agent" if caller.scope == "remote" else "local_agent"
    llm_manager = _get_llm_manager(request)
    try:
        result = await llm_manager.complete(
            prompt=payload.prompt,
            messages=payload.messages,
            system_prompt=payload.system_prompt,
            temperature=payload.temperature,
            max_tokens=payload.max_tokens,
            caller=llm_caller,
        )
    except LLMError as exc:
        _record_audit(
            request,
            caller.identity,
            caller.scope,
            caller.client_ip,
            "POST /api/v1/llm/complete",
            audit_args,
            "error",
            detail=str(exc),
        )
        return _llm_error_response(exc)
    except ValueError as exc:
        _record_audit(
            request,
            caller.identity,
            caller.scope,
            caller.client_ip,
            "POST /api/v1/llm/complete",
            audit_args,
            "error",
            detail=str(exc),
        )
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    _record_audit(
        request,
        caller.identity,
        caller.scope,
        caller.client_ip,
        "POST /api/v1/llm/complete",
        audit_args,
        "ok",
    )
    return {**result, "ok": True}


@agent_router.get("/api/v1/agent/health")
async def agent_health(request: Request) -> dict[str, Any]:
    caller = _auth_and_audit(
        request,
        endpoint_or_tool="GET /api/v1/agent/health",
        capability="health",
        allow_remote=True,
    )
    result = _get_safe_tools(request).get_system_health()
    _record_audit(
        request,
        caller.identity,
        caller.scope,
        caller.client_ip,
        "GET /api/v1/agent/health",
        None,
        "ok",
    )
    return {**result, "ok": True}


@agent_router.get("/api/v1/agent/actions")
async def agent_list_actions(request: Request) -> dict[str, Any]:
    caller = _auth_and_audit(
        request,
        endpoint_or_tool="GET /api/v1/agent/actions",
        capability="list_actions",
        allow_remote=True,
    )
    result = _get_safe_tools(request).list_sections_and_actions()
    _record_audit(
        request,
        caller.identity,
        caller.scope,
        caller.client_ip,
        "GET /api/v1/agent/actions",
        None,
        "ok",
    )
    return {**result, "ok": True}


@agent_router.post("/api/v1/agent/actions/{action_id}/run")
async def agent_run_action(action_id: int, request: Request) -> dict[str, Any]:
    endpoint = f"POST /api/v1/agent/actions/{action_id}/run"
    audit_args = {"action_id": action_id}
    caller = _auth_and_audit(
        request,
        endpoint_or_tool=endpoint,
        capability="run_action",
        allow_remote=True,
        arguments=audit_args,
    )
    try:
        result = await _get_safe_tools(request).run_action(action_id)
    except KeyError as exc:
        _record_audit(
            request, caller.identity, caller.scope, caller.client_ip,
            endpoint, audit_args, "error", detail=str(exc),
        )
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except (ValueError, RuntimeError) as exc:
        _record_audit(
            request, caller.identity, caller.scope, caller.client_ip,
            endpoint, audit_args, "error", detail=str(exc),
        )
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    _record_audit(
        request, caller.identity, caller.scope, caller.client_ip,
        endpoint, audit_args, "ok",
    )
    return {**result, "ok": True}


@agent_router.post("/api/v1/agent/actions/{action_id}/stop")
async def agent_stop_action(action_id: int, request: Request) -> dict[str, Any]:
    endpoint = f"POST /api/v1/agent/actions/{action_id}/stop"
    audit_args = {"action_id": action_id}
    caller = _auth_and_audit(
        request,
        endpoint_or_tool=endpoint,
        capability="stop_action",
        allow_remote=True,
        arguments=audit_args,
    )
    try:
        result = await _get_safe_tools(request).stop_action(action_id)
    except KeyError as exc:
        _record_audit(
            request, caller.identity, caller.scope, caller.client_ip,
            endpoint, audit_args, "error", detail=str(exc),
        )
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except (ValueError, RuntimeError) as exc:
        _record_audit(
            request, caller.identity, caller.scope, caller.client_ip,
            endpoint, audit_args, "error", detail=str(exc),
        )
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    _record_audit(
        request, caller.identity, caller.scope, caller.client_ip,
        endpoint, audit_args, "ok",
    )
    return {**result, "ok": True}


@agent_router.get("/api/v1/agent/actions/{action_id}/logs")
async def agent_get_action_logs(
    action_id: int,
    request: Request,
    tail: int = 50,
) -> dict[str, Any]:
    clamped_tail = _clamp(tail, _MIN_LOG_TAIL, _MAX_LOG_TAIL)
    endpoint = f"GET /api/v1/agent/actions/{action_id}/logs"
    audit_args = {"action_id": action_id, "tail": clamped_tail}
    caller = _auth_and_audit(
        request,
        endpoint_or_tool=endpoint,
        capability="get_action_logs",
        allow_remote=True,
        arguments=audit_args,
    )
    try:
        result = _get_safe_tools(request).get_action_logs(action_id, tail=clamped_tail)
    except KeyError as exc:
        _record_audit(
            request, caller.identity, caller.scope, caller.client_ip,
            endpoint, audit_args, "error", detail=str(exc),
        )
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    _record_audit(
        request, caller.identity, caller.scope, caller.client_ip,
        endpoint, audit_args, "ok",
    )
    return {**result, "ok": True}


@agent_router.post("/api/v1/agent/propose")
async def agent_propose_command(
    payload: AgentProposeRequest,
    request: Request,
) -> dict[str, Any]:
    endpoint = "POST /api/v1/agent/propose"
    audit_args = {
        "command": payload.command,
        "cwd": payload.cwd,
        "requires_sudo": payload.requires_sudo,
    }
    caller = _auth_and_audit(
        request,
        endpoint_or_tool=endpoint,
        capability="propose_shell_command",
        allow_remote=True,
        arguments=audit_args,
    )
    try:
        approval = _get_approval_queue(request).propose_shell_command(
            command=payload.command,
            cwd=payload.cwd,
            reason=payload.reason,
            requires_sudo=payload.requires_sudo,
            requester=caller.identity,
        )
    except (ValueError, PermissionError) as exc:
        _record_audit(
            request, caller.identity, caller.scope, caller.client_ip,
            endpoint, audit_args, "error", detail=str(exc),
        )
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    _record_audit(
        request, caller.identity, caller.scope, caller.client_ip,
        endpoint, audit_args, "ok",
    )
    return {**approval, "ok": True}


@agent_router.get("/api/v1/agent/approvals/{approval_id}")
async def agent_get_approval(approval_id: int, request: Request) -> dict[str, Any]:
    endpoint = f"GET /api/v1/agent/approvals/{approval_id}"
    audit_args = {"approval_id": approval_id}
    caller = _auth_and_audit(
        request,
        endpoint_or_tool=endpoint,
        capability="get_approval",
        allow_remote=True,
        arguments=audit_args,
    )
    row = _get_db(request).get_approval_request(approval_id)
    if row is None:
        _record_audit(
            request, caller.identity, caller.scope, caller.client_ip,
            endpoint, audit_args, "error", detail=f"Approval request {approval_id} not found",
        )
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Approval request {approval_id} not found",
        )
    _record_audit(
        request, caller.identity, caller.scope, caller.client_ip,
        endpoint, audit_args, "ok",
    )
    return {**row, "ok": True}


@agent_router.post("/api/v1/agent/fs")
async def agent_fs(payload: AgentFsRequest, request: Request) -> dict[str, Any]:
    endpoint = "POST /api/v1/agent/fs"
    # Omit raw file content from audit arguments to avoid bloating SQLite with payloads.
    audit_args = {"operation": payload.operation, "path": payload.path}
    caller = _auth_and_audit(
        request,
        endpoint_or_tool=endpoint,
        capability="fs_read",
        allow_remote=False,
        arguments=audit_args,
    )
    safe_tools = _get_safe_tools(request)
    try:
        if payload.operation == "list_dir":
            result = safe_tools.list_dir(payload.path)
        elif payload.operation == "create_dir":
            result = safe_tools.create_dir(payload.path)
        elif payload.operation == "read_file":
            result = safe_tools.read_file(payload.path)
        elif payload.operation == "write_file":
            if payload.content is None:
                raise ValueError("content is required for write_file")
            result = safe_tools.write_file(payload.path, payload.content)
        else:
            raise ValueError(f"Unsupported fs operation: {payload.operation}")
    except PermissionError as exc:
        _record_audit(
            request, caller.identity, caller.scope, caller.client_ip,
            endpoint, audit_args, "denied", detail=str(exc),
        )
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        _record_audit(
            request, caller.identity, caller.scope, caller.client_ip,
            endpoint, audit_args, "error", detail=str(exc),
        )
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except (ValueError, NotADirectoryError, IsADirectoryError) as exc:
        _record_audit(
            request, caller.identity, caller.scope, caller.client_ip,
            endpoint, audit_args, "error", detail=str(exc),
        )
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    _record_audit(
        request, caller.identity, caller.scope, caller.client_ip,
        endpoint, audit_args, "ok",
    )
    return {**result, "ok": True}


@agent_router.post("/api/v1/agent/delete")
async def agent_delete_path(
    payload: AgentDeleteRequest,
    request: Request,
) -> dict[str, Any]:
    endpoint = "POST /api/v1/agent/delete"
    audit_args = {"path": payload.path}
    caller = _auth_and_audit(
        request,
        endpoint_or_tool=endpoint,
        capability="delete_path",
        allow_remote=False,
        arguments=audit_args,
    )
    try:
        approval = _get_approval_queue(request).propose_delete_path(
            path=payload.path,
            reason=payload.reason,
            requester=caller.identity,
        )
    except PermissionError as exc:
        _record_audit(
            request, caller.identity, caller.scope, caller.client_ip,
            endpoint, audit_args, "denied", detail=str(exc),
        )
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except (ValueError, FileNotFoundError) as exc:
        _record_audit(
            request, caller.identity, caller.scope, caller.client_ip,
            endpoint, audit_args, "error", detail=str(exc),
        )
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    _record_audit(
        request, caller.identity, caller.scope, caller.client_ip,
        endpoint, audit_args, "ok",
    )
    return {**approval, "ok": True}


@admin_router.get("/api/audit")
async def list_audit_logs(
    request: Request,
    caller: str | None = None,
    status: str | None = None,
    limit: int = 100,
) -> dict[str, Any]:
    clamped_limit = _clamp(limit, _MIN_AUDIT_LIMIT, _MAX_AUDIT_LIMIT)
    logs = _get_db(request).list_audit_logs(
        caller=caller,
        status=status,
        limit=clamped_limit,
    )
    return {"logs": logs}


@admin_router.get("/api/tokens")
async def get_masked_tokens(request: Request) -> dict[str, Any]:
    require_loopback_desktop(request)
    token_manager = _get_token_manager(request)
    token_manager.ensure_tokens()
    return {
        **token_manager.get_masked_tokens(),
        "mcp_http_url": f"http://{HOST}:{PORT}/mcp",
    }


@admin_router.post("/api/tokens/reveal")
async def reveal_token(payload: TokenScopeRequest, request: Request) -> dict[str, Any]:
    require_loopback_desktop(request)
    token_manager = _get_token_manager(request)
    return {
        "scope": payload.scope,
        "token": token_manager.get_token(payload.scope),
    }


@admin_router.post("/api/tokens/regenerate")
async def regenerate_token(payload: TokenScopeRequest, request: Request) -> dict[str, Any]:
    require_loopback_desktop(request)
    token_manager = _get_token_manager(request)
    new_token = token_manager.regenerate_token(payload.scope)
    # Never record the plaintext token in audit logs.
    _record_audit(
        request,
        caller_identity="User",
        token_scope="desktop",
        client_ip=_client_ip(request),
        endpoint_or_tool="tokens.regenerate",
        arguments={"scope": payload.scope},
        audit_status="ok",
    )
    return {
        "scope": payload.scope,
        "token": new_token,
        **token_manager.get_masked_tokens(),
    }
