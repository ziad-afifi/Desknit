"""Lifecycle, context window, provider switching, and tool-loop tests for LLMManager."""

from __future__ import annotations

import json
import platform
import sys
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from backend.db import Database
from backend.llm_manager import (
    DESKNIT_SYSTEM_PROMPT,
    LLMConfigError,
    LLMDisabledError,
    LLMError,
    LLMManager,
    LLMSleepingError,
    LLMState,
    _extract_fallback_tool_calls,
    _normalize_messages_for_ollama,
    parse_keep_alive_seconds,
)
from backend.os_adapters import get_os_adapter
from backend.process_manager import ProcessManager
from backend.secrets_store import SecretsStore
from backend.tools.registry import ToolRegistry
from backend.tools.safe_tools import SafeToolExecutor


class _FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _make_harness(
    tmp_path: Path,
    *,
    clock: _FakeClock | None = None,
    ollama_handler: Any = None,
    external_handler: Any = None,
) -> tuple[Database, SecretsStore, LLMManager, _FakeClock]:
    db = Database(tmp_path / "desknit.db")
    db.init_db()
    db.update_llm_settings({"allowed_roots": [str(tmp_path)]})
    secrets_path = tmp_path / "secrets.json"
    secrets = SecretsStore(secrets_path)
    adapter = get_os_adapter()
    pm = ProcessManager(os_adapter=adapter)
    executor = SafeToolExecutor(
        db=db,
        process_manager=pm,
        os_adapter=adapter,
        secrets_path=secrets_path,
        tldr_cache_dir=tmp_path / "tldr",
    )
    registry = ToolRegistry(executor)
    fake_clock = clock or _FakeClock()
    ollama_transport = httpx.MockTransport(ollama_handler) if ollama_handler else None
    external_transport = httpx.MockTransport(external_handler) if external_handler else None
    manager = LLMManager(
        db=db,
        secrets_store=secrets,
        tool_registry=registry,
        clock=fake_clock,
        ollama_transport=ollama_transport,
        external_transport=external_transport,
    )
    return db, secrets, manager, fake_clock


def test_parse_keep_alive_seconds() -> None:
    assert parse_keep_alive_seconds("3m") == 180.0
    assert parse_keep_alive_seconds("90s") == 90.0
    assert parse_keep_alive_seconds("1h") == 3600.0
    assert parse_keep_alive_seconds("0") == 0.0
    assert parse_keep_alive_seconds(0) == 0.0
    assert parse_keep_alive_seconds("120") == 120.0
    assert parse_keep_alive_seconds("not-a-duration") == 180.0


async def test_off_state_blocks_chat_and_wake_and_unloads_ollama(tmp_path: Path) -> None:
    seen_requests: list[tuple[str, dict[str, Any]]] = []

    def ollama_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_requests.append((request.url.path, body))
        return httpx.Response(200, json={"done": True})

    _db, _secrets, manager, _clock = _make_harness(tmp_path, ollama_handler=ollama_handler)

    status = await manager.set_enabled(False)
    assert status["state"] == LLMState.OFF.value
    assert status["llm_enabled"] is False
    assert seen_requests == [
        (
            "/api/generate",
            {
                "model": "desknit-worker",
                "prompt": "",
                "keep_alive": 0,
                "stream": False,
            },
        )
    ]

    with pytest.raises(LLMDisabledError) as ui_exc:
        await manager.chat("hello", caller="ui")
    assert ui_exc.value.status_code == 503
    assert ui_exc.value.error_code == "LLM_DISABLED"

    with pytest.raises(LLMDisabledError) as agent_exc:
        await manager.chat("hello", caller="agent")
    assert agent_exc.value.status_code == 503
    assert agent_exc.value.error_code == "LLM_DISABLED"

    with pytest.raises(LLMDisabledError):
        await manager.wake()


async def test_idle_blocks_agent_until_manual_wake(tmp_path: Path) -> None:
    seen_paths: list[str] = []

    def ollama_handler(request: httpx.Request) -> httpx.Response:
        seen_paths.append(request.url.path)
        if request.url.path == "/api/generate":
            return httpx.Response(200, json={"done": True})
        if request.url.path == "/api/chat":
            return httpx.Response(
                200,
                json={
                    "model": "desknit-worker",
                    "message": {"role": "assistant", "content": "Awake and ready."},
                },
            )
        return httpx.Response(404)

    db, _secrets, manager, _clock = _make_harness(tmp_path, ollama_handler=ollama_handler)
    db.update_llm_settings({"auto_wake_for_agents": False})

    initial = await manager.get_status()
    assert initial["state"] == LLMState.IDLE.value

    with pytest.raises(LLMSleepingError) as exc_info:
        await manager.chat("check status", caller="agent")
    assert exc_info.value.status_code == 503
    assert exc_info.value.error_code == "LLM_SLEEPING"
    assert seen_paths == []

    woken = await manager.wake()
    assert woken["state"] == LLMState.ACTIVE.value
    assert seen_paths == ["/api/generate"]

    reply = await manager.chat("check status", caller="agent")
    assert reply["assistant_message"]["content"] == "Awake and ready."
    assert reply["llm_status"]["state"] == LLMState.ACTIVE.value


