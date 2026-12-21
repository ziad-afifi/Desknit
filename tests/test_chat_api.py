"""Integration tests for Desknit Phase 2 chat, pinned memory, and LLM settings API."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from backend.config import MAX_PINNED_MESSAGES
from backend.main import create_app


def _make_client(
    tmp_path: Path,
    *,
    ollama_handler=None,
    external_handler=None,
) -> TestClient:
    ollama_transport = (
        httpx.MockTransport(ollama_handler) if ollama_handler is not None else None
    )
    external_transport = (
        httpx.MockTransport(external_handler) if external_handler is not None else None
    )
    app = create_app(
        db_path=tmp_path / "test.db",
        secrets_path=tmp_path / "secrets.json",
        ollama_transport=ollama_transport,
        external_transport=external_transport,
    )
    return TestClient(app)


def test_initial_llm_status_is_idle_without_api_key(tmp_path: Path) -> None:
    with _make_client(tmp_path) as client:
        resp = client.get("/api/llm/status")
        assert resp.status_code == 200
        data = resp.json()
        assert data["state"] == "IDLE"
        assert data["provider_mode"] == "ollama"
        assert data["llm_enabled"] is True
        assert data["has_api_key"] is False
        assert data["masked_api_key"] is None


def test_toggle_off_blocks_wake_and_chat_with_llm_disabled(tmp_path: Path) -> None:
    unload_calls: list[dict] = []

    def ollama_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/generate":
            unload_calls.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"done": True})
        raise AssertionError(f"Unexpected Ollama request: {request.method} {request.url}")

    with _make_client(tmp_path, ollama_handler=ollama_handler) as client:
        toggle_resp = client.post("/api/llm/toggle", json={"enabled": False})
        assert toggle_resp.status_code == 200
        assert toggle_resp.json()["state"] == "OFF"
        assert len(unload_calls) == 1
        assert unload_calls[0]["keep_alive"] == 0

        wake_resp = client.post("/api/llm/wake")
        assert wake_resp.status_code == 503
        assert wake_resp.json()["error_code"] == "LLM_DISABLED"

        chat_resp = client.post("/api/chat/send", json={"message": "hello"})
        assert chat_resp.status_code == 503
        assert chat_resp.json()["error_code"] == "LLM_DISABLED"


def test_toggle_on_and_wake_transitions_idle_to_active(tmp_path: Path) -> None:
    def ollama_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/generate":
            return httpx.Response(200, json={"done": True})
        raise AssertionError(f"Unexpected Ollama request: {request.method} {request.url}")

    with _make_client(tmp_path, ollama_handler=ollama_handler) as client:
        off_resp = client.post("/api/llm/toggle", json={"enabled": False})
        assert off_resp.status_code == 200
        assert off_resp.json()["state"] == "OFF"

        on_resp = client.post("/api/llm/toggle", json={"enabled": True})
        assert on_resp.status_code == 200
        assert on_resp.json()["state"] == "IDLE"

        wake_resp = client.post("/api/llm/wake")
        assert wake_resp.status_code == 200
        assert wake_resp.json()["state"] == "ACTIVE"


def test_settings_switch_to_external_masks_and_clears_secret(tmp_path: Path) -> None:
    raw_secret = "sk-test-super-secret-value-9876"
    db_path = tmp_path / "test.db"
    unload_calls: list[dict] = []

    def ollama_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/generate":
            unload_calls.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"done": True})
        return httpx.Response(200, json={"models": []})

    with _make_client(tmp_path, ollama_handler=ollama_handler) as client:
        bad_resp = client.patch("/api/llm/settings", json={"provider_mode": "invalid-mode"})
        assert bad_resp.status_code == 400

        patch_resp = client.patch(
            "/api/llm/settings",
            json={
                "provider_mode": "external",
                "external_provider_label": "OpenRouter",
                "external_base_url": "https://example.invalid/v1",
                "external_model_name": "qwen/test-model",
                "external_api_key": raw_secret,
            },
        )
        assert patch_resp.status_code == 200
        data = patch_resp.json()
        assert data["state"] == "API: READY"
        assert data["provider_mode"] == "external"
        assert data["has_api_key"] is True
        assert data["masked_api_key"] == "sk-...9876"
        assert raw_secret not in patch_resp.text

        # Confirm the raw API key never touched SQLite app_settings.
        conn = sqlite3.connect(db_path)
        try:
            rows = conn.execute("SELECT key, value_json FROM app_settings").fetchall()
        finally:
            conn.close()
        serialized = json.dumps(rows)
        assert raw_secret not in serialized
        assert "external_api_key" not in serialized

        # Clearing the key removes it from SecretsStore and status.
        clear_resp = client.patch("/api/llm/settings", json={"clear_api_key": True})
        assert clear_resp.status_code == 200
        cleared = clear_resp.json()
        assert cleared["has_api_key"] is False
        assert cleared["masked_api_key"] is None

        # Explicitly passing llm_enabled=False unloads Ollama cleanly when in ollama mode.
        switch_back = client.patch(
            "/api/llm/settings",
            json={"provider_mode": "ollama", "llm_enabled": False},
        )
        assert switch_back.status_code == 200
        assert switch_back.json()["state"] == "OFF"
        assert len(unload_calls) == 1
        assert unload_calls[0]["keep_alive"] == 0


def test_chat_send_executes_tool_call_and_persists_history(tmp_path: Path) -> None:
    call_count = 0

    def ollama_handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        if request.url.path != "/api/chat":
            raise AssertionError(f"Unexpected Ollama request: {request.method} {request.url}")
        call_count += 1
        if call_count == 1:
            return httpx.Response(
                200,
                json={
                    "model": "desknit-worker",
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "tc_1",
                                "function": {"name": "get_system_health", "arguments": {}},
                            }
                        ],
                    },
                },
            )
        return httpx.Response(
            200,
            json={
                "model": "desknit-worker",
                "message": {
                    "role": "assistant",
                    "content": "System health checked successfully.",
                },
            },
        )

    with _make_client(tmp_path, ollama_handler=ollama_handler) as client:
        bad_chat = client.post("/api/chat/send", json={"message": "   "})
        assert bad_chat.status_code == 400

        resp = client.post("/api/chat/send", json={"message": "Check system health"})
        assert resp.status_code == 200
        data = resp.json()
        assert data["assistant_message"]["content"] == "System health checked successfully."
        assert len(data["tool_traces"]) == 1
        trace = data["tool_traces"][0]
        assert trace["name"] == "get_system_health"
        assert trace["ok"] is True
        assert "cpu_percent" in trace["result"]
        assert data["pinned_count"] == 0
        assert data["max_pinned"] == MAX_PINNED_MESSAGES

        history_resp = client.get("/api/chat/messages")
        assert history_resp.status_code == 200
        history = history_resp.json()
        assert len(history["messages"]) == 2
        assert history["messages"][0]["role"] == "user"
        assert history["messages"][0]["content"] == "Check system health"
        assert history["messages"][1]["role"] == "assistant"
        assert history["messages"][1]["tool_calls"] is not None
        assert history["pinned_count"] == 0
        assert history["max_pinned"] == MAX_PINNED_MESSAGES


def test_pin_unpin_limit_and_clear_chat_messages(tmp_path: Path) -> None:
    def ollama_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/chat":
            return httpx.Response(
                200,
                json={
                    "model": "desknit-worker",
                    "message": {"role": "assistant", "content": "Ack."},
                },
            )
        raise AssertionError(f"Unexpected Ollama request: {request.method} {request.url}")

    with _make_client(tmp_path, ollama_handler=ollama_handler) as client:
        # 3 chat turns create 6 persisted messages (3 user + 3 assistant).
        for idx in range(3):
            send_resp = client.post("/api/chat/send", json={"message": f"msg {idx}"})
            assert send_resp.status_code == 200

        messages = client.get("/api/chat/messages").json()["messages"]
        assert len(messages) == 6

        missing_pin = client.post("/api/chat/messages/99999/pin")
        assert missing_pin.status_code == 404
        missing_unpin = client.delete("/api/chat/messages/99999/pin")
        assert missing_unpin.status_code == 404

        for expected_count, msg in enumerate(messages[:5], start=1):
            pin_resp = client.post(f"/api/chat/messages/{msg['id']}/pin")
            assert pin_resp.status_code == 200
            body = pin_resp.json()
            assert body["message"]["is_pinned"] is True
            assert body["pinned_count"] == expected_count
            assert body["max_pinned"] == MAX_PINNED_MESSAGES

        sixth_resp = client.post(f"/api/chat/messages/{messages[5]['id']}/pin")
        assert sixth_resp.status_code == 409

        unpin_resp = client.delete(f"/api/chat/messages/{messages[0]['id']}/pin")
        assert unpin_resp.status_code == 200
        assert unpin_resp.json()["message"]["is_pinned"] is False
        assert unpin_resp.json()["pinned_count"] == 4

        # Clear unpinned messages only: 4 pinned remain, 2 unpinned removed.
        clear_unpinned = client.delete("/api/chat/messages")
        assert clear_unpinned.status_code == 200
        assert clear_unpinned.json()["deleted"] == 2
        assert clear_unpinned.json()["pinned_count"] == 4
        assert len(client.get("/api/chat/messages").json()["messages"]) == 4

        # Clear including pinned removes everything.
        clear_all = client.delete("/api/chat/messages?include_pinned=true")
        assert clear_all.status_code == 200
        assert clear_all.json()["deleted"] == 4
        assert clear_all.json()["pinned_count"] == 0
        assert client.get("/api/chat/messages").json()["messages"] == []
