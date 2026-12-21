"""Tests for MCP Streamable HTTP (/mcp), isolated remote listener, LAN auth, and TunnelManager."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from backend.config import LAN_SESSION_COOKIE_NAME
from backend.lan_manager import LANAuthASGIWrapper, LANManager
from backend.main import create_app
from backend.tunnel_manager import TunnelManager, create_remote_agent_app

_EXPECTED_MCP_TOOLS = {
    "list_sections_and_actions",
    "run_action",
    "stop_action",
    "get_action_logs",
    "get_system_health",
    "fs_task",
    "propose_shell_command",
    "local_llm_complete",
}


class _FakeServer:
    """Minimal uvicorn.Server stand-in for socket-free LANManager/TunnelManager tests."""

    def __init__(self, asgi_app: Any, host: str, port: int) -> None:
        self.asgi_app = asgi_app
        self.host = host
        self.port = port
        self.started = False
        self.should_exit = False
        self.stopped = False

    async def serve(self) -> None:
        self.started = True
        while not self.should_exit:
            await asyncio.sleep(0.01)
        self.stopped = True


class _FakeStream:
    def __init__(self, lines: list[bytes]) -> None:
        self._lines = list(lines)

    async def readline(self) -> bytes:
        await asyncio.sleep(0.005)
        if self._lines:
            return self._lines.pop(0)
        return b""


class _FakeProcess:
    def __init__(self, *, stdout_lines: list[bytes] = (), stderr_lines: list[bytes] = ()) -> None:
        self.pid = 424242
        self.returncode: int | None = None
        self.stdout = _FakeStream(list(stdout_lines))
        self.stderr = _FakeStream(list(stderr_lines))


class _FakeOSAdapter:
    def __init__(self) -> None:
        self.killed_procs: list[Any] = []

    async def kill_process_tree(self, proc: Any, timeout: float = 5.0) -> None:
        self.killed_procs.append(proc)
        proc.returncode = 0


def _make_test_app(tmp_path: Path):
    return create_app(
        db_path=tmp_path / "test.db",
        secrets_path=tmp_path / "secrets.json",
        tldr_cache_dir=tmp_path / "tldr",
    )


def _mcp_post(
    client: TestClient,
    payload: dict[str, Any],
    *,
    token: str | None = None,
    path: str = "/mcp",
) -> httpx.Response:
    headers = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }
    if token is not None:
        headers["X-Desknit-Token"] = token
    return client.post(path, headers=headers, json=payload)


def _initialize_mcp(client: TestClient, token: str) -> httpx.Response:
    return _mcp_post(
        client,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "pytest", "version": "1.0"},
            },
        },
        token=token,
    )


def _parse_tool_result(resp: httpx.Response) -> dict[str, Any]:
    body = resp.json()
    assert "result" in body, f"Expected JSON-RPC result, got: {body}"
    return body["result"]


def test_mcp_streamable_http_auth_and_tools(tmp_path: Path) -> None:
    app = _make_test_app(tmp_path)
    with TestClient(app, base_url="http://127.0.0.1:7740") as client:
        app.state.db.update_llm_settings({"allowed_roots": [str(tmp_path)]})
        # Missing token -> 401 + denied audit log
        missing_resp = _mcp_post(
            client,
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            token=None,
        )
        assert missing_resp.status_code == 401
        denied_logs = app.state.db.list_audit_logs(status="denied")
        assert any(log["endpoint_or_tool"] == "mcp:auth" for log in denied_logs)

        # Invalid token -> 401
        bad_resp = _mcp_post(
            client,
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            token="dsk_invalid_token",
        )
        assert bad_resp.status_code == 401

        local_token = app.state.token_manager.get_token("local")
        remote_token = app.state.token_manager.get_token("remote")

        # Valid local token: initialize + tools/list returns all 8 tools (including /mcp/ no-307)
        init_resp = _initialize_mcp(client, local_token)
        assert init_resp.status_code == 200
        assert init_resp.json()["result"]["serverInfo"]["name"] == "desknit"

        list_resp = _mcp_post(
            client,
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            token=local_token,
            path="/mcp/",
        )
        assert list_resp.status_code == 200
        tool_names = {tool["name"] for tool in list_resp.json()["result"]["tools"]}
        assert tool_names == _EXPECTED_MCP_TOOLS

        # Call get_system_health with local token
        health_resp = _mcp_post(
            client,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "get_system_health", "arguments": {}},
            },
            token=local_token,
        )
        assert health_resp.status_code == 200
        health_result = _parse_tool_result(health_resp)
        assert health_result.get("isError") is not True

        # Call propose_shell_command -> queues PENDING without executing
        marker = tmp_path / "should_not_exist.txt"
        propose_resp = _mcp_post(
            client,
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "propose_shell_command",
                    "arguments": {
                        "command": f"touch {marker}",
                        "cwd": str(tmp_path),
                        "reason": "test proposal",
                    },
                },
            },
            token=local_token,
        )
        assert propose_resp.status_code == 200
        propose_result = _parse_tool_result(propose_resp)
        assert propose_result.get("isError") is not True
        approval_payload = json.loads(propose_result["content"][0]["text"])
        assert approval_payload["status"] == "pending_approval"
        assert approval_payload["approval"]["status"] == "PENDING"
        assert approval_payload["approval"]["requester"] == "Local Agent"
        assert not marker.exists()

        # Verify mcp:* audit logs recorded
        all_logs = app.state.db.list_audit_logs(limit=50)
        endpoints = {log["endpoint_or_tool"] for log in all_logs}
        assert "mcp:get_system_health" in endpoints
        assert "mcp:propose_shell_command" in endpoints

        # Remote token: get_system_health allowed, fs_task denied + audited
        rem_health = _mcp_post(
            client,
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "get_system_health", "arguments": {}},
            },
            token=remote_token,
        )
        assert rem_health.status_code == 200
        assert _parse_tool_result(rem_health).get("isError") is not True

        rem_fs = _mcp_post(
            client,
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {
                    "name": "fs_task",
                    "arguments": {"operation": "list_dir", "path": str(tmp_path)},
                },
            },
            token=remote_token,
        )
        assert rem_fs.status_code == 200
        fs_result = _parse_tool_result(rem_fs)
        assert fs_result.get("isError") is True
        assert "not permitted" in fs_result["content"][0]["text"].lower()

        denied_after = app.state.db.list_audit_logs(status="denied", limit=50)
        assert any(
            log["endpoint_or_tool"] == "mcp:fs_task" and log["token_scope"] == "remote"
            for log in denied_after
        )


def test_isolated_remote_agent_app_rbac(tmp_path: Path) -> None:
    parent_app = _make_test_app(tmp_path)
    with TestClient(parent_app, base_url="http://127.0.0.1:7740"):
        parent_app.state.db.update_llm_settings({"allowed_roots": [str(tmp_path)]})
        remote_asgi = create_remote_agent_app(parent_app)
        with TestClient(remote_asgi, base_url="http://127.0.0.1:7741") as remote_client:
            # Health check exposed on isolated listener
            health = remote_client.get("/api/health")
            assert health.status_code == 200
            assert health.json() == {"status": "ok", "listener": "remote"}

            # Desktop/admin/MCP routes must NOT exist on isolated remote app
            assert remote_client.get("/").status_code == 404
            assert remote_client.post("/api/approvals/1/approve").status_code == 404
            assert remote_client.get("/api/llm/settings").status_code == 404
            assert remote_client.get("/api/tokens").status_code == 404
            assert remote_client.get("/api/network/status").status_code == 404
            assert remote_client.post("/mcp").status_code == 404

            local_token = parent_app.state.token_manager.get_token("local")
            remote_token = parent_app.state.token_manager.get_token("remote")

            # Leaked local_api_token rejected on remote listener with 403
            leaked = remote_client.get(
                "/api/v1/agent/health",
                headers={"X-Desknit-Token": local_token},
            )
            assert leaked.status_code == 403

            # Remote token allowed on health and propose
            ok_health = remote_client.get(
                "/api/v1/agent/health",
                headers={"X-Desknit-Token": remote_token},
            )
            assert ok_health.status_code == 200

            ok_propose = remote_client.post(
                "/api/v1/agent/propose",
                headers={"X-Desknit-Token": remote_token},
                json={"command": "echo hi", "cwd": str(tmp_path), "reason": "remote check"},
            )
            assert ok_propose.status_code == 200
            assert ok_propose.json()["status"] == "pending_approval"
            assert ok_propose.json()["approval"]["status"] == "PENDING"
            assert ok_propose.json()["approval"]["requester"] == "Remote Agent"

            # Remote token forbidden on fs and delete
            denied_fs = remote_client.post(
                "/api/v1/agent/fs",
                headers={"X-Desknit-Token": remote_token},
                json={"operation": "list_dir", "path": str(tmp_path)},
            )
            assert denied_fs.status_code == 403

            denied_del = remote_client.post(
                "/api/v1/agent/delete",
                headers={"X-Desknit-Token": remote_token},
                json={"path": str(tmp_path / "x.txt"), "reason": "nope"},
            )
            assert denied_del.status_code == 403


def test_lan_auth_wrapper_pairing_login_and_revocation(tmp_path: Path) -> None:
    app = _make_test_app(tmp_path)

    async def _run() -> None:
        # Enter app lifespan once, matching real LANManager (which uses lifespan="off").
        async with app.router.lifespan_context(app):
            lan_auth = app.state.lan_auth_manager
            username, password = lan_auth.ensure_credentials()
            assert password is not None

            lan_asgi = LANAuthASGIWrapper(app, lan_auth)
            transport = httpx.ASGITransport(app=lan_asgi, client=("192.168.1.99", 54321))
            async with httpx.AsyncClient(
                transport=transport,
                base_url="http://192.168.1.50:7740",
            ) as lan_client:
                # Unauthenticated browser request redirects to /login
                root_resp = await lan_client.get("/", follow_redirects=False)
                assert root_resp.status_code == 302
                assert root_resp.headers["location"] == "/login"

                # Login page is accessible unauthenticated
                login_page = await lan_client.get("/login")
                assert login_page.status_code == 200

                # Unauthenticated API call returns 401 JSON
                unauth_api = await lan_client.get("/api/sections")
                assert unauth_api.status_code == 401

                # Pairing code issues HttpOnly; SameSite=Strict cookie and redirects to /
                pairing = lan_auth.create_pairing_code("http://192.168.1.50:7740")
                pair_resp = await lan_client.get(
                    f"/pair?code={pairing['code']}",
                    follow_redirects=False,
                )
                assert pair_resp.status_code == 302
                assert pair_resp.headers["location"] == "/"
                set_cookie = pair_resp.headers.get("set-cookie", "").lower()
                assert LAN_SESSION_COOKIE_NAME.lower() in set_cookie
                assert "httponly" in set_cookie
                assert "samesite=strict" in set_cookie

                # Reusing same single-use OTP returns 403
                reuse_resp = await lan_client.get(
                    f"/pair?code={pairing['code']}",
                    follow_redirects=False,
                )
                assert reuse_resp.status_code == 403

                # Even WITH valid LAN session cookie, loopback-only admin endpoints return 403
                assert (await lan_client.get("/api/tokens")).status_code == 403
                assert (await lan_client.get("/api/network/status")).status_code == 403

                # Revoking the session immediately invalidates the cookie
                active = app.state.db.list_active_lan_sessions()
                assert len(active) == 1
                assert app.state.db.revoke_lan_session(active[0]["id"]) is True
                assert (await lan_client.get("/api/sections")).status_code == 401

                # Rate limiting after 5 failed logins -> 429
                for _ in range(5):
                    bad = await lan_client.post(
                        "/api/lan/login",
                        json={"username": username, "password": "wrong-password"},
                    )
                    assert bad.status_code == 401
                limited = await lan_client.post(
                    "/api/lan/login",
                    json={"username": username, "password": password},
                )
                assert limited.status_code == 429

                # Clear failed attempts and verify valid login succeeds
                lan_auth.clear_failed_logins("192.168.1.99")
                good = await lan_client.post(
                    "/api/lan/login",
                    json={"username": username, "password": password},
                )
                assert good.status_code == 200
                assert good.json() == {"ok": True, "username": username}

    asyncio.run(_run())


def test_lan_manager_start_stop_with_mocks(tmp_path: Path) -> None:
    app = _make_test_app(tmp_path)

    async def _run() -> None:
        async with app.router.lifespan_context(app):
            created_servers: list[_FakeServer] = []

            def _factory(asgi_app: Any, host: str, port: int) -> _FakeServer:
                srv = _FakeServer(asgi_app, host, port)
                created_servers.append(srv)
                return srv

            mgr = LANManager(
                app,
                app.state.lan_auth_manager,
                port=7740,
                ip_detector=lambda: "192.168.1.42",
                server_factory=_factory,
            )
            status_on = await mgr.start()
            assert status_on["enabled"] is True
            assert status_on["lan_ip"] == "192.168.1.42"
            assert status_on["lan_url"] == "http://192.168.1.42:7740"
            assert "initial_password" in status_on
            assert len(created_servers) == 1

            status_off = await mgr.stop()
            assert status_off["enabled"] is False
            assert created_servers[0].stopped is True

    asyncio.run(_run())


def test_tunnel_manager_cloudflared_and_tailscale_mocks(tmp_path: Path) -> None:
    app = _make_test_app(tmp_path)

    async def _run() -> None:
        async with app.router.lifespan_context(app):
            fake_os = _FakeOSAdapter()
            created_servers: list[_FakeServer] = []

            def _server_factory(asgi_app: Any, host: str, port: int) -> _FakeServer:
                srv = _FakeServer(asgi_app, host, port)
                created_servers.append(srv)
                return srv

            # Default provider is cloudflared; missing binary raises clean error
            missing_mgr = TunnelManager(
                app,
                app.state.db,
                fake_os,  # type: ignore[arg-type]
                which_fn=lambda _name: None,
                server_factory=_server_factory,
                url_wait_timeout=0.2,
            )
            assert missing_mgr.get_status()["provider"] == "cloudflared"
            with pytest.raises(RuntimeError, match="cloudflared is not installed"):
                await missing_mgr.start()

            # Mocked cloudflared stderr URL discovery
            cf_proc = _FakeProcess(
                stderr_lines=[b"INF +  https://demo-test.trycloudflare.com  |\n"]
            )
            cf_argv: list[list[str]] = []

            async def _cf_launcher(argv: list[str]) -> _FakeProcess:
                cf_argv.append(argv)
                return cf_proc

            cf_mgr = TunnelManager(
                app,
                app.state.db,
                fake_os,  # type: ignore[arg-type]
                which_fn=lambda name: f"/usr/bin/{name}",
                process_launcher=_cf_launcher,
                server_factory=_server_factory,
                url_wait_timeout=1.0,
            )
            cf_status = await cf_mgr.start()
            assert cf_status["enabled"] is True
            assert cf_status["provider"] == "cloudflared"
            assert cf_status["public_url"] == "https://demo-test.trycloudflare.com"
            assert cf_argv[0][0] == "/usr/bin/cloudflared"

            stopped_cf = await cf_mgr.stop()
            assert stopped_cf["enabled"] is False
            assert stopped_cf["public_url"] is None
            assert cf_proc in fake_os.killed_procs
            assert created_servers[-1].stopped is True

            # Switch to tailscale and parse .ts.net URL (stripping trailing slash)
            ts_proc = _FakeProcess(
                stdout_lines=[b"Available on the internet: https://box.tail123.ts.net/\n"]
            )

            async def _ts_launcher(_argv: list[str]) -> _FakeProcess:
                return ts_proc

            app.state.db.update_network_settings({"tunnel_provider": "tailscale"})
            ts_mgr = TunnelManager(
                app,
                app.state.db,
                fake_os,  # type: ignore[arg-type]
                which_fn=lambda name: f"/usr/bin/{name}",
                process_launcher=_ts_launcher,
                server_factory=_server_factory,
                url_wait_timeout=1.0,
            )
            ts_status = await ts_mgr.start()
            assert ts_status["enabled"] is True
            assert ts_status["provider"] == "tailscale"
            assert ts_status["public_url"] == "https://box.tail123.ts.net"

            await ts_mgr.stop()
            assert ts_proc in fake_os.killed_procs
            assert created_servers[-1].stopped is True

    asyncio.run(_run())


def test_tunnel_manager_recent_output_and_broadcast(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _make_test_app(tmp_path)

    async def _run() -> None:
        async with app.router.lifespan_context(app):
            events: list[dict[str, Any]] = []
            orig_broadcast = app.state.process_manager.broadcast_event

            def _capture(payload: dict[str, Any]) -> None:
                events.append(payload)
                orig_broadcast(payload)

            monkeypatch.setattr(app.state.process_manager, "broadcast_event", _capture)

            fake_os = _FakeOSAdapter()

            def _server_factory(asgi_app: Any, host: str, port: int) -> _FakeServer:
                return _FakeServer(asgi_app, host, port)

            # Status message without URL is captured in recent_output
            msg_proc = _FakeProcess(
                stderr_lines=[b"Funnel is not enabled on your tailnet\n"]
            )

            async def _msg_launcher(_argv: list[str]) -> _FakeProcess:
                return msg_proc

            app.state.db.update_network_settings({"tunnel_provider": "tailscale"})
            msg_mgr = TunnelManager(
                app,
                app.state.db,
                fake_os,  # type: ignore[arg-type]
                which_fn=lambda name: f"/usr/bin/{name}",
                process_launcher=_msg_launcher,
                server_factory=_server_factory,
                url_wait_timeout=0.1,
            )
            status = await msg_mgr.start()
            assert status["enabled"] is True
            assert status["public_url"] is None
            assert "Funnel is not enabled on your tailnet" in status["recent_output"]
            assert any(e.get("type") == "tunnel_updated" for e in events)

            stopped = await msg_mgr.stop()
            assert stopped["recent_output"] == ""

            # When a URL arrives, tunnel_updated is broadcast with the stripped URL
            events.clear()
            url_proc = _FakeProcess(
                stdout_lines=[
                    b"Starting funnel...\n",
                    b"Available on the internet: https://box.tail123.ts.net/\n",
                ]
            )

            async def _url_launcher(_argv: list[str]) -> _FakeProcess:
                return url_proc

            url_mgr = TunnelManager(
                app,
                app.state.db,
                fake_os,  # type: ignore[arg-type]
                which_fn=lambda name: f"/usr/bin/{name}",
                process_launcher=_url_launcher,
                server_factory=_server_factory,
                url_wait_timeout=1.0,
            )
            url_status = await url_mgr.start()
            assert url_status["public_url"] == "https://box.tail123.ts.net"
            tunnel_events = [e for e in events if e.get("type") == "tunnel_updated"]
            assert any(
                e["tunnel"]["public_url"] == "https://box.tail123.ts.net" for e in tunnel_events
            )
            await url_mgr.stop()

    asyncio.run(_run())


def test_lan_sessions_updated_broadcast_on_lifecycle_events(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _make_test_app(tmp_path)

    async def _run() -> None:
        async with app.router.lifespan_context(app):
            events: list[dict[str, Any]] = []
            orig_broadcast = app.state.process_manager.broadcast_event

            def _capture(payload: dict[str, Any]) -> None:
                events.append(payload)
                orig_broadcast(payload)

            monkeypatch.setattr(app.state.process_manager, "broadcast_event", _capture)

            lan_auth = app.state.lan_auth_manager
            username, password = lan_auth.ensure_credentials()
            assert password is not None

            lan_asgi = LANAuthASGIWrapper(app, lan_auth)
            lan_transport = httpx.ASGITransport(app=lan_asgi, client=("192.168.1.88", 55555))
            async with httpx.AsyncClient(
                transport=lan_transport,
                base_url="http://192.168.1.50:7740",
            ) as lan_client:
                # /pair emits active_sessions == 1
                pairing = lan_auth.create_pairing_code("http://192.168.1.50:7740")
                events.clear()
                pair_resp = await lan_client.get(
                    f"/pair?code={pairing['code']}",
                    follow_redirects=False,
                )
                assert pair_resp.status_code == 302
                lan_events = [e for e in events if e.get("type") == "lan_sessions_updated"]
                assert lan_events == [{"type": "lan_sessions_updated", "active_sessions": 1}]

                # /api/lan/login emits active_sessions == 2
                events.clear()
                login_resp = await lan_client.post(
                    "/api/lan/login",
                    json={"username": username, "password": password},
                )
                assert login_resp.status_code == 200
                lan_events = [e for e in events if e.get("type") == "lan_sessions_updated"]
                assert lan_events == [{"type": "lan_sessions_updated", "active_sessions": 2}]

                # /api/lan/logout emits active_sessions == 1
                events.clear()
                logout_resp = await lan_client.post("/api/lan/logout")
                assert logout_resp.status_code == 200
                lan_events = [e for e in events if e.get("type") == "lan_sessions_updated"]
                assert lan_events == [{"type": "lan_sessions_updated", "active_sessions": 1}]

            # Loopback revoke-all emits active_sessions == 0
            local_transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 55556))
            async with httpx.AsyncClient(
                transport=local_transport,
                base_url="http://127.0.0.1:7740",
            ) as local_client:
                events.clear()
                revoke_resp = await local_client.post("/api/network/lan/sessions/revoke-all")
                assert revoke_resp.status_code == 200
                assert revoke_resp.json()["revoked_count"] == 1
                lan_events = [e for e in events if e.get("type") == "lan_sessions_updated"]
                assert lan_events == [{"type": "lan_sessions_updated", "active_sessions": 0}]

    asyncio.run(_run())


def test_lan_mutating_requests_audited_and_gets_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _make_test_app(tmp_path)

    async def _run() -> None:
        async with app.router.lifespan_context(app):
            events: list[dict[str, Any]] = []
            orig_broadcast = app.state.process_manager.broadcast_event

            def _capture(payload: dict[str, Any]) -> None:
                events.append(payload)
                orig_broadcast(payload)

            monkeypatch.setattr(app.state.process_manager, "broadcast_event", _capture)

            lan_auth = app.state.lan_auth_manager
            username, password = lan_auth.ensure_credentials()
            assert password is not None

            lan_asgi = LANAuthASGIWrapper(app, lan_auth)
            lan_transport = httpx.ASGITransport(app=lan_asgi, client=("192.168.1.77", 54322))
            async with httpx.AsyncClient(
                transport=lan_transport,
                base_url="http://192.168.1.50:7740",
            ) as lan_client:
                login_resp = await lan_client.post(
                    "/api/lan/login",
                    json={"username": username, "password": password},
                )
                assert login_resp.status_code == 200

                # Noisy GET polling should not add audit rows.
                before_logs = app.state.db.list_audit_logs(limit=100)
                get_resp = await lan_client.get("/api/sections")
                assert get_resp.status_code == 200
                assert len(app.state.db.list_audit_logs(limit=100)) == len(before_logs)

                # Allowed mutating POST logs status="ok" and broadcasts audit_log_added.
                events.clear()
                create_resp = await lan_client.post(
                    "/api/sections",
                    json={"name": "LAN Section"},
                )
                assert create_resp.status_code in {200, 201}

                # Loopback-only POST blocked from LAN logs status="denied".
                toggle_resp = await lan_client.post(
                    "/api/network/lan/toggle",
                    json={"enabled": False},
                )
                assert toggle_resp.status_code == 403

                lan_logs = [
                    log
                    for log in app.state.db.list_audit_logs(limit=100)
                    if log["caller_identity"] == "LAN User"
                ]
                create_logs = [
                    log for log in lan_logs if log["endpoint_or_tool"] == "POST /api/sections"
                ]
                assert len(create_logs) == 1
                assert create_logs[0]["status"] == "ok"
                assert create_logs[0]["token_scope"] == "lan"
                assert create_logs[0]["client_ip"] == "192.168.1.77"
                assert json.loads(create_logs[0]["arguments_json"]) == {"username": username}

                toggle_logs = [
                    log
                    for log in lan_logs
                    if log["endpoint_or_tool"] == "POST /api/network/lan/toggle"
                ]
                assert len(toggle_logs) == 1
                assert toggle_logs[0]["status"] == "denied"
                assert toggle_logs[0]["token_scope"] == "lan"
                assert toggle_logs[0]["detail"] == "HTTP 403"

                audit_events = [e for e in events if e.get("type") == "audit_log_added"]
                audit_endpoints = {e["log"]["endpoint_or_tool"] for e in audit_events}
                assert "POST /api/sections" in audit_endpoints
                assert "POST /api/network/lan/toggle" in audit_endpoints

    asyncio.run(_run())