async def test_idle_auto_wakes_for_agent_when_enabled(tmp_path: Path) -> None:
    def ollama_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/chat"
        return httpx.Response(
            200,
            json={
                "model": "desknit-worker",
                "message": {"role": "assistant", "content": "Auto-woken response."},
            },
        )

    db, _secrets, manager, _clock = _make_harness(tmp_path, ollama_handler=ollama_handler)
    db.update_llm_settings({"auto_wake_for_agents": True})

    assert (await manager.get_status())["state"] == LLMState.IDLE.value

    reply = await manager.chat("ping", caller="agent")
    assert reply["assistant_message"]["content"] == "Auto-woken response."
    assert reply["llm_status"]["state"] == LLMState.ACTIVE.value


async def test_idle_expiry_transitions_active_to_idle(tmp_path: Path) -> None:
    def ollama_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"done": True})

    _db, _secrets, manager, clock = _make_harness(tmp_path, ollama_handler=ollama_handler)

    woken = await manager.wake()
    assert woken["state"] == LLMState.ACTIVE.value

    clock.advance(179.0)
    assert (await manager.get_status())["state"] == LLMState.ACTIVE.value

    clock.advance(1.0)
    assert (await manager.get_status())["state"] == LLMState.IDLE.value


def test_context_window_order_and_no_duplicates(tmp_path: Path) -> None:
    db, _secrets, manager, _clock = _make_harness(tmp_path)

    msg_a = db.add_chat_message("user", "pin-a")
    msg_b = db.add_chat_message("assistant", "pin-b")
    msg_c = db.add_chat_message("user", "pin-c")

    # Pin out of insertion order to confirm ordering by pinned_at.
    db.pin_chat_message(msg_c["id"])
    time.sleep(0.005)
    db.pin_chat_message(msg_a["id"])
    time.sleep(0.005)
    db.pin_chat_message(msg_b["id"])

    for i in range(8):
        role = "user" if i % 2 == 0 else "assistant"
        db.add_chat_message(role, f"unpinned-{i}")

    messages = manager.build_context_messages("current-question")

    # 1 system + 3 pinned + 6 rolling unpinned + 1 current user = 11 messages
    assert len(messages) == 11
    assert messages[0]["role"] == "system"
    assert messages[0]["content"].startswith(DESKNIT_SYSTEM_PROMPT)
    assert [m["content"] for m in messages[1:4]] == ["pin-c", "pin-a", "pin-b"]
    assert [m["content"] for m in messages[4:10]] == [
        "unpinned-2",
        "unpinned-3",
        "unpinned-4",
        "unpinned-5",
        "unpinned-6",
        "unpinned-7",
    ]
    assert messages[10] == {"role": "user", "content": "current-question"}
    contents = [m["content"] for m in messages]
    assert len(contents) == len(set(contents))


def test_build_context_messages_includes_runtime_context(tmp_path: Path) -> None:
    db, _secrets, manager, _clock = _make_harness(tmp_path)
    root_a = tmp_path / "workspace_a"
    root_b = tmp_path / "workspace_b"
    db.update_llm_settings({"allowed_roots": [str(root_a), str(root_b)]})

    pinned_msg = db.add_chat_message("user", "pinned-note")
    db.pin_chat_message(pinned_msg["id"])
    db.add_chat_message("assistant", "rolling-reply")

    messages = manager.build_context_messages("list my folder")

    assert [m["role"] for m in messages] == ["system", "user", "assistant", "user"]
    assert [m["content"] for m in messages[1:]] == [
        "pinned-note",
        "rolling-reply",
        "list my folder",
    ]
    system_content = messages[0]["content"]
    expected_os = platform.system() or sys.platform
    expected_home = str(Path.home())
    assert system_content.startswith(DESKNIT_SYSTEM_PROMPT)
    assert "RUNTIME CONTEXT:" in system_content
    assert f"- OS: {expected_os}" in system_content
    assert f"- Home directory (~): {expected_home}" in system_content
    assert f"- Allowed workspace roots: {root_a}, {root_b}" in system_content
    assert "Never guess /home/user." in system_content


