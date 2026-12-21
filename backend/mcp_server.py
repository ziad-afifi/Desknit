"""MCP Server (Streamable HTTP /mcp + standalone stdio) for Desknit using mcp 2.x."""

from __future__ import annotations

import contextvars
import json
import os
from typing import Any

import httpx
from fastapi import FastAPI
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from starlette.types import ASGIApp, Receive, Scope, Send

from backend.api.auth import CallerContext, TokenManager
from backend.config import HOST, PORT
from backend.secrets_store import SecretsStore

_current_mcp_caller: contextvars.ContextVar[CallerContext | None] = contextvars.ContextVar(
    "desknit_mcp_caller",
    default=None,
)

_MCP_PATHS = frozenset({"/mcp", "/mcp/"})
_STDIO_TIMEOUT_SEC = 120.0
_MIN_LOG_TAIL = 1
_MAX_LOG_TAIL = 500


def _clamp(value: int, low: int, high: int) -> int:
    return max(low, min(high, value))


def _header_value(scope: Scope, target_name: bytes) -> str | None:
    target_lower = target_name.lower()
    for raw_key, raw_value in scope.get("headers") or ():
        if raw_key.lower() == target_lower:
            return raw_value.decode("latin-1").strip()
    return None


def _extract_token_from_scope(scope: Scope) -> str | None:
    """Extract an API token from X-Desknit-Token, legacy X-Tether-Token, or Bearer header."""
    # Check primary header first; keep X-Tether-Token alias for backward compatibility.
    header_token = _header_value(scope, b"x-desknit-token") or _header_value(
        scope, b"x-tether-token"
    )
    if header_token:
        return header_token

    auth_header = _header_value(scope, b"authorization")
    if not auth_header:
        return None
    parts = auth_header.split(None, 1)
    if len(parts) == 2 and parts[0].lower() == "bearer" and parts[1].strip():
        return parts[1].strip()
    return None


def _client_ip_from_scope(scope: Scope) -> str:
    client = scope.get("client")
    if not client or not client[0]:
        return ""
    return str(client[0])


def _record_mcp_audit(
    app: FastAPI,
    *,
    caller_identity: str,
    token_scope: str,
    client_ip: str,
    tool_name: str,
    arguments: Any,
    audit_status: str,
    detail: str = "",
) -> None:
    """Persist an audit row for an MCP call and emit a best-effort live event."""
    db = getattr(app.state, "db", None)
    if db is None:
        return
    try:
        row = db.add_audit_log(
            caller_identity=caller_identity,
            endpoint_or_tool=f"mcp:{tool_name}",
            token_scope=token_scope,
            client_ip=client_ip,
            arguments=arguments,
            status=audit_status,
            detail=detail,
        )
    except Exception:
        # Audit persistence errors must not break the MCP tool response path.
        return

    pm = getattr(app.state, "process_manager", None)
    if pm is not None:
        try:
            pm.broadcast_event({"type": "audit_log_added", "log": row})
        except Exception:
            # Broadcast failures (e.g., closed subscribers) must never fail the caller.
            pass


def _get_caller() -> CallerContext:
    caller = _current_mcp_caller.get()
    if caller is None:
        raise PermissionError("Missing authenticated MCP caller context")
    return caller


async def _send_json_response(send: Send, status_code: int, payload: dict[str, Any]) -> None:
    body = json.dumps(payload).encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": status_code,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("ascii")),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


