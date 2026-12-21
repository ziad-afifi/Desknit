"""Integration tests for Desknit Phase 3 Approvals REST API and /ws/status broadcasts."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import httpx
from fastapi.testclient import TestClient

from backend.main import create_app


def _make_client(
    tmp_path: Path,
    *,
    ollama_handler=None,
) -> TestClient:
    ollama_transport = (
        httpx.MockTransport(ollama_handler) if ollama_handler is not None else None
    )
    app = create_app(
        db_path=tmp_path / "test.db",
        secrets_path=tmp_path / "secrets.json",
        ollama_transport=ollama_transport,
    )
    return TestClient(app)


def _ollama_tool_then_reply(
    tool_name: str,
    tool_arguments: dict,
    final_reply: str = "Queued for your approval.",
):
    """Build a mock Ollama handler that emits one tool call, then a final text reply."""
    chat_calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "desknit-worker"}]})
        if request.url.path == "/api/generate":
            return httpx.Response(200, json={"done": True})
        if request.url.path == "/api/chat":
            chat_calls["count"] += 1
            if chat_calls["count"] == 1:
                return httpx.Response(
                    200,
                    json={
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {
                                    "function": {
                                        "name": tool_name,
                                        "arguments": tool_arguments,
                                    }
                                }
                            ],
                        },
                        "done": True,
                    },
                )
            body = json.loads(request.content.decode("utf-8"))
            assert any(m.get("role") == "tool" for m in body.get("messages", []))
            return httpx.Response(
                200,
                json={
                    "message": {
                        "role": "assistant",
                        "content": final_reply,
                    },
                    "done": True,
                },
            )
        raise AssertionError(f"Unexpected Ollama request: {request.method} {request.url}")

    return handler


def test_list_approvals_initially_empty_and_ws_snapshot_includes_count(
    tmp_path: Path,
) -> None:
    with _make_client(tmp_path) as client:
        resp = client.get("/api/approvals")
        assert resp.status_code == 200
        assert resp.json() == {"approvals": [], "pending_count": 0}

        with client.websocket_connect("/ws/status") as status_ws:
            snapshot = status_ws.receive_json()
            assert snapshot["type"] == "snapshot"
            assert "statuses" in snapshot
            assert "active_action_ids" in snapshot
            assert snapshot["pending_approvals"] == 0


def _next_event_of_type(
    status_ws: Any, event_type: str, *, max_events: int = 10
) -> dict[str, Any]:
    """Read WS events until the requested type arrives, skipping unrelated broadcasts."""
    for _ in range(max_events):
        event = status_ws.receive_json()
        if event.get("type") == event_type:
            return event
    raise AssertionError(f"Did not receive '{event_type}' within {max_events} WS events")


def test_propose_shell_command_queues_broadcasts_approves_and_prevents_double_exec(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    marker = workspace / "ran.txt"
    cmd = (
        f'"{sys.executable}" -c '
        f"\"from pathlib import Path; Path(r'{marker}').write_text('yes'); print('approved-ok')\""
    )
    handler = _ollama_tool_then_reply(
        "propose_shell_command",
        {
            "command": cmd,
            "cwd": str(workspace),
            "reason": "Verify approved shell execution",
        },
    )

    with _make_client(tmp_path, ollama_handler=handler) as client:
        upd = client.patch("/api/llm/settings", json={"allowed_roots": [str(workspace)]})
        assert upd.status_code == 200

        with client.websocket_connect("/ws/status") as status_ws:
            snapshot = status_ws.receive_json()
            assert snapshot["type"] == "snapshot"
            assert snapshot["pending_approvals"] == 0

            chat_resp = client.post("/api/chat/send", json={"message": "run test command"})
            assert chat_resp.status_code == 200
            assert not marker.exists()

            created_event = status_ws.receive_json()
            assert created_event["type"] == "approval_created"
            assert created_event["pending_count"] == 1
            approval_id = created_event["approval"]["id"]
            assert created_event["approval"]["status"] == "PENDING"

            list_resp = client.get("/api/approvals?status=PENDING")
            assert list_resp.status_code == 200
            list_data = list_resp.json()
            assert list_data["pending_count"] == 1
            assert len(list_data["approvals"]) == 1
            assert list_data["approvals"][0]["id"] == approval_id

            detail_resp = client.get(f"/api/approvals/{approval_id}")
            assert detail_resp.status_code == 200
            assert detail_resp.json()["approval"]["status"] == "PENDING"
            assert detail_resp.json()["pending_count"] == 1

            approve_resp = client.post(f"/api/approvals/{approval_id}/approve")
            assert approve_resp.status_code == 200
            approve_data = approve_resp.json()
            assert approve_data["pending_count"] == 0
            approved = approve_data["approval"]
            assert approved["status"] == "EXECUTED"
            assert approved["returncode"] == 0
            assert "approved-ok" in approved["output"]
            assert marker.exists()

            updated_event = _next_event_of_type(status_ws, "approval_updated")
            assert updated_event["type"] == "approval_updated"
            assert updated_event["pending_count"] == 0
            assert updated_event["approval"]["id"] == approval_id
            assert updated_event["approval"]["status"] == "EXECUTED"

        # Double approve and post-execution reject must return 409 Conflict.
        assert client.post(f"/api/approvals/{approval_id}/approve").status_code == 409
        assert client.post(f"/api/approvals/{approval_id}/reject").status_code == 409


def test_reject_pending_delete_path_keeps_file_on_disk(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target_file = workspace / "keep-me.txt"
    target_file.write_text("important", encoding="utf-8")

    handler = _ollama_tool_then_reply(
        "delete_path",
        {"path": str(target_file), "reason": "Cleanup test"},
    )

    with _make_client(tmp_path, ollama_handler=handler) as client:
        upd = client.patch("/api/llm/settings", json={"allowed_roots": [str(workspace)]})
        assert upd.status_code == 200

        chat_resp = client.post("/api/chat/send", json={"message": "delete keep-me.txt"})
        assert chat_resp.status_code == 200
        assert target_file.exists()

        pending = client.get("/api/approvals?status=PENDING").json()
        assert pending["pending_count"] == 1
        approval_id = pending["approvals"][0]["id"]

        reject_resp = client.post(f"/api/approvals/{approval_id}/reject")
        assert reject_resp.status_code == 200
        reject_data = reject_resp.json()
        assert reject_data["pending_count"] == 0
        assert reject_data["approval"]["status"] == "REJECTED"
        assert target_file.exists()


def test_unknown_id_returns_404_and_invalid_status_returns_400(tmp_path: Path) -> None:
    with _make_client(tmp_path) as client:
        assert client.get("/api/approvals/9999").status_code == 404
        assert client.post("/api/approvals/9999/approve").status_code == 404
        assert client.post("/api/approvals/9999/reject").status_code == 404
        assert client.get("/api/approvals?status=BOGUS").status_code == 400