async def test_ollama_tool_calling_loop_creates_dir_and_persists(tmp_path: Path) -> None:
    target_dir = tmp_path / "weekend_plans"
    call_count = 0

    def ollama_handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        assert request.url.path == "/api/chat"
        payload = json.loads(request.content.decode("utf-8"))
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
                                "function": {
                                    "name": "create_dir",
                                    "arguments": {"path": str(target_dir)},
                                }
                            }
                        ],
                    },
                },
            )
        assistant_tc_msg = next(
            m for m in payload["messages"] if m["role"] == "assistant" and m.get("tool_calls")
        )
        ollama_args = assistant_tc_msg["tool_calls"][0]["function"]["arguments"]
        assert isinstance(ollama_args, dict)
        assert ollama_args == {"path": str(target_dir)}
        tool_msg = next(m for m in payload["messages"] if m["role"] == "tool")
        tool_result = json.loads(tool_msg["content"])
        assert tool_result["ok"] is True
        return httpx.Response(
            200,
            json={
                "model": "desknit-worker",
                "message": {
                    "role": "assistant",
                    "content": f"Created {target_dir}.",
                },
            },
        )

    db, _secrets, manager, _clock = _make_harness(tmp_path, ollama_handler=ollama_handler)

    result = await manager.chat(f"Create folder {target_dir}", caller="ui")

    assert target_dir.is_dir()
    assert call_count == 2
    assert result["assistant_message"]["content"] == f"Created {target_dir}."
    assert len(result["tool_traces"]) == 1
    assert result["tool_traces"][0]["id"] == "call_0"
    assert result["tool_traces"][0]["name"] == "create_dir"
    assert result["tool_traces"][0]["ok"] is True

    persisted = db.list_chat_messages()
    assert len(persisted) == 2
    assert persisted[0]["role"] == "user"
    assert persisted[1]["role"] == "assistant"
    assert persisted[1]["tool_calls"][0]["name"] == "create_dir"


async def test_external_provider_tool_loop_missing_key_and_secret_redaction(
    tmp_path: Path,
) -> None:
    secret_key = "sk-super-secret-value-987654321"
    seen_auth: list[str] = []
    call_count = 0

    def external_handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        seen_auth.append(request.headers.get("Authorization", ""))
        assert request.url.path == "/v1/chat/completions"
        if call_count == 1:
            return httpx.Response(
                200,
                json={
                    "model": "gpt-4o-mini",
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "call_health_1",
                                        "type": "function",
                                        "function": {
                                            "name": "get_system_health",
                                            "arguments": "{}",
                                        },
                                    }
                                ],
                            }
                        }
                    ],
                },
            )
        if call_count == 2:
            payload = json.loads(request.content.decode("utf-8"))
            assistant_tc_msg = next(
                m
                for m in payload["messages"]
                if m["role"] == "assistant" and m.get("tool_calls")
            )
            openai_args = assistant_tc_msg["tool_calls"][0]["function"]["arguments"]
            assert isinstance(openai_args, str)
            assert json.loads(openai_args) == {}
            return httpx.Response(
                200,
                json={
                    "model": "gpt-4o-mini",
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "System health checked.",
                            }
                        }
                    ],
                },
            )
        # Simulate an upstream 401 that dangerously echoes the raw API key.
        return httpx.Response(401, text=f"Invalid API key: {secret_key}")

    db, secrets, manager, clock = _make_harness(tmp_path, external_handler=external_handler)
    db.update_llm_settings(
        {
            "provider_mode": "external",
            "external_provider_label": "OpenAI",
            "external_base_url": "https://api.example.com/v1",
            "external_model_name": "gpt-4o-mini",
        }
    )

    status = await manager.get_status()
    assert status["state"] == LLMState.API_READY.value
    assert status["has_api_key"] is False
    assert "api_key" not in status

    with pytest.raises(LLMConfigError):
        await manager.chat("check health", caller="ui")

    secrets.set_secret("external_api_key", secret_key)
    status_with_key = await manager.get_status()
    assert status_with_key["state"] == LLMState.API_READY.value
    assert status_with_key["has_api_key"] is True
    assert secret_key not in json.dumps(status_with_key)

    # Mode B never sleeps even if time advances well past keep_alive.
    clock.advance(9999.0)
    assert (await manager.get_status())["state"] == LLMState.API_READY.value

    reply = await manager.chat("check health", caller="agent")
    assert seen_auth == [f"Bearer {secret_key}", f"Bearer {secret_key}"]
    assert reply["assistant_message"]["content"] == "System health checked."
    assert len(reply["tool_traces"]) == 1
    assert reply["tool_traces"][0]["name"] == "get_system_health"
    assert reply["tool_traces"][0]["ok"] is True

    # Upstream 401 must never leak the raw API key in exception text.
    with pytest.raises(LLMError) as exc_info:
        await manager.chat("trigger 401", caller="ui")
    assert exc_info.value.status_code == 401
    assert exc_info.value.error_code == "LLM_API_ERROR"
    assert secret_key not in str(exc_info.value)