class MCPHttpAuthMiddleware:
    """ASGI middleware authenticating Streamable HTTP requests to /mcp and /mcp/."""

    def __init__(self, app: ASGIApp, *, fastapi_app: FastAPI, mcp_http_app: ASGIApp) -> None:
        self.app = app
        self.fastapi_app = fastapi_app
        self.mcp_http_app = mcp_http_app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http" or scope.get("path") not in _MCP_PATHS:
            await self.app(scope, receive, send)
            return

        client_ip = _client_ip_from_scope(scope)
        listener = scope.get("desknit_listener") or scope.get("tether_listener")
        if listener in {"lan", "remote"}:
            _record_mcp_audit(
                self.fastapi_app,
                caller_identity="LAN User" if listener == "lan" else "Remote Agent",
                token_scope=listener,
                client_ip=client_ip,
                tool_name="auth",
                arguments={"path": scope.get("path"), "listener": listener},
                audit_status="denied",
                detail="MCP endpoint is restricted to local loopback",
            )
            await _send_json_response(
                send,
                403,
                {"detail": "MCP endpoint is restricted to local loopback"},
            )
            return

        token_manager: TokenManager | None = getattr(self.fastapi_app.state, "token_manager", None)
        raw_token = _extract_token_from_scope(scope)
        verified = token_manager.verify_token(raw_token) if token_manager is not None else None
        if verified is None:
            _record_mcp_audit(
                self.fastapi_app,
                caller_identity="User",
                token_scope="unknown",
                client_ip=client_ip,
                tool_name="auth",
                arguments={"path": scope.get("path")},
                audit_status="denied",
                detail="Invalid or missing Desknit API token",
            )
            await _send_json_response(
                send,
                401,
                {"detail": "Invalid or missing Desknit API token"},
            )
            return

        identity, token_scope = verified
        caller = CallerContext(identity=identity, scope=token_scope, client_ip=client_ip)
        # Normalize /mcp/ -> /mcp so Starlette never emits a 307 redirect on POST requests.
        normalized_scope = dict(scope)
        normalized_scope["path"] = "/mcp"
        normalized_scope["raw_path"] = b"/mcp"

        ctx_token = _current_mcp_caller.set(caller)
        try:
            await self.mcp_http_app(normalized_scope, receive, send)
        finally:
            _current_mcp_caller.reset(ctx_token)


