"""Tests for Phase 3 follow-up backend fixes (chat results, venv preference, Layer-2 recovery)."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

from backend.db import Database
from backend.llm_manager import (
    _LAYER2_RECOVERY_NUDGE,
    _NO_TOOL_RAN_NOTE,
    LLMManager,
    LLMResponse,
    _extract_fallback_tool_calls,
    _looks_like_missed_layer2,
    _parse_deterministic_layer2_fallback,
    _summarize_traces,
)
from backend.os_adapters import get_os_adapter
from backend.process_manager import ProcessManager
from backend.secrets_store import SecretsStore
from backend.tools.approval_queue import ApprovalQueue, _detect_project_venv_bin
from backend.tools.registry import ToolRegistry
from backend.tools.safe_tools import SafeToolExecutor

REPO_ROOT = Path(__file__).resolve().parent.parent
HELPER_PATH = REPO_ROOT / "scripts" / "desknit-root-helper"


def _make_harness(
    tmp_path: Path,
    *,
    events: list[dict[str, Any]] | None = None,
    ollama_handler: Any = None,
) -> tuple[Path, Database, ApprovalQueue, ToolRegistry, LLMManager]:
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    db_path = tmp_path / "db" / "desknit.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    secrets_path = db_path.parent / "secrets.json"

    db = Database(db_path)
    db.init_db()
    db.update_llm_settings({"allowed_roots": [str(workspace)]})

    adapter = get_os_adapter()
    pm = ProcessManager(os_adapter=adapter)
    safe_tools = SafeToolExecutor(
        db=db,
        process_manager=pm,
        os_adapter=adapter,
        secrets_path=secrets_path,
    )
    on_event = events.append if events is not None else None
    queue = ApprovalQueue(
        db=db,
        safe_tools=safe_tools,
        os_adapter=adapter,
        helper_path=HELPER_PATH,
        on_event=on_event,
    )
    registry = ToolRegistry(safe_tools, approval_queue=queue)
    secrets = SecretsStore(secrets_path)
    transport = httpx.MockTransport(ollama_handler) if ollama_handler is not None else None
    llm = LLMManager(
        db=db,
        secrets_store=secrets,
        tool_registry=registry,
        ollama_transport=transport,
    )
    return workspace, db, queue, registry, llm


# --- Task A: Approval results posted into chat & WS event ordering ---


async def test_approve_executed_posts_single_result_message_with_tail_after_updated_event(
    tmp_path: Path,
) -> None:
    events: list[dict[str, Any]] = []
    workspace, db, queue, _registry, _llm = _make_harness(tmp_path, events=events)

    cmd = (
        f'"{sys.executable}" -c '
        '"import sys; '
        "[print(f'out-{i}') for i in range(1, 26)]; "
        "print(''); print(''); "
        "[print(f'err-{i}', file=sys.stderr) for i in range(1, 4)]\""
    )
    queued = queue.propose_shell_command(cmd, str(workspace), reason="Check tail")
    approval_id = queued["approval_id"]
    events.clear()

    finalized = await queue.approve_and_execute(approval_id)
    assert finalized["status"] == "EXECUTED"
    assert finalized["returncode"] == 0

    event_types = [e["type"] for e in events]
    assert event_types == ["approval_updated", "chat_message_added"]
    assert "pending_count" not in events[1]

    messages = db.get_rolling_unpinned_messages(limit=20)
    assert len(messages) == 1
    msg = messages[0]
    assert msg["role"] == "assistant"
    assert msg["tool_name"] == "approval_result"
    assert events[1]["message"]["id"] == msg["id"]

    content = msg["content"]
    assert f"Approval #{approval_id} (propose_shell_command) EXECUTED exit 0" in content
    assert f"Target: {cmd}" in content
    assert f"cwd: {workspace.resolve()}" in content
    assert "--- output (last 20 lines) ---" in content
    assert "out-5" not in content
    assert "out-6" in content
    assert "out-25" in content
    assert "[stderr]" in content
    assert "err-3" in content

    tc = msg["tool_calls"][0]
    assert tc["id"] == f"approval-{approval_id}"
    assert tc["name"] == "approval_result"
    assert tc["ok"] is True
    assert tc["result"]["returncode"] == 0
    assert tc["result"]["status"] == "EXECUTED"
    assert tc["error"] is None


async def test_approve_failed_truncates_output_under_4000_chars(tmp_path: Path) -> None:
    events: list[dict[str, Any]] = []
    workspace, db, queue, _registry, _llm = _make_harness(tmp_path, events=events)

    cmd = (
        f'"{sys.executable}" -c '
        '"import sys; print(\'X\' * 6000); sys.stderr.write(\'boom\\n\'); sys.exit(7)"'
    )
    queued = queue.propose_shell_command(cmd, str(workspace), reason="Check failure")
    approval_id = queued["approval_id"]

    finalized = await queue.approve_and_execute(approval_id)
    assert finalized["status"] == "FAILED"
    assert finalized["returncode"] == 7

    messages = db.get_rolling_unpinned_messages(limit=20)
    assert len(messages) == 1
    msg = messages[0]
    assert msg["tool_name"] == "approval_result"
    assert f"Approval #{approval_id} (propose_shell_command) FAILED exit 7" in msg["content"]
    assert len(msg["content"]) <= 4000
    assert "...[truncated]" in msg["content"]
    assert "[stderr]" in msg["content"]
    assert msg["tool_calls"][0]["ok"] is False
    assert msg["tool_calls"][0]["result"]["returncode"] == 7


def test_reject_posts_single_rejected_message_after_updated_event(tmp_path: Path) -> None:
    events: list[dict[str, Any]] = []
    workspace, db, queue, _registry, _llm = _make_harness(tmp_path, events=events)

    target = workspace / "doomed.txt"
    target.write_text("keep", encoding="utf-8")
    queued = queue.propose_delete_path(str(target), reason="Test reject")
    approval_id = queued["approval_id"]
    events.clear()

    rejected = queue.reject(approval_id)
    assert rejected["status"] == "REJECTED"
    assert target.exists()

    event_types = [e["type"] for e in events]
    assert event_types == ["approval_updated", "chat_message_added"]
    assert "pending_count" not in events[1]

    messages = db.get_rolling_unpinned_messages(limit=20)
    assert len(messages) == 1
    msg = messages[0]
    assert msg["role"] == "assistant"
    assert msg["tool_name"] == "approval_result"
    assert (
        f"Approval #{approval_id} (delete_path) REJECTED by user — not executed."
        in msg["content"]
    )
    assert f"Target: {rejected['summary']}" in msg["content"]
    assert "exit " not in msg["content"]
    assert msg["tool_calls"][0]["ok"] is False
    assert msg["tool_calls"][0]["result"]["returncode"] is None


async def test_chat_insert_failure_does_not_break_transitions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace, db, queue, _registry, _llm = _make_harness(tmp_path)

    def _boom(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("chat db unavailable")

    monkeypatch.setattr(db, "add_chat_message", _boom)

    f1 = workspace / "a.txt"
    f1.write_text("hello", encoding="utf-8")
    q1 = queue.propose_delete_path(str(f1))
    res1 = await queue.approve_and_execute(q1["approval_id"])
    assert res1["status"] == "EXECUTED"
    assert not f1.exists()

    f2 = workspace / "b.txt"
    f2.write_text("hello", encoding="utf-8")
    q2 = queue.propose_delete_path(str(f2))
    res2 = queue.reject(q2["approval_id"])
    assert res2["status"] == "REJECTED"
    assert f2.exists()


# --- Task B: Project virtualenv detection & preference ---


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell venv verification")
async def test_detect_and_prefer_project_venv_for_approved_shell_command(
    tmp_path: Path,
) -> None:
    workspace, _db, queue, _registry, _llm = _make_harness(tmp_path)
    venv_dir = workspace / ".venv"
    venv_bin = venv_dir / "bin"
    venv_bin.mkdir(parents=True)
    py_entry = venv_bin / "python"
    py_entry.symlink_to(sys.executable)

    detected = _detect_project_venv_bin(workspace)
    assert detected == venv_bin.resolve()

    queued = queue.propose_shell_command('echo "$PATH|$VIRTUAL_ENV"', str(workspace))
    assert queued["approval"]["arguments"]["venv_bin"] == str(venv_bin.resolve())

    finalized = await queue.approve_and_execute(queued["approval_id"])
    assert finalized["status"] == "EXECUTED"
    out_path, out_venv = finalized["output"].strip().split("|", 1)
    assert out_path.startswith(f"{venv_bin.resolve()}{os.pathsep}")
    assert out_venv == str(venv_bin.resolve().parent)


def test_symlinked_venv_outside_cwd_is_ignored(tmp_path: Path) -> None:
    workspace, _db, queue, _registry, _llm = _make_harness(tmp_path)
    outside_venv = tmp_path / "outside_venv"
    outside_bin = outside_venv / "bin"
    outside_bin.mkdir(parents=True)
    (outside_bin / "python").write_text("#!/bin/sh\n", encoding="utf-8")

    (workspace / ".venv").symlink_to(outside_venv)

    assert _detect_project_venv_bin(workspace) is None
    queued = queue.propose_shell_command("echo hi", str(workspace))
    assert "venv_bin" not in queued["approval"]["arguments"]


async def test_no_venv_leaves_env_unchanged(tmp_path: Path) -> None:
    workspace, _db, queue, _registry, _llm = _make_harness(tmp_path)
    assert _detect_project_venv_bin(workspace) is None

    queued = queue.propose_shell_command(
        f'"{sys.executable}" -c "import os; print(os.environ.get(\'VIRTUAL_ENV\', \'NONE\'))"',
        str(workspace),
    )
    assert "venv_bin" not in queued["approval"]["arguments"]

    finalized = await queue.approve_and_execute(queued["approval_id"])
    assert finalized["status"] == "EXECUTED"
    assert finalized["output"].strip() == os.environ.get("VIRTUAL_ENV", "NONE")


# --- Task C: Missed Layer-2 tool-call recovery ---


class _ScriptedProvider:
    def __init__(self, responses: list[LLMResponse]) -> None:
        self._responses = list(responses)
        self.calls: list[list[dict[str, Any]]] = []

    async def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        temperature: float,
        num_ctx: int | None = None,
    ) -> LLMResponse:
        del tools, temperature, num_ctx
        self.calls.append(json.loads(json.dumps(messages)))
        if not self._responses:
            raise AssertionError("Unexpected extra provider call")
        return self._responses.pop(0)


async def test_llm_recovery_retry_succeeds_and_nudge_not_persisted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace, db, _queue, _registry, llm = _make_harness(tmp_path)
    target = workspace / "note.md"
    target.write_text("bye", encoding="utf-8")

    fake = _ScriptedProvider(
        [
            LLMResponse(content="The deletion has been queued for your approval."),
            LLMResponse(
                content="",
                tool_calls=[
                    {
                        "id": "retry-1",
                        "name": "delete_path",
                        "arguments": {"path": str(target), "reason": "user asked"},
                    }
                ],
            ),
            LLMResponse(content="Queued deletion for approval."),
        ]
    )
    monkeypatch.setattr(llm, "_build_ollama_provider", lambda _settings: fake)

    result = await llm.chat(f"delete {target}")
    assert len(fake.calls) == 3
    assert any(m["content"] == _LAYER2_RECOVERY_NUDGE for m in fake.calls[1])

    approvals = db.list_approval_requests()
    assert len(approvals) == 1
    assert approvals[0]["tool_name"] == "delete_path"
    assert approvals[0]["status"] == "PENDING"

    assert result["tool_traces"][0]["name"] == "delete_path"
    assert "fallback" not in result["tool_traces"][0]
    assert result["assistant_message"]["content"] == "Queued deletion for approval."

    stored = db.get_rolling_unpinned_messages(limit=20)
    assert all(_LAYER2_RECOVERY_NUDGE not in m["content"] for m in stored)


async def test_llm_recovery_deterministic_delete_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace, db, _queue, _registry, llm = _make_harness(tmp_path)
    target = workspace / "test.md"
    target.write_text("sample", encoding="utf-8")

    fake = _ScriptedProvider(
        [
            LLMResponse(content="The deletion is queued for your approval."),
            LLMResponse(content="Sorry, I cannot do that directly."),
        ]
    )
    monkeypatch.setattr(llm, "_build_ollama_provider", lambda _settings: fake)

    result = await llm.chat(f"delete {target}")
    assert len(fake.calls) == 2

    approvals = db.list_approval_requests()
    assert len(approvals) == 1
    assert approvals[0]["tool_name"] == "delete_path"
    assert result["tool_traces"][0]["fallback"] is True
    assert result["assistant_message"]["content"].startswith(
        f"Queued for approval #{approvals[0]['id']}:"
    )
    assert result["assistant_message"]["tool_calls"][0]["fallback"] is True


async def test_llm_recovery_deterministic_run_in_dir_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace, db, _queue, _registry, llm = _make_harness(tmp_path)

    fake = _ScriptedProvider(
        [
            LLMResponse(content="I cannot run commands on your machine."),
            LLMResponse(content="Still unable to call tools."),
        ]
    )
    monkeypatch.setattr(llm, "_build_ollama_provider", lambda _settings: fake)

    result = await llm.chat(f"run pytest -q in {workspace}")
    assert len(fake.calls) == 2

    approvals = db.list_approval_requests()
    assert len(approvals) == 1
    assert approvals[0]["tool_name"] == "propose_shell_command"
    assert approvals[0]["arguments"]["command"] == "pytest -q"
    assert result["tool_traces"][0]["fallback"] is True
    assert result["assistant_message"]["content"].startswith(
        f"Queued for approval #{approvals[0]['id']}:"
    )


async def test_llm_recovery_negative_cases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _workspace, db, _queue, _registry, llm = _make_harness(tmp_path)

    # (d) "how do I delete files?" -> no retry, no fallback.
    assert not _looks_like_missed_layer2("how do I delete files?", "I can't delete files.")
    assert _parse_deterministic_layer2_fallback("how do I delete files?") is None

    # (e) "rm -rf /" -> token starts with '-', no fallback.
    assert _parse_deterministic_layer2_fallback("rm -rf /") is None

    # (f) greeting "Hello" -> single call, no retry.
    fake_greeting = _ScriptedProvider([LLMResponse(content="Hi there!")])
    monkeypatch.setattr(llm, "_build_ollama_provider", lambda _settings: fake_greeting)
    res_hi = await llm.chat("Hello")
    assert len(fake_greeting.calls) == 1
    assert res_hi["assistant_message"]["content"] == "Hi there!"
    assert db.list_approval_requests() == []

    # False queue claim with non-matching command appends explanatory note.
    fake_rm = _ScriptedProvider(
        [
            LLMResponse(content="This deletion is queued for approval."),
            LLMResponse(content="Still queued for approval."),
        ]
    )
    monkeypatch.setattr(llm, "_build_ollama_provider", lambda _settings: fake_rm)
    res_rm = await llm.chat("rm -rf /")
    assert len(fake_rm.calls) == 2
    assert db.list_approval_requests() == []
    assert "nothing was actually queued" in res_rm["assistant_message"]["content"]


async def test_llm_recovery_deterministic_run_without_cwd_uses_allowed_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace, db, _queue, _registry, llm = _make_harness(tmp_path)

    fake = _ScriptedProvider(
        [
            LLMResponse(content="I cannot run commands directly."),
            LLMResponse(content="Still unable to call tools."),
        ]
    )
    monkeypatch.setattr(llm, "_build_ollama_provider", lambda _settings: fake)

    result = await llm.chat("run whoami")
    assert len(fake.calls) == 2

    approvals = db.list_approval_requests()
    assert len(approvals) == 1
    assert approvals[0]["tool_name"] == "propose_shell_command"
    assert approvals[0]["status"] == "PENDING"
    assert approvals[0]["arguments"]["command"] == "whoami"
    assert approvals[0]["arguments"]["cwd"] == str(workspace)
    assert result["tool_traces"][0]["fallback"] is True
    assert result["assistant_message"]["content"].startswith(
        f"Queued for approval #{approvals[0]['id']}:"
    )

    # Questions and multi-line inputs must not trigger the no-cwd fallback.
    assert _parse_deterministic_layer2_fallback("run what is my user", str(workspace)) is None
    assert _parse_deterministic_layer2_fallback("run whoami?", str(workspace)) is None
    assert _parse_deterministic_layer2_fallback("run echo a\necho b", str(workspace)) is None


def test_chat_send_broadcasts_user_and_assistant_messages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi.testclient import TestClient

    from backend.main import create_app

    app = create_app(
        db_path=tmp_path / "chat_sync.db",
        secrets_path=tmp_path / "secrets.json",
        tldr_cache_dir=tmp_path / "tldr",
    )
    with TestClient(app, base_url="http://127.0.0.1:7740") as client:
        events: list[dict[str, Any]] = []
        monkeypatch.setattr(app.state.process_manager, "broadcast_event", events.append)

        fake = _ScriptedProvider([LLMResponse(content="Hello from Desknit!")])
        monkeypatch.setattr(app.state.llm_manager, "_build_ollama_provider", lambda _s: fake)

        resp = client.post("/api/chat/send", json={"message": "Hi there"})
        assert resp.status_code == 200
        body = resp.json()

        chat_events = [e for e in events if e.get("type") == "chat_message_added"]
        assert len(chat_events) == 2
        assert chat_events[0]["message"]["id"] == body["user_message"]["id"]
        assert chat_events[0]["message"]["role"] == "user"
        assert chat_events[1]["message"]["id"] == body["assistant_message"]["id"]
        assert chat_events[1]["message"]["role"] == "assistant"


# --- Small-LLM tool-call parsing & anti-hallucination fixes ---


def test_extract_fallback_tool_calls_with_prose_and_fenced_blocks() -> None:
    allowed = {"delete_path", "propose_shell_command"}

    prose_with_json = (
        "To delete the file, I'll need to queue for manual user approval.\n\n"
        "```json\n"
        '{"name": "delete_path", "arguments": {"path": "/tmp/x", "reason": "test"}}\n'
        "```"
    )
    calls = _extract_fallback_tool_calls(prose_with_json, allowed)
    assert calls == [
        {
            "id": "call_0",
            "name": "delete_path",
            "arguments": {"path": "/tmp/x", "reason": "test"},
        }
    ]

    prose_with_bash = "Here is a command you can run manually:\n\n```bash\nls -la\n```"
    assert _extract_fallback_tool_calls(prose_with_bash, allowed) == []

    prose_with_non_tool_json = 'Example config:\n\n```json\n{"host": "localhost"}\n```'
    assert _extract_fallback_tool_calls(prose_with_non_tool_json, allowed) == []


def test_build_context_messages_reframes_approval_result_as_user_notice(
    tmp_path: Path,
) -> None:
    _workspace, db, _queue, _registry, llm = _make_harness(tmp_path)

    db.add_chat_message("assistant", "Normal assistant reply.")
    db.add_chat_message(
        "assistant",
        "Approval #9 (propose_shell_command) EXECUTED exit 0",
        tool_name="approval_result",
    )

    pinned = db.add_chat_message(
        "assistant",
        "Approval #4 (delete_path) REJECTED by user — not executed.",
        tool_name="approval_result",
    )
    db.pin_chat_message(pinned["id"])

    messages = llm.build_context_messages("Next question")
    # Skip system prompt (index 0) and trailing user message (-1).
    history = messages[1:-1]

    normal = [m for m in history if m["content"] == "Normal assistant reply."]
    assert normal == [{"role": "assistant", "content": "Normal assistant reply."}]

    approval_msgs = [
        m for m in history if "Approval #" in m["content"]
    ]
    assert len(approval_msgs) == 2
    for msg in approval_msgs:
        assert msg["role"] == "user"
        assert msg["content"].startswith("[System notice — user decision on approval]\n")


def test_summarize_traces_formats_pending_approval_truthfully() -> None:
    pending_traces = [
        {
            "id": "call_0",
            "name": "propose_shell_command",
            "ok": True,
            "result": {
                "status": "pending_approval",
                "approval_id": 12,
                "approval": {"summary": "Run: pytest -q"},
            },
            "error": None,
        }
    ]
    summary = _summarize_traces(pending_traces)
    assert summary == (
        "Queued for approval #12: Run: pytest -q. "
        "Review it in Approvals — nothing has run yet."
    )
    assert "Executed tools:" not in summary


async def test_chat_appends_warning_on_fake_execution_claim_without_tool_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _workspace, db, _queue, _registry, llm = _make_harness(tmp_path)

    hallucinated = (
        "Executed tools: delete_path (ok).\n"
        "Approval #10 (delete_path) EXECUTED exit 0"
    )
    fake = _ScriptedProvider([LLMResponse(content=hallucinated)])
    monkeypatch.setattr(llm, "_build_ollama_provider", lambda _settings: fake)

    result = await llm.chat("status check")
    assert result["tool_traces"] == []
    assert result["assistant_message"]["content"] == f"{hallucinated}{_NO_TOOL_RAN_NOTE}"
    assert db.list_approval_requests() == []