async def test_external_provider_preserves_extra_content_and_reasoning_content(
    tmp_path: Path,
) -> None:
    call_count = 0
    turn2_assistant_msg: dict[str, Any] = {}

    def external_handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count, turn2_assistant_msg
        call_count += 1
        if call_count == 1:
            return httpx.Response(
                200,
                json={
                    "model": "gemini-3.5-flash-lite",
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "reasoning_content": "Need to check system health first.",
                                "tool_calls": [
                                    {
                                        "id": "call_sig_1",
                                        "type": "function",
                                        "function": {
                                            "name": "get_system_health",
                                            "arguments": "{}",
                                        },
                                        "extra_content": {
                                            "google": {"thought_signature": "sig-abc"}
                                        },
                                    }
                                ],
                            }
                        }
                    ],
                },
            )
        payload = json.loads(request.content.decode("utf-8"))
        turn2_assistant_msg = next(
            m for m in payload["messages"] if m["role"] == "assistant" and m.get("tool_calls")
        )
        return httpx.Response(
            200,
            json={
                "model": "gemini-3.5-flash-lite",
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "Health looks good.",
                        }
                    }
                ],
            },
        )

    db, secrets, manager, _clock = _make_harness(tmp_path, external_handler=external_handler)
    db.update_llm_settings(
        {
            "provider_mode": "external",
            "external_provider_label": "Gemini",
            "external_base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
            "external_model_name": "gemini-3.5-flash-lite",
        }
    )
    secrets.set_secret("external_api_key", "sk-gemini-test-key")

    reply = await manager.chat("check health", caller="ui")

    assert call_count == 2
    assert turn2_assistant_msg["reasoning_content"] == "Need to check system health first."
    assert turn2_assistant_msg["tool_calls"][0]["extra_content"] == {
        "google": {"thought_signature": "sig-abc"}
    }
    assert reply["assistant_message"]["content"] == "Health looks good."
    assert len(reply["tool_traces"]) == 1
    assert "extra_content" not in reply["tool_traces"][0]
    assert "extra" not in reply["tool_traces"][0]
    persisted = db.list_chat_messages()
    assistant_row = next(m for m in persisted if m["role"] == "assistant")
    assert "extra_content" not in json.dumps(assistant_row["tool_calls"])


def test_normalize_messages_for_ollama_strips_extra_provider_fields() -> None:
    original = [
        {
            "role": "assistant",
            "content": "",
            "reasoning_content": "internal thought",
            "extra_content": {"google": {"thought_signature": "sig-xyz"}},
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "get_system_health", "arguments": "{}"},
                    "extra_content": {"google": {"thought_signature": "sig-xyz"}},
                    "reasoning_content": "call thought",
                }
            ],
        }
    ]

    normalized = _normalize_messages_for_ollama(original)

    assert "extra_content" not in normalized[0]
    assert "reasoning_content" not in normalized[0]
    assert "extra_content" not in normalized[0]["tool_calls"][0]
    assert "reasoning_content" not in normalized[0]["tool_calls"][0]
    assert normalized[0]["tool_calls"][0]["function"]["arguments"] == {}
    # Original input remains untouched.
    assert "extra_content" in original[0]
    assert "extra_content" in original[0]["tool_calls"][0]