def build_embedded_mcp_server(app: FastAPI) -> tuple[MCPServer, Any]:
    """Create the embedded MCPServer wired directly to app.state and its Streamable HTTP app."""
    mcp_server = MCPServer(
        "desknit",
        instructions=(
            "Local control center tools for Desknit. Use propose_shell_command for any shell "
            "command; it only queues a Layer-2 approval request and never executes directly."
        ),
    )

    @mcp_server.tool()
    async def list_sections_and_actions() -> dict[str, Any]:
        """List all configured Desknit sections, quick actions, and live statuses."""
        caller = _get_caller()
        try:
            result = app.state.safe_tools.list_sections_and_actions()
        except Exception as exc:
            _record_mcp_audit(
                app,
                caller_identity=caller.identity,
                token_scope=caller.scope,
                client_ip=caller.client_ip,
                tool_name="list_sections_and_actions",
                arguments=None,
                audit_status="error",
                detail=str(exc),
            )
            raise
        _record_mcp_audit(
            app,
            caller_identity=caller.identity,
            token_scope=caller.scope,
            client_ip=caller.client_ip,
            tool_name="list_sections_and_actions",
            arguments=None,
            audit_status="ok",
        )
        return result

    @mcp_server.tool()
    async def run_action(action_id: int) -> dict[str, Any]:
        """Start a configured Desknit quick action by its numeric ID."""
        caller = _get_caller()
        args = {"action_id": action_id}
        try:
            result = await app.state.safe_tools.run_action(action_id)
        except Exception as exc:
            _record_mcp_audit(
                app,
                caller_identity=caller.identity,
                token_scope=caller.scope,
                client_ip=caller.client_ip,
                tool_name="run_action",
                arguments=args,
                audit_status="error",
                detail=str(exc),
            )
            raise
        _record_mcp_audit(
            app,
            caller_identity=caller.identity,
            token_scope=caller.scope,
            client_ip=caller.client_ip,
            tool_name="run_action",
            arguments=args,
            audit_status="ok",
        )
        return result

    @mcp_server.tool()
    async def stop_action(action_id: int) -> dict[str, Any]:
        """Stop a running Desknit quick action by its numeric ID."""
        caller = _get_caller()
        args = {"action_id": action_id}
        try:
            result = await app.state.safe_tools.stop_action(action_id)
        except Exception as exc:
            _record_mcp_audit(
                app,
                caller_identity=caller.identity,
                token_scope=caller.scope,
                client_ip=caller.client_ip,
                tool_name="stop_action",
                arguments=args,
                audit_status="error",
                detail=str(exc),
            )
            raise
        _record_mcp_audit(
            app,
            caller_identity=caller.identity,
            token_scope=caller.scope,
            client_ip=caller.client_ip,
            tool_name="stop_action",
            arguments=args,
            audit_status="ok",
        )
        return result

    @mcp_server.tool()
    async def get_action_logs(action_id: int, tail: int = 50) -> dict[str, Any]:
        """Fetch recent stdout/stderr log lines for a Desknit quick action."""
        caller = _get_caller()
        clamped_tail = _clamp(tail, _MIN_LOG_TAIL, _MAX_LOG_TAIL)
        args = {"action_id": action_id, "tail": clamped_tail}
        try:
            result = app.state.safe_tools.get_action_logs(action_id, tail=clamped_tail)
        except Exception as exc:
            _record_mcp_audit(
                app,
                caller_identity=caller.identity,
                token_scope=caller.scope,
                client_ip=caller.client_ip,
                tool_name="get_action_logs",
                arguments=args,
                audit_status="error",
                detail=str(exc),
            )
            raise
        _record_mcp_audit(
            app,
            caller_identity=caller.identity,
            token_scope=caller.scope,
            client_ip=caller.client_ip,
            tool_name="get_action_logs",
            arguments=args,
            audit_status="ok",
        )
        return result

    @mcp_server.tool()
    async def get_system_health() -> dict[str, Any]:
        """Return host CPU, memory, disk, and temperature health metrics."""
        caller = _get_caller()
        try:
            result = app.state.safe_tools.get_system_health()
        except Exception as exc:
            _record_mcp_audit(
                app,
                caller_identity=caller.identity,
                token_scope=caller.scope,
                client_ip=caller.client_ip,
                tool_name="get_system_health",
                arguments=None,
                audit_status="error",
                detail=str(exc),
            )
            raise
        _record_mcp_audit(
            app,
            caller_identity=caller.identity,
            token_scope=caller.scope,
            client_ip=caller.client_ip,
            tool_name="get_system_health",
            arguments=None,
            audit_status="ok",
        )
        return result

    @mcp_server.tool()
    async def fs_task(operation: str, path: str, content: str | None = None) -> dict[str, Any]:
        """Perform a sandboxed filesystem task (list_dir, create_dir, read_file, write_file)."""
        caller = _get_caller()
        # Omit raw file content from audit rows to avoid bloating SQLite.
        args = {"operation": operation, "path": path}
        if caller.scope == "remote":
            detail = "Remote token is not permitted to perform fs_task"
            _record_mcp_audit(
                app,
                caller_identity=caller.identity,
                token_scope=caller.scope,
                client_ip=caller.client_ip,
                tool_name="fs_task",
                arguments=args,
                audit_status="denied",
                detail=detail,
            )
            # Raise ToolError so mcp 2.x surfaces the exact denial message instead of masking it.
            raise ToolError(detail)

        safe_tools = app.state.safe_tools
        try:
            if operation == "list_dir":
                result = safe_tools.list_dir(path)
            elif operation == "create_dir":
                result = safe_tools.create_dir(path)
            elif operation == "read_file":
                result = safe_tools.read_file(path)
            elif operation == "write_file":
                if content is None:
                    raise ValueError("content is required for write_file")
                result = safe_tools.write_file(path, content)
            else:
                raise ValueError(f"Unsupported fs operation: {operation}")
        except PermissionError as exc:
            _record_mcp_audit(
                app,
                caller_identity=caller.identity,
                token_scope=caller.scope,
                client_ip=caller.client_ip,
                tool_name="fs_task",
                arguments=args,
                audit_status="denied",
                detail=str(exc),
            )
            raise
        except Exception as exc:
            _record_mcp_audit(
                app,
                caller_identity=caller.identity,
                token_scope=caller.scope,
                client_ip=caller.client_ip,
                tool_name="fs_task",
                arguments=args,
                audit_status="error",
                detail=str(exc),
            )
            raise

        _record_mcp_audit(
            app,
            caller_identity=caller.identity,
            token_scope=caller.scope,
            client_ip=caller.client_ip,
            tool_name="fs_task",
            arguments=args,
            audit_status="ok",
        )
        return result

    @mcp_server.tool()
    async def propose_shell_command(
        command: str,
        cwd: str,
        reason: str = "",
        requires_sudo: bool = False,
    ) -> dict[str, Any]:
        """Queue a Layer-2 approval request for a shell command. Never executes directly."""
        caller = _get_caller()
        args = {"command": command, "cwd": cwd, "requires_sudo": requires_sudo}
        try:
            result = app.state.approval_queue.propose_shell_command(
                command=command,
                cwd=cwd,
                reason=reason,
                requires_sudo=requires_sudo,
                requester=caller.identity,
            )
        except Exception as exc:
            _record_mcp_audit(
                app,
                caller_identity=caller.identity,
                token_scope=caller.scope,
                client_ip=caller.client_ip,
                tool_name="propose_shell_command",
                arguments=args,
                audit_status="error",
                detail=str(exc),
            )
            raise
        _record_mcp_audit(
            app,
            caller_identity=caller.identity,
            token_scope=caller.scope,
            client_ip=caller.client_ip,
            tool_name="propose_shell_command",
            arguments=args,
            audit_status="ok",
        )
        return result

    @mcp_server.tool()
    async def local_llm_complete(
        prompt: str,
        system_prompt: str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> dict[str, Any]:
        """Call Desknit's local or configured LLM worker respecting OFF/IDLE/Auto-Wake."""
        caller = _get_caller()
        args = {
            "has_prompt": bool(prompt),
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        llm_caller = "remote_agent" if caller.scope == "remote" else "local_agent"
        try:
            result = await app.state.llm_manager.complete(
                prompt=prompt,
                system_prompt=system_prompt,
                temperature=temperature,
                max_tokens=max_tokens,
                caller=llm_caller,
            )
        except Exception as exc:
            _record_mcp_audit(
                app,
                caller_identity=caller.identity,
                token_scope=caller.scope,
                client_ip=caller.client_ip,
                tool_name="local_llm_complete",
                arguments=args,
                audit_status="error",
                detail=str(exc),
            )
            raise
        _record_mcp_audit(
            app,
            caller_identity=caller.identity,
            token_scope=caller.scope,
            client_ip=caller.client_ip,
            tool_name="local_llm_complete",
            arguments=args,
            audit_status="ok",
        )
        return result

    mcp_http_app = mcp_server.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=True,
        json_response=True,
    )
    return mcp_server, mcp_http_app


def _resolve_stdio_connection(
    base_url: str | None,
    token: str | None,
) -> tuple[str, str]:
    resolved_url = (
        base_url
        or os.environ.get("DESKNIT_URL")
        or os.environ.get("TETHER_URL")
        or f"http://{HOST}:{PORT}"
    ).rstrip("/")
    resolved_token = (
        token or os.environ.get("DESKNIT_API_TOKEN") or os.environ.get("TETHER_API_TOKEN")
    )
    if not resolved_token:
        resolved_token = TokenManager(SecretsStore()).get_token("local")
    return resolved_url, resolved_token


async def _stdio_request(
    base_url: str,
    token: str,
    method: str,
    path: str,
    *,
    json_body: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    headers = {"X-Desknit-Token": token}
    try:
        async with httpx.AsyncClient(
            base_url=base_url,
            headers=headers,
            trust_env=False,
            timeout=_STDIO_TIMEOUT_SEC,
        ) as client:
            response = await client.request(method, path, json=json_body, params=params)
    except httpx.ConnectError as exc:
        raise RuntimeError(
            f"Cannot reach Desknit daemon at {base_url}. "
            "Start Desknit first (`python -m backend.main`) and retry."
        ) from exc
    except httpx.TimeoutException as exc:
        raise RuntimeError(f"Request to Desknit daemon timed out: {method} {path}") from exc

    if response.status_code >= 400:
        detail = response.text
        try:
            data = response.json()
            if isinstance(data, dict) and data.get("detail"):
                detail = str(data["detail"])
        except ValueError:
            pass
        raise RuntimeError(f"Desknit API error ({response.status_code}): {detail}")

    data = response.json()
    if isinstance(data, dict):
        return data
    return {"result": data}


def build_stdio_mcp_server(
    base_url: str | None = None,
    token: str | None = None,
) -> MCPServer:
    """Create the standalone stdio MCPServer forwarding tool calls to Desknit's HTTP API."""
    resolved_url, resolved_token = _resolve_stdio_connection(base_url, token)
    mcp_server = MCPServer(
        "desknit",
        instructions=(
            "Stdio MCP bridge to the running Desknit daemon. Use propose_shell_command for any "
            "shell command; it only queues a Layer-2 approval request and never executes directly."
        ),
    )

    @mcp_server.tool()
    async def list_sections_and_actions() -> dict[str, Any]:
        """List all configured Desknit sections, quick actions, and live statuses."""
        return await _stdio_request(resolved_url, resolved_token, "GET", "/api/v1/agent/actions")

    @mcp_server.tool()
    async def run_action(action_id: int) -> dict[str, Any]:
        """Start a configured Desknit quick action by its numeric ID."""
        return await _stdio_request(
            resolved_url,
            resolved_token,
            "POST",
            f"/api/v1/agent/actions/{action_id}/run",
        )

    @mcp_server.tool()
    async def stop_action(action_id: int) -> dict[str, Any]:
        """Stop a running Desknit quick action by its numeric ID."""
        return await _stdio_request(
            resolved_url,
            resolved_token,
            "POST",
            f"/api/v1/agent/actions/{action_id}/stop",
        )

    @mcp_server.tool()
    async def get_action_logs(action_id: int, tail: int = 50) -> dict[str, Any]:
        """Fetch recent stdout/stderr log lines for a Desknit quick action."""
        clamped_tail = _clamp(tail, _MIN_LOG_TAIL, _MAX_LOG_TAIL)
        return await _stdio_request(
            resolved_url,
            resolved_token,
            "GET",
            f"/api/v1/agent/actions/{action_id}/logs",
            params={"tail": clamped_tail},
        )

    @mcp_server.tool()
    async def get_system_health() -> dict[str, Any]:
        """Return host CPU, memory, disk, and temperature health metrics."""
        return await _stdio_request(resolved_url, resolved_token, "GET", "/api/v1/agent/health")

    @mcp_server.tool()
    async def fs_task(operation: str, path: str, content: str | None = None) -> dict[str, Any]:
        """Perform a sandboxed filesystem task (list_dir, create_dir, read_file, write_file)."""
        body: dict[str, Any] = {"operation": operation, "path": path}
        if content is not None:
            body["content"] = content
        return await _stdio_request(
            resolved_url,
            resolved_token,
            "POST",
            "/api/v1/agent/fs",
            json_body=body,
        )

    @mcp_server.tool()
    async def propose_shell_command(
        command: str,
        cwd: str,
        reason: str = "",
        requires_sudo: bool = False,
    ) -> dict[str, Any]:
        """Queue a Layer-2 approval request for a shell command. Never executes directly."""
        return await _stdio_request(
            resolved_url,
            resolved_token,
            "POST",
            "/api/v1/agent/propose",
            json_body={
                "command": command,
                "cwd": cwd,
                "reason": reason,
                "requires_sudo": requires_sudo,
            },
        )

    @mcp_server.tool()
    async def local_llm_complete(
        prompt: str,
        system_prompt: str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> dict[str, Any]:
        """Call Desknit's local or configured LLM worker respecting OFF/IDLE/Auto-Wake."""
        body: dict[str, Any] = {"prompt": prompt}
        if system_prompt is not None:
            body["system_prompt"] = system_prompt
        if temperature is not None:
            body["temperature"] = temperature
        if max_tokens is not None:
            body["max_tokens"] = max_tokens
        return await _stdio_request(
            resolved_url,
            resolved_token,
            "POST",
            "/api/v1/llm/complete",
            json_body=body,
        )

    return mcp_server


def main() -> None:
    """Run the standalone stdio MCP server entrypoint."""
    build_stdio_mcp_server().run(transport="stdio")


if __name__ == "__main__":
    main()