def test_extract_fallback_tool_calls_parsing_and_safety() -> None:
    allowed = {"get_system_health", "list_dir"}

    assert _extract_fallback_tool_calls(
        '{"name": "get_system_health", "arguments": {}}', allowed
    ) == [{"id": "call_0", "name": "get_system_health", "arguments": {}}]

    assert _extract_fallback_tool_calls('{"name": "get_system_health"}', allowed) == [
        {"id": "call_0", "name": "get_system_health", "arguments": {}}
    ]

    assert _extract_fallback_tool_calls(
        '{"name": "list_dir", "arguments": "{\\"path\\": \\".\\"}"}', allowed
    ) == [{"id": "call_0", "name": "list_dir", "arguments": {"path": "."}}]

    assert _extract_fallback_tool_calls(
        '<tool_call>{"name": "get_system_health", "arguments": {}}</tool_call>',
        allowed,
    ) == [{"id": "call_0", "name": "get_system_health", "arguments": {}}]

    assert _extract_fallback_tool_calls(
        '<tool_call>{"name": "get_system_health"}</tool_call>\n'
        '<tool_call>{"name": "list_dir", "arguments": {"path": "."}}</tool_call>',
        allowed,
    ) == [
        {"id": "call_0", "name": "get_system_health", "arguments": {}},
        {"id": "call_1", "name": "list_dir", "arguments": {"path": "."}},
    ]

    assert _extract_fallback_tool_calls(
        '```json\n{"name": "get_system_health", "arguments": {}}\n```',
        allowed,
    ) == [{"id": "call_0", "name": "get_system_health", "arguments": {}}]

    assert _extract_fallback_tool_calls(
        '[{"name": "get_system_health"}, {"name": "list_dir", "arguments": {}}]',
        allowed,
    ) == [
        {"id": "call_0", "name": "get_system_health", "arguments": {}},
        {"id": "call_1", "name": "list_dir", "arguments": {}},
    ]

    # Prose, unknown tools, invalid arguments, and empty allowlists must never trigger.
    assert _extract_fallback_tool_calls("Hello! How can I help?", allowed) == []
    assert (
        _extract_fallback_tool_calls('{"name": "not_a_tool", "arguments": {}}', allowed) == []
    )
    assert (
        _extract_fallback_tool_calls(
            '{"name": "get_system_health", "arguments": ["bad"]}', allowed
        )
        == []
    )
    assert _extract_fallback_tool_calls('{"name": "get_system_health"}', set()) == []


@pytest.mark.parametrize(
    "raw_content",
    [
        '{"name": "get_system_health", "arguments": {}}',
        '{"name": "get_system_health"}',
        '<tool_call>{"name": "get_system_health", "arguments": {}}</tool_call>',
        '```json\n{"name": "get_system_health", "arguments": {}}\n```',
    ],
)
async def test_ollama_fallback_tool_call_executes_real_tool_loop(
    tmp_path: Path, raw_content: str
) -> None:
    call_count = 0

    def ollama_handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        assert request.url.path == "/api/chat"
        if call_count == 1:
            return httpx.Response(
                200,
                json={
                    "model": "desknit-worker",
                    "message": {
                        "role": "assistant",
                        "content": raw_content,
                        "tool_calls": None,
                    },
                },
            )
        payload = json.loads(request.content.decode("utf-8"))
        tool_msg = next(m for m in payload["messages"] if m["role"] == "tool")
        tool_result = json.loads(tool_msg["content"])
        assert tool_result["ok"] is True
        return httpx.Response(
            200,
            json={
                "model": "desknit-worker",
                "message": {
                    "role": "assistant",
                    "content": "RAM usage looks healthy.",
                },
            },
        )

    _db, _secrets, manager, _clock = _make_harness(tmp_path, ollama_handler=ollama_handler)
    reply = await manager.chat("Check my RAM usage right now", caller="ui")

    assert call_count == 2
    assert reply["assistant_message"]["content"] == "RAM usage looks healthy."
    assert len(reply["tool_traces"]) == 1
    assert reply["tool_traces"][0]["name"] == "get_system_health"
    assert reply["tool_traces"][0]["ok"] is True


@pytest.mark.parametrize(
    "raw_content",
    [
        "Hello! How can I help?",
        '{"name": "not_a_tool", "arguments": {}}',
    ],
)
async def test_ollama_fallback_ignores_prose_and_unknown_tools(
    tmp_path: Path, raw_content: str
) -> None:
    call_count = 0

    def ollama_handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        return httpx.Response(
            200,
            json={
                "model": "desknit-worker",
                "message": {
                    "role": "assistant",
                    "content": raw_content,
                    "tool_calls": None,
                },
            },
        )

    _db, _secrets, manager, _clock = _make_harness(tmp_path, ollama_handler=ollama_handler)
    reply = await manager.chat("Hello", caller="ui")

    assert call_count == 1
    assert reply["assistant_message"]["content"] == raw_content
    assert reply["tool_traces"] == []
