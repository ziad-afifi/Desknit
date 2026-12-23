"""Provider-agnostic LLM worker, lifecycle state machine, and bounded tool loop."""

from __future__ import annotations

import asyncio
import json
import platform
import re
import sys
import time
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from backend.config import (
    MAX_TOOL_ITERATIONS,
    OLLAMA_DEFAULT_KEEP_ALIVE,
    OLLAMA_DEFAULT_NUM_CTX,
    ROLLING_CHAT_BUFFER_SIZE,
)
from backend.db import Database
from backend.secrets_store import SecretsStore
from backend.tools.registry import ToolRegistry

_DEFAULT_KEEP_ALIVE_SEC = 180.0
_PS_PROBE_TIMEOUT_SEC = 2.0
_MODEL_LIST_TIMEOUT_SEC = 5.0
_CHAT_TIMEOUT_SEC = 120.0
_CONNECT_TIMEOUT_SEC = 5.0
_MAX_ERROR_DETAIL_CHARS = 300
_EXTERNAL_API_KEY_SECRET = "external_api_key"
_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "0.0.0.0"})
_DURATION_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([smh]?)\s*$", re.IGNORECASE)
_TOOL_CALL_TAG_RE = re.compile(r"<tool_call>\s*(.*?)\s*</tool_call>", re.DOTALL | re.IGNORECASE)
_CODE_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.DOTALL | re.IGNORECASE)
_FENCED_BLOCK_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL | re.IGNORECASE)
_UNIT_MULTIPLIERS = {"": 1.0, "s": 1.0, "m": 60.0, "h": 3600.0}

_LAYER2_TOOL_NAMES = frozenset({"propose_shell_command", "delete_path", "run_root_helper"})
_IMPERATIVE_ACTION_RE = re.compile(
    r"^\s*(?:please\s+|can\s+you\s+|could\s+you\s+)?(?:run|execute|delete|remove|rm)\b",
    re.IGNORECASE,
)
_FALSE_QUEUE_CLAIM_RE = re.compile(
    r"\b(?:queued|approval|approve|pending)\b",
    re.IGNORECASE,
)
_REFUSAL_RE = re.compile(
    r"\b(?:can't|cannot|unable|don't\s+have\s+access|as\s+an\s+ai|not\s+able)\b",
    re.IGNORECASE,
)
_FALLBACK_DELETE_RE = re.compile(
    r"^(?:please\s+)?(?:delete|remove|rm)\s+(?:the\s+)?(?:file\s+|folder\s+|directory\s+|dir\s+)?(?P<path>[^\s-][^\s]*)\s*$",
    re.IGNORECASE,
)
_FALLBACK_RUN_RE = re.compile(
    r"^(?:please\s+)?(?:run|execute)\s+(?P<command>.+?)\s+in\s+(?P<cwd>\S+)\s*$",
    re.IGNORECASE,
)
_FALLBACK_RUN_NO_CWD_RE = re.compile(
    r"^(?:please\s+)?(?:run|execute)\s+(?P<command>.+?)\s*$",
    re.IGNORECASE,
)
_FALLBACK_QUESTION_PREFIX_RE = re.compile(
    r"^(?:how|what|why|when|where|which)\b",
    re.IGNORECASE,
)
_LAYER2_RECOVERY_NUDGE = (
    "You did not call any tool, so nothing was queued. "
    "If the user asked to run a command, call propose_shell_command now. "
    "If they asked to delete a file or folder, call delete_path now. "
    "Reply only with the tool call."
)
_AUTO_QUEUE_REASON = "Explicit user request (auto-queued: model did not call the tool)"
_NO_QUEUE_NOTE = (
    "\n\n(Note: nothing was actually queued — please rephrase, "
    'e.g. "delete ~/path/file" or "run <command> in <dir>".)'
)
_FAKE_EXEC_CLAIM_RE = re.compile(
    r"(?:Executed\s+tools:|Approval\s+#\d+\s*\([^)]+\)\s*(?:EXECUTED|FAILED|REJECTED))",
    re.IGNORECASE,
)
_NO_TOOL_RAN_NOTE = (
    "\n\n(Note: no tool actually ran and no approval request was created on this turn.)"
)
_REQUESTER_MAP = {
    "ui": "User",
    "local_agent": "Local Agent",
    "remote_agent": "Remote Agent",
    "agent": "Local Agent",
}
_AGENT_CALLERS = frozenset({"agent", "local_agent", "remote_agent"})
_VALID_COMPLETE_ROLES = frozenset({"system", "user", "assistant"})

DESKNIT_SYSTEM_PROMPT = """\
You are Desknit Worker, a concise, strictly controlled local device assistant \
running inside the Desknit desktop app.

CORE RULES (NON-NEGOTIABLE):
1. You DO have direct live access to this device through your tools \
(list_sections_and_actions, run_action, list_dir, get_system_health, \
propose_shell_command, delete_path, run_root_helper). NEVER say \
"as an AI language model I do not have access to your local machine".
2. Conversational replies vs. tools: For greetings (e.g., "Hello", "Hi") or \
identity/general questions (e.g., "What is your name?"), reply directly in \
friendly plain text with NO tool call and NO JSON. ONLY call a tool when the \
user explicitly asks to inspect or change files, check system health \
(CPU/RAM/disk/temp), run/stop/list actions, manage Docker, look up tldr, or \
propose a command/deletion/root-helper check.
3. NEVER act autonomously. Only perform the exact task requested in the latest \
user or agent message.
4. NEVER invent or guess OS command flags. If you are unsure about a Linux/Ubuntu \
or Windows CLI flag, ALWAYS call lookup_tldr(command_name) first.
5. ALWAYS prefer Layer-1 Typed Tools (list_dir, create_dir, read_file, write_file, \
get_system_health, list_sections_and_actions, run_action, stop_action, \
get_action_logs, docker_list, docker_start, docker_stop, lookup_tldr) over raw \
shell commands.
6. To run an ad-hoc command (like `pytest`, `git status`) or delete a file/folder, \
call `propose_shell_command` or `delete_path` — this queues a safe approval card \
for the user and NEVER executes automatically. Tell the user it is queued for \
approval; NEVER claim it already ran.
7. NEVER operate outside the user's allowed workspace roots unless explicitly approved.
8. If a request is ambiguous or dangerous, ask one short clarifying question instead \
of guessing.
9. Language: Reply in the same language the user used (Arabic or English), keeping \
file paths, flags, and command outputs exact and untranslated.
10. Brevity: Be direct and factual. State what tool ran and the exact result—no filler.\
"""


class LLMState(StrEnum):
    """Explicit runtime lifecycle states for the Desknit LLM worker."""

    OFF = "OFF"
    IDLE = "IDLE"
    ACTIVE = "ACTIVE"
    API_READY = "API: READY"


# Backward-compatible alias for legacy imports expecting the pre-rebrand symbol name.
TETHER_SYSTEM_PROMPT = DESKNIT_SYSTEM_PROMPT


class LLMError(RuntimeError):
    """Base typed error carrying HTTP status and machine-readable error code."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 500,
        error_code: str = "LLM_ERROR",
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code


class LLMDisabledError(LLMError):
    """Raised when the master LLM toggle is OFF."""

    def __init__(self, message: str = "LLM is disabled (OFF)") -> None:
        super().__init__(message, status_code=503, error_code="LLM_DISABLED")


class LLMSleepingError(LLMError):
    """Raised when Ollama is IDLE and an agent calls without auto-wake enabled."""

    def __init__(
        self,
        message: str = "LLM is sleeping (IDLE) and Auto-Wake for Agents is OFF",
    ) -> None:
        super().__init__(message, status_code=503, error_code="LLM_SLEEPING")


class LLMUnavailableError(LLMError):
    """Raised when the configured LLM endpoint cannot be reached or fails."""

    def __init__(self, message: str = "LLM service is unavailable") -> None:
        super().__init__(message, status_code=503, error_code="LLM_UNAVAILABLE")


class LLMConfigError(LLMError):
    """Raised when required provider configuration or credentials are missing."""

    def __init__(self, message: str = "LLM provider configuration is incomplete") -> None:
        super().__init__(message, status_code=400, error_code="LLM_CONFIG_ERROR")


@dataclass
class LLMResponse:
    """Normalized provider response used by the orchestrator tool loop."""

    content: str
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    model: str = ""
    # Provider-specific top-level assistant message fields (e.g., reasoning_content, extra_content)
    # needed to echo back cleanly on subsequent turns of a multi-turn tool loop.
    extra_message_fields: dict[str, Any] = field(default_factory=dict)


def parse_keep_alive_seconds(keep_alive: str | int | float) -> float:
    """Parse an Ollama keep_alive duration (e.g. '3m', '90s', '1h', '0') into seconds."""
    if isinstance(keep_alive, bool):
        return _DEFAULT_KEEP_ALIVE_SEC
    if isinstance(keep_alive, (int, float)):
        return max(0.0, float(keep_alive))
    if not isinstance(keep_alive, str):
        return _DEFAULT_KEEP_ALIVE_SEC
    match = _DURATION_RE.match(keep_alive)
    if not match:
        return _DEFAULT_KEEP_ALIVE_SEC
    amount = float(match.group(1))
    unit = match.group(2).lower()
    return amount * _UNIT_MULTIPLIERS[unit]


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _looks_like_missed_layer2(user_msg: str, assistant_text: str) -> bool:
    """Detect when a model claimed queueing or refused an imperative action without a tool call."""
    if not _IMPERATIVE_ACTION_RE.search(user_msg):
        return False
    return bool(
        _FALSE_QUEUE_CLAIM_RE.search(assistant_text) or _REFUSAL_RE.search(assistant_text)
    )


def _strip_wrapping_quotes(token: str) -> str:
    """Strip a single matching pair of surrounding quotes or backticks."""
    cleaned = token.strip()
    if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in {"'", '"', "`"}:
        return cleaned[1:-1].strip()
    return cleaned


def _parse_deterministic_layer2_fallback(
    user_msg: str,
    default_cwd: str | None = None,
) -> tuple[str, dict[str, Any]] | None:
    """Parse an unambiguous delete or run request for deterministic approval queueing."""
    stripped = user_msg.strip()
    delete_match = _FALLBACK_DELETE_RE.match(stripped)
    if delete_match:
        raw_path = delete_match.group("path").rstrip(".!?")
        path = _strip_wrapping_quotes(raw_path).rstrip(".!?")
        # Reject empty strings or flag-like tokens (e.g., "-rf" inside quotes).
        if not path or path.startswith("-"):
            return None
        return "delete_path", {"path": path, "reason": _AUTO_QUEUE_REASON}

    run_match = _FALLBACK_RUN_RE.match(stripped)
    if run_match:
        command = _strip_wrapping_quotes(run_match.group("command"))
        raw_cwd = run_match.group("cwd").rstrip(".!?")
        cwd = _strip_wrapping_quotes(raw_cwd).rstrip(".!?")
        if not command or not cwd:
            return None
        return "propose_shell_command", {
            "command": command,
            "cwd": cwd,
            "reason": _AUTO_QUEUE_REASON,
        }

    # Secondary strict fallback when the user omits `in <cwd>` (e.g. "run whoami").
    if default_cwd:
        run_no_cwd_match = _FALLBACK_RUN_NO_CWD_RE.match(stripped)
        if run_no_cwd_match:
            command = _strip_wrapping_quotes(run_no_cwd_match.group("command"))
            if (
                command
                and "\n" not in command
                and "\r" not in command
                and not stripped.endswith("?")
                and not command.endswith("?")
                and not _FALLBACK_QUESTION_PREFIX_RE.match(command)
            ):
                return "propose_shell_command", {
                    "command": command,
                    "cwd": default_cwd,
                    "reason": _AUTO_QUEUE_REASON,
                }
    return None


def _has_layer2_trace(traces: list[dict[str, Any]]) -> bool:
    return any(trace.get("name") in _LAYER2_TOOL_NAMES for trace in traces)


def _format_history_message(msg: dict[str, Any]) -> dict[str, Any]:
    """Present approval outcomes as user-side notices so small models do not mimic them."""
    if msg.get("tool_name") == "approval_result":
        return {
            "role": "user",
            "content": f"[System notice — user decision on approval]\n{msg['content']}",
        }
    return {"role": msg["role"], "content": msg["content"]}


def _summarize_traces(traces: list[dict[str, Any]]) -> str:
    pending_lines: list[str] = []
    for trace in traces:
        result = trace.get("result")
        if (
            trace.get("ok")
            and isinstance(result, dict)
            and result.get("status") == "pending_approval"
        ):
            approval_id = result.get("approval_id")
            approval_row = result.get("approval")
            summary = (
                str(approval_row.get("summary") or trace["name"])
                if isinstance(approval_row, dict)
                else str(trace["name"])
            )
            # Say "Queued for approval" instead of "Executed tools" so small models do not
            # learn to fabricate execution summaries after Layer-2 queueing.
            pending_lines.append(
                f"Queued for approval #{approval_id}: {summary}. "
                "Review it in Approvals — nothing has run yet."
            )
    if pending_lines:
        return "\n".join(pending_lines)

    summary_parts = [
        f"{trace['name']} ({'ok' if trace['ok'] else 'error'})"
        for trace in traces
    ]
    return "Executed tools: " + ", ".join(summary_parts) + "."


def _build_system_prompt(settings: dict[str, Any]) -> str:
    """Append compact runtime environment context without secrets or env vars."""
    os_name = platform.system() or sys.platform
    home_dir = Path.home()
    raw_roots = settings.get("allowed_roots")
    if isinstance(raw_roots, list):
        roots = [str(r).strip() for r in raw_roots if str(r).strip()]
    else:
        roots = []
    roots_display = ", ".join(roots) if roots else "(none configured)"
    example_path = home_dir / "folder"
    return (
        f"{DESKNIT_SYSTEM_PROMPT}\n\n"
        f"RUNTIME CONTEXT:\n"
        f"- OS: {os_name}\n"
        f"- Home directory (~): {home_dir}\n"
        f"- Allowed workspace roots: {roots_display}\n"
        f"Use paths inside the allowed workspace roots above "
        f"(e.g., ~/folder resolves to {example_path}). Never guess /home/user."
    )


def _is_local_host(base_url: str) -> bool:
    """Return True when base_url targets a loopback, unspecified, or .local host."""
    raw = (base_url or "").strip()
    if not raw:
        return False
    # Prefix '//' when scheme is omitted so urlparse extracts hostname/IPv6 brackets
    # instead of treating '127.0.0.1:1234/v1' as a URL scheme.
    parse_target = raw if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", raw) else f"//{raw}"
    host = (urlparse(parse_target).hostname or "").strip().lower().rstrip(".")
    if not host:
        return False
    return host in _LOCAL_HOSTS or host.endswith(".local")


def normalize_provider_base_url(raw_url: str, *, default_local_scheme: str = "http") -> str:
    """Normalize a provider base URL without overriding an explicit http(s) scheme.

    Local servers (LM Studio, llama.cpp, Jan, LocalAI, vLLM, Ollama) default to http://
    when no scheme is supplied; remote cloud hosts default to https:// to avoid downgrade.
    """
    cleaned = (raw_url or "").strip().rstrip("/")
    if not cleaned:
        return ""
    if cleaned.lower().startswith(("http://", "https://")):
        return cleaned
    scheme = default_local_scheme if _is_local_host(cleaned) else "https"
    return f"{scheme}://{cleaned}"


def _truncate_detail(text: str, *, secret_to_redact: str = "") -> str:
    cleaned = text.strip()
    if secret_to_redact:
        cleaned = cleaned.replace(secret_to_redact, "[REDACTED]")
    if len(cleaned) > _MAX_ERROR_DETAIL_CHARS:
        return f"{cleaned[:_MAX_ERROR_DETAIL_CHARS]}..."
    return cleaned


def _decode_arguments(raw_args: Any) -> dict[str, Any]:
    if isinstance(raw_args, dict):
        return raw_args
    if isinstance(raw_args, str):
        if not raw_args.strip():
            return {}
        try:
            parsed = json.loads(raw_args)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _parse_fallback_call_object(
    obj: Any,
    allowed_tool_names: set[str],
    idx: int,
) -> dict[str, Any] | None:
    if not isinstance(obj, dict):
        return None
    name = obj.get("name")
    if not isinstance(name, str) or name not in allowed_tool_names:
        return None
    if "arguments" not in obj or obj["arguments"] is None:
        arguments: dict[str, Any] = {}
    elif isinstance(obj["arguments"], dict):
        arguments = obj["arguments"]
    elif isinstance(obj["arguments"], str):
        raw_args = obj["arguments"].strip()
        if not raw_args:
            arguments = {}
        else:
            try:
                parsed_args = json.loads(raw_args)
            except json.JSONDecodeError:
                return None
            if not isinstance(parsed_args, dict):
                return None
            arguments = parsed_args
    else:
        return None
    return {
        "id": f"call_{idx}",
        "name": name,
        "arguments": arguments,
    }


def _extract_fallback_tool_calls(
    content: str,
    allowed_tool_names: set[str],
) -> list[dict[str, Any]]:
    """Parse tool-call JSON emitted in assistant content when Ollama returns tool_calls=None.

    Small local models (e.g. qwen2.5-coder:3b) occasionally emit bare JSON,
    markdown-fenced JSON, or <tool_call>...</tool_call> blocks directly in content.
    Only known tools in ``allowed_tool_names`` with valid dict/object arguments are accepted.
    """
    stripped = content.strip()
    if not stripped or not allowed_tool_names:
        return []

    tag_matches = _TOOL_CALL_TAG_RE.findall(stripped)
    if tag_matches:
        extracted: list[dict[str, Any]] = []
        for raw_candidate in tag_matches:
            candidate = raw_candidate.strip()
            fence_match = _CODE_FENCE_RE.match(candidate)
            if fence_match:
                candidate = fence_match.group(1).strip()
            if not (candidate.startswith("{") or candidate.startswith("[")):
                return []
            try:
                parsed = json.loads(candidate)
            except json.JSONDecodeError:
                return []
            items = parsed if isinstance(parsed, list) else [parsed]
            if not items:
                return []
            for item in items:
                entry = _parse_fallback_call_object(item, allowed_tool_names, len(extracted))
                if entry is None:
                    return []
                extracted.append(entry)
        return extracted

    # Small models often emit prose followed by a fenced ```json tool-call block;
    # scan every fence independently so unrelated code snippets (e.g. bash) do not abort parsing.
    fenced_extracted: list[dict[str, Any]] = []
    for raw_block in _FENCED_BLOCK_RE.findall(stripped):
        block = raw_block.strip()
        if not (block.startswith("{") or block.startswith("[")):
            continue
        try:
            parsed = json.loads(block)
        except json.JSONDecodeError:
            continue
        items = parsed if isinstance(parsed, list) else [parsed]
        if not items:
            continue
        block_calls: list[dict[str, Any]] = []
        valid_block = True
        for item in items:
            entry = _parse_fallback_call_object(
                item,
                allowed_tool_names,
                len(fenced_extracted) + len(block_calls),
            )
            if entry is None:
                valid_block = False
                break
            block_calls.append(entry)
        if valid_block:
            fenced_extracted.extend(block_calls)
    if fenced_extracted:
        return fenced_extracted

    if not (stripped.startswith("{") or stripped.startswith("[")):
        return []
    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError:
        return []
    items = parsed if isinstance(parsed, list) else [parsed]
    if not items:
        return []
    extracted = []
    for item in items:
        entry = _parse_fallback_call_object(item, allowed_tool_names, len(extracted))
        if entry is None:
            return []
        extracted.append(entry)
    return extracted


def _normalize_tool_calls(raw_calls: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_calls, list):
        return []
    normalized: list[dict[str, Any]] = []
    for idx, call in enumerate(raw_calls):
        if not isinstance(call, dict):
            continue
        fn = call.get("function")
        if not isinstance(fn, dict):
            continue
        name = fn.get("name")
        if not isinstance(name, str) or not name.strip():
            continue
        raw_id = call.get("id")
        call_id = raw_id if isinstance(raw_id, str) and raw_id.strip() else f"call_{idx}"
        arguments = _decode_arguments(fn.get("arguments"))
        extra_fields = {
            k: v for k, v in call.items() if k not in {"id", "type", "function"}
        }
        entry: dict[str, Any] = {
            "id": call_id,
            "name": name.strip(),
            "arguments": arguments,
        }
        # Preserve provider metadata (e.g., extra_content/thought_signature) for Turn 2 replay.
        if extra_fields:
            entry["extra"] = extra_fields
        normalized.append(entry)
    return normalized


_NON_OLLAMA_KEYS = frozenset({"extra_content", "reasoning_content"})


def _normalize_messages_for_ollama(
    messages: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Copy messages ensuring tool_calls[].function.arguments are dicts for Ollama.

    Also strips non-Ollama provider fields (extra_content, reasoning_content) from
    messages and tool-call entries so Ollama payloads stay strictly clean.
    """
    prepared: list[dict[str, Any]] = []
    for msg in messages:
        new_msg = {k: v for k, v in msg.items() if k not in _NON_OLLAMA_KEYS}
        tool_calls = new_msg.get("tool_calls")
        if new_msg.get("role") == "assistant" and isinstance(tool_calls, list):
            new_calls: list[dict[str, Any]] = []
            for call in tool_calls:
                if isinstance(call, dict):
                    new_call = {
                        k: v for k, v in call.items() if k not in _NON_OLLAMA_KEYS
                    }
                    if isinstance(new_call.get("function"), dict):
                        fn = dict(new_call["function"])
                        fn["arguments"] = _decode_arguments(fn.get("arguments"))
                        new_call["function"] = fn
                    new_calls.append(new_call)
                else:
                    new_calls.append(call)
            new_msg["tool_calls"] = new_calls
        prepared.append(new_msg)
    return prepared


class BaseLLMProvider(ABC):
    """Abstract provider interface normalizing Ollama and OpenAI-compatible backends."""

    @abstractmethod
    async def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        temperature: float,
        num_ctx: int | None = None,
        max_tokens: int | None = None,
    ) -> LLMResponse:
        """Send a chat completion request and return a normalized LLMResponse."""


class OllamaProvider(BaseLLMProvider):
    """Mode A provider targeting the local Ollama HTTP API."""

    def __init__(
        self,
        base_url: str,
        model: str,
        keep_alive: str = OLLAMA_DEFAULT_KEEP_ALIVE,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = normalize_provider_base_url(base_url)
        self.model = model
        self.keep_alive = keep_alive
        self._transport = transport

    def _client(self, timeout: httpx.Timeout | float | None = None) -> httpx.AsyncClient:
        effective_timeout = (
            timeout
            if timeout is not None
            else httpx.Timeout(_CHAT_TIMEOUT_SEC, connect=_CONNECT_TIMEOUT_SEC)
        )
        # Never let HTTP_PROXY/HTTPS_PROXY intercept loopback traffic to Ollama.
        return httpx.AsyncClient(
            trust_env=False,
            timeout=effective_timeout,
            transport=self._transport,
        )

    async def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        temperature: float,
        num_ctx: int | None = None,
        max_tokens: int | None = None,
    ) -> LLMResponse:
        options: dict[str, Any] = {
            "num_ctx": num_ctx or OLLAMA_DEFAULT_NUM_CTX,
            "temperature": temperature,
        }
        if max_tokens is not None:
            options["num_predict"] = int(max_tokens)
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": _normalize_messages_for_ollama(messages),
            "stream": False,
            "keep_alive": self.keep_alive,
            "options": options,
        }
        # Omit empty tools lists so single-shot completions stay clean across providers.
        if tools:
            payload["tools"] = tools
        url = f"{self.base_url}/api/chat"
        try:
            async with self._client() as client:
                resp = await client.post(url, json=payload)
        except httpx.RequestError as exc:
            raise LLMUnavailableError(
                f"Local Ollama service is unreachable at {self.base_url}: {exc}"
            ) from exc

        if resp.status_code >= 400:
            detail = _truncate_detail(resp.text)
            raise LLMUnavailableError(
                f"Local Ollama returned HTTP {resp.status_code}: {detail}"
            )

        data = resp.json()
        message = data.get("message") if isinstance(data, dict) else {}
        if not isinstance(message, dict):
            message = {}
        content = message.get("content") or ""
        if not isinstance(content, str):
            content = str(content)
        tool_calls = _normalize_tool_calls(message.get("tool_calls", []))
        if not tool_calls and content.strip():
            allowed_tool_names = {
                t["function"]["name"]
                for t in tools
                if isinstance(t, dict)
                and isinstance(t.get("function"), dict)
                and isinstance(t["function"].get("name"), str)
                and t["function"]["name"].strip()
            }
            if allowed_tool_names:
                fallback_calls = _extract_fallback_tool_calls(content, allowed_tool_names)
                if fallback_calls:
                    tool_calls = fallback_calls
                    content = ""
        model_name = data.get("model") if isinstance(data, dict) else self.model
        extra_message_fields = {
            k: v
            for k, v in message.items()
            if k not in {"role", "content", "tool_calls"}
        }
        return LLMResponse(
            content=content,
            tool_calls=tool_calls,
            model=model_name or self.model,
            extra_message_fields=extra_message_fields,
        )

    async def wake(self) -> None:
        """Load the configured Ollama model into memory without generating text."""
        payload = {
            "model": self.model,
            "prompt": "",
            "keep_alive": self.keep_alive,
            "stream": False,
        }
        url = f"{self.base_url}/api/generate"
        try:
            async with self._client() as client:
                resp = await client.post(url, json=payload)
        except httpx.RequestError as exc:
            raise LLMUnavailableError(
                f"Local Ollama service is unreachable at {self.base_url}: {exc}"
            ) from exc

        if resp.status_code >= 400:
            detail = _truncate_detail(resp.text)
            raise LLMUnavailableError(
                f"Local Ollama failed to wake (HTTP {resp.status_code}): {detail}"
            )

    async def unload(self) -> None:
        """Request Ollama to unload the model immediately; ignore connection failures."""
        payload = {
            "model": self.model,
            "prompt": "",
            "keep_alive": 0,
            "stream": False,
        }
        url = f"{self.base_url}/api/generate"
        try:
            async with self._client(timeout=_CONNECT_TIMEOUT_SEC) as client:
                await client.post(url, json=payload)
        except httpx.HTTPError:
            # Toggling Master LLM OFF must always succeed even if Ollama is stopped.
            return

    async def is_model_loaded(self) -> bool:
        """Probe Ollama /api/ps to check whether self.model is currently loaded."""
        url = f"{self.base_url}/api/ps"
        try:
            async with self._client(timeout=_PS_PROBE_TIMEOUT_SEC) as client:
                resp = await client.get(url)
            if resp.status_code >= 400:
                return False
            data = resp.json()
        except (httpx.HTTPError, ValueError):
            return False

        models = data.get("models") if isinstance(data, dict) else None
        if not isinstance(models, list):
            return False
        accepted = {self.model, f"{self.model}:latest"}
        return any(
            isinstance(entry, dict) and entry.get("name") in accepted
            for entry in models
        )

    async def list_models(self) -> list[str]:
        """Fetch installed Ollama model names from /api/tags (sorted, unique)."""
        url = f"{self.base_url}/api/tags"
        try:
            async with self._client(timeout=_MODEL_LIST_TIMEOUT_SEC) as client:
                resp = await client.get(url)
        except httpx.RequestError as exc:
            raise LLMUnavailableError(
                f"Local Ollama service is unreachable at {self.base_url}: {exc}"
            ) from exc

        if resp.status_code >= 400:
            detail = _truncate_detail(resp.text)
            raise LLMUnavailableError(
                f"Local Ollama returned HTTP {resp.status_code}: {detail}"
            )

        try:
            data = resp.json()
        except ValueError as exc:
            raise LLMUnavailableError(
                f"Local Ollama returned invalid JSON from {url}"
            ) from exc

        entries = data.get("models") if isinstance(data, dict) else None
        if not isinstance(entries, list):
            return []
        names: set[str] = set()
        for entry in entries:
            if isinstance(entry, dict):
                name = str(entry.get("name") or entry.get("model") or "").strip()
                if name:
                    names.add(name)
        return sorted(names)


class OpenAICompatibleProvider(BaseLLMProvider):
    """Mode B provider targeting any OpenAI-compatible /chat/completions endpoint."""

    def __init__(
        self,
        base_url: str,
        api_key: str = "",
        model: str = "",
        provider_label: str = "",
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = normalize_provider_base_url(base_url)
        self.api_key = (api_key or "").strip()
        self.model = model
        self.provider_label = provider_label
        self._transport = transport

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        # Omit Authorization completely when api_key is empty so keyless local servers
        # (LM Studio, llama.cpp, Jan, LocalAI, vLLM) do not reject a malformed Bearer header.
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    async def list_models(self) -> list[str]:
        """Discover available model IDs via GET {base_url}/models (sorted, unique)."""
        trust_env = not _is_local_host(self.base_url)
        url = f"{self.base_url}/models"
        try:
            async with httpx.AsyncClient(
                trust_env=trust_env,
                timeout=_MODEL_LIST_TIMEOUT_SEC,
                transport=self._transport,
            ) as client:
                resp = await client.get(url, headers=self._headers())
        except httpx.RequestError as exc:
            detail = _truncate_detail(str(exc), secret_to_redact=self.api_key)
            raise LLMUnavailableError(
                f"External LLM API is unreachable at {self.base_url}: {detail}"
            ) from None

        if resp.status_code >= 400:
            detail = _truncate_detail(resp.text, secret_to_redact=self.api_key)
            mapped_status = 502 if resp.status_code >= 500 else resp.status_code
            raise LLMError(
                f"External LLM API returned HTTP {resp.status_code}: {detail}",
                status_code=mapped_status,
                error_code="LLM_API_ERROR",
            )

        try:
            data = resp.json()
        except ValueError as exc:
            raise LLMUnavailableError(
                f"External LLM API returned invalid JSON from {url}"
            ) from exc

        entries = data.get("data") if isinstance(data, dict) else data
        if not isinstance(entries, list):
            return []
        model_ids: set[str] = set()
        for entry in entries:
            if isinstance(entry, dict):
                mid = str(entry.get("id") or entry.get("name") or "").strip()
                if mid:
                    model_ids.add(mid)
            elif isinstance(entry, str) and entry.strip():
                model_ids.add(entry.strip())
        return sorted(model_ids)

    async def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        temperature: float,
        num_ctx: int | None = None,
        max_tokens: int | None = None,
    ) -> LLMResponse:
        del num_ctx  # OpenAI-compatible chat completions do not use Ollama's num_ctx option.
        trust_env = not _is_local_host(self.base_url)
        timeout = httpx.Timeout(_CHAT_TIMEOUT_SEC, connect=_CONNECT_TIMEOUT_SEC)
        url = f"{self.base_url}/chat/completions"
        headers = self._headers()
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
        }
        # OpenAI-compatible APIs may reject empty tools arrays or tool_choice without tools.
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        if max_tokens is not None:
            payload["max_tokens"] = int(max_tokens)

        try:
            async with httpx.AsyncClient(
                trust_env=trust_env,
                timeout=timeout,
                transport=self._transport,
            ) as client:
                resp = await client.post(url, headers=headers, json=payload)
        except httpx.RequestError as exc:
            detail = _truncate_detail(str(exc), secret_to_redact=self.api_key)
            raise LLMUnavailableError(
                f"External LLM API is unreachable at {self.base_url}: {detail}"
            ) from None

        if resp.status_code >= 400:
            detail = _truncate_detail(resp.text, secret_to_redact=self.api_key)
            mapped_status = 502 if resp.status_code >= 500 else resp.status_code
            raise LLMError(
                f"External LLM API returned HTTP {resp.status_code}: {detail}",
                status_code=mapped_status,
                error_code="LLM_API_ERROR",
            )

        data = resp.json()
        choices = data.get("choices") if isinstance(data, dict) else None
        message: dict[str, Any] = {}
        if isinstance(choices, list) and choices and isinstance(choices[0], dict):
            raw_msg = choices[0].get("message")
            if isinstance(raw_msg, dict):
                message = raw_msg

        content = message.get("content") or ""
        if not isinstance(content, str):
            content = str(content)
        tool_calls = _normalize_tool_calls(message.get("tool_calls", []))
        if not tool_calls and content.strip():
            allowed_tool_names = {
                t["function"]["name"]
                for t in tools
                if isinstance(t, dict)
                and isinstance(t.get("function"), dict)
                and isinstance(t["function"].get("name"), str)
                and t["function"]["name"].strip()
            }
            if allowed_tool_names:
                fallback_calls = _extract_fallback_tool_calls(content, allowed_tool_names)
                if fallback_calls:
                    tool_calls = fallback_calls
                    content = ""
        model_name = data.get("model") if isinstance(data, dict) else self.model
        extra_message_fields = {
            k: v
            for k, v in message.items()
            if k not in {"role", "content", "tool_calls"}
        }
        return LLMResponse(
            content=content,
            tool_calls=tool_calls,
            model=model_name or self.model,
            extra_message_fields=extra_message_fields,
        )


class LLMManager:
    """Orchestrates provider switching, lifecycle state, context assembly, and tool loops."""

    def __init__(
        self,
        db: Database,
        secrets_store: SecretsStore,
        tool_registry: ToolRegistry,
        *,
        clock: Callable[[], float] = time.monotonic,
        ollama_transport: httpx.AsyncBaseTransport | None = None,
        external_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.db = db
        self.secrets_store = secrets_store
        self.tool_registry = tool_registry
        self._clock = clock
        self._ollama_transport = ollama_transport
        self._external_transport = external_transport
        self._ollama_active: bool = False
        self._last_activity_mono: float | None = None
        self._last_activity_iso: str | None = None
        self._active_ui_chat_tasks: set[asyncio.Task[Any]] = set()

    def _build_ollama_provider(self, settings: dict[str, Any]) -> OllamaProvider:
        return OllamaProvider(
            base_url=settings["ollama_base_url"],
            model=settings["ollama_model"],
            keep_alive=settings["ollama_keep_alive"],
            transport=self._ollama_transport,
        )

    def _build_external_provider(self, settings: dict[str, Any]) -> OpenAICompatibleProvider:
        base_url = normalize_provider_base_url(settings["external_base_url"])
        model_name = settings["external_model_name"].strip()
        is_local = _is_local_host(base_url)
        api_key = (self.secrets_store.get_secret(_EXTERNAL_API_KEY_SECRET) or "").strip()
        # Require an API key strictly for remote (non-local) OpenAI-compatible endpoints;
        # local servers (LM Studio, llama.cpp, Jan, LocalAI, vLLM) run keyless by default.
        if not base_url or not model_name or (not is_local and not api_key):
            raise LLMConfigError(
                "External LLM configuration requires base_url, model_name, and an API key"
            )
        return OpenAICompatibleProvider(
            base_url=base_url,
            api_key=api_key,
            model=model_name,
            provider_label=settings["external_provider_label"],
            transport=self._external_transport,
        )

    async def list_available_models(
        self,
        *,
        provider_mode: str | None = None,
        base_url: str | None = None,
        api_key: str | None = None,
    ) -> dict[str, Any]:
        """Discover models from saved settings or unsaved form overrides."""
        settings = self.db.get_llm_settings()
        mode = (provider_mode or settings["provider_mode"]).strip().lower()
        if mode == "ollama":
            raw_url = (
                base_url
                if base_url is not None and base_url.strip()
                else settings["ollama_base_url"]
            )
            effective_url = normalize_provider_base_url(raw_url)
            if not effective_url:
                raise LLMConfigError("Ollama base_url is required to fetch models")
            models = await OllamaProvider(
                base_url=effective_url,
                model="",
                transport=self._ollama_transport,
            ).list_models()
            return {"provider_mode": mode, "base_url": effective_url, "models": models}

        if mode == "external":
            raw_url = (
                base_url
                if base_url is not None and base_url.strip()
                else settings["external_base_url"]
            )
            effective_url = normalize_provider_base_url(raw_url)
            if not effective_url:
                raise LLMConfigError("External LLM base_url is required to fetch models")
            effective_key = (
                api_key.strip()
                if api_key is not None and api_key.strip()
                else (self.secrets_store.get_secret(_EXTERNAL_API_KEY_SECRET) or "")
            )
            models = await OpenAICompatibleProvider(
                base_url=effective_url,
                api_key=effective_key,
                model="",
                transport=self._external_transport,
            ).list_models()
            return {"provider_mode": mode, "base_url": effective_url, "models": models}

        raise LLMConfigError(f"Unsupported provider_mode: {mode}")

    def _mark_ollama_active(self) -> None:
        self._ollama_active = True
        self._last_activity_mono = self._clock()
        self._last_activity_iso = _utc_now_iso()

    def _compute_state(self, settings: dict[str, Any]) -> LLMState:
        if not settings["llm_enabled"]:
            return LLMState.OFF
        if settings["provider_mode"] == "external":
            return LLMState.API_READY
        if self._ollama_active and self._last_activity_mono is not None:
            keep_alive_sec = parse_keep_alive_seconds(settings["ollama_keep_alive"])
            if keep_alive_sec > 0 and (self._clock() - self._last_activity_mono) < keep_alive_sec:
                return LLMState.ACTIVE
            self._ollama_active = False
        return LLMState.IDLE

    async def get_status(self, probe_ollama: bool = False) -> dict[str, Any]:
        """Return display-safe status and settings (never exposing raw API keys)."""
        settings = self.db.get_llm_settings()
        if probe_ollama and settings["llm_enabled"] and settings["provider_mode"] == "ollama":
            loaded = await self._build_ollama_provider(settings).is_model_loaded()
            if loaded:
                if not self._ollama_active:
                    self._mark_ollama_active()
            else:
                self._ollama_active = False

        state = self._compute_state(settings)
        has_api_key = self.secrets_store.has_secret(_EXTERNAL_API_KEY_SECRET)
        masked_api_key = self.secrets_store.get_masked_secret(_EXTERNAL_API_KEY_SECRET)
        is_external = settings["provider_mode"] == "external"

        return {
            "state": state.value,
            "provider_mode": settings["provider_mode"],
            "llm_enabled": settings["llm_enabled"],
            "auto_wake_for_agents": settings["auto_wake_for_agents"],
            "model": settings["external_model_name"] if is_external else settings["ollama_model"],
            "provider_label": settings["external_provider_label"] if is_external else "Ollama",
            "ollama_base_url": settings["ollama_base_url"],
            "ollama_model": settings["ollama_model"],
            "ollama_keep_alive": settings["ollama_keep_alive"],
            "ollama_num_ctx": settings["ollama_num_ctx"],
            "ollama_temperature": settings["ollama_temperature"],
            "external_provider_label": settings["external_provider_label"],
            "external_base_url": settings["external_base_url"],
            "external_model_name": settings["external_model_name"],
            "external_is_local": _is_local_host(settings["external_base_url"]),
            "has_api_key": has_api_key,
            "masked_api_key": masked_api_key,
            "allowed_roots": settings["allowed_roots"],
            "last_activity_at": self._last_activity_iso,
        }

    async def set_enabled(self, enabled: bool) -> dict[str, Any]:
        """Enable or disable the master LLM toggle, unloading Ollama when turned OFF."""
        settings = self.db.update_llm_settings({"llm_enabled": bool(enabled)})
        if not enabled:
            self._ollama_active = False
            self._last_activity_mono = None
            if settings["provider_mode"] == "ollama":
                await self._build_ollama_provider(settings).unload()
        return await self.get_status()

    async def wake(self) -> dict[str, Any]:
        """Explicitly load the local Ollama model and transition IDLE -> ACTIVE."""
        settings = self.db.get_llm_settings()
        if not settings["llm_enabled"]:
            raise LLMDisabledError("LLM is disabled (OFF)")
        if settings["provider_mode"] == "external":
            return await self.get_status()
        await self._build_ollama_provider(settings).wake()
        self._mark_ollama_active()
        return await self.get_status()

    def build_context_messages(
        self,
        user_message: str,
        settings: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Assemble context strictly as: system -> pinned (<=5) -> rolling unpinned -> user."""
        effective_settings = settings if settings is not None else self.db.get_llm_settings()
        system_prompt = _build_system_prompt(effective_settings)
        messages: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]
        pinned = self.db.list_pinned_messages()
        pinned_ids = {msg["id"] for msg in pinned}
        for msg in pinned:
            messages.append(_format_history_message(msg))

        rolling = self.db.get_rolling_unpinned_messages(limit=ROLLING_CHAT_BUFFER_SIZE)
        for msg in rolling:
            if msg["id"] in pinned_ids:
                continue
            messages.append(_format_history_message(msg))

        messages.append({"role": "user", "content": user_message})
        return messages

    async def _execute_response_tool_calls(
        self,
        response: LLMResponse,
        messages: list[dict[str, Any]],
        traces: list[dict[str, Any]],
        *,
        requester: str,
    ) -> None:
        """Append assistant tool calls, execute each call, and append serialized tool results."""
        assistant_tool_calls: list[dict[str, Any]] = []
        for tc in response.tool_calls:
            extra = tc.get("extra")
            extra_dict = extra if isinstance(extra, dict) else {}
            # Replay provider metadata (e.g., extra_content/thought_signature) in-flight
            # without allowing it to overwrite core OpenAI tool-call fields.
            assistant_tool_calls.append(
                {
                    **{
                        k: v
                        for k, v in extra_dict.items()
                        if k not in {"id", "type", "function"}
                    },
                    "id": tc["id"],
                    "type": "function",
                    "function": {
                        "name": tc["name"],
                        "arguments": json.dumps(tc["arguments"]),
                    },
                }
            )
        safe_extra_message_fields = {
            k: v
            for k, v in response.extra_message_fields.items()
            if k not in {"role", "content", "tool_calls"}
        }
        messages.append(
            {
                **safe_extra_message_fields,
                "role": "assistant",
                "content": response.content or "",
                "tool_calls": assistant_tool_calls,
            }
        )
        for tc in response.tool_calls:
            tool_res = await self.tool_registry.execute(
                tc["name"],
                tc["arguments"],
                requester=requester,
            )
            traces.append(
                {
                    "id": tc["id"],
                    "name": tc["name"],
                    "arguments": tc["arguments"],
                    "ok": tool_res["ok"],
                    "result": tool_res.get("result"),
                    "error": tool_res.get("error"),
                }
            )
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tc["id"],
                    "name": tc["name"],
                    "content": json.dumps(tool_res),
                }
            )

    async def chat(self, user_message: str, *, caller: str = "ui") -> dict[str, Any]:
        """Execute a gated chat turn with a bounded tool-calling loop."""
        if not isinstance(user_message, str) or not user_message.strip():
            raise ValueError("user_message must be a non-empty string")
        clean_user_message = user_message.strip()

        settings = self.db.get_llm_settings()
        state = self._compute_state(settings)

        is_agent_caller = caller in _AGENT_CALLERS
        if state == LLMState.OFF:
            raise LLMDisabledError("LLM is disabled (OFF)")
        if (
            settings["provider_mode"] == "ollama"
            and state == LLMState.IDLE
            and is_agent_caller
            and not settings["auto_wake_for_agents"]
        ):
            raise LLMSleepingError("LLM is sleeping (IDLE) and Auto-Wake for Agents is OFF")

        if settings["provider_mode"] == "external":
            provider: BaseLLMProvider = self._build_external_provider(settings)
            num_ctx: int | None = None
        else:
            provider = self._build_ollama_provider(settings)
            num_ctx = settings["ollama_num_ctx"]

        # Build context before persisting so the current user message appears exactly once.
        messages = self.build_context_messages(clean_user_message, settings=settings)
        tools = self.tool_registry.get_openai_tool_schemas()
        temperature = float(settings["ollama_temperature"])
        requester = _REQUESTER_MAP.get(caller, "User")
        traces: list[dict[str, Any]] = []
        assistant_text = ""

        for _ in range(MAX_TOOL_ITERATIONS):
            response = await provider.chat(
                messages,
                tools,
                temperature=temperature,
                num_ctx=num_ctx,
            )
            if settings["provider_mode"] == "ollama":
                self._mark_ollama_active()

            if not response.tool_calls:
                assistant_text = response.content.strip()
                break

            await self._execute_response_tool_calls(
                response,
                messages,
                traces,
                requester=requester,
            )

        # Small local models sometimes claim an action is queued or refuse without emitting
        # a tool call. Retry once with an explicit nudge (never persisted to chat history),
        # then fall back to strict deterministic parsing of the original user message.
        if not _has_layer2_trace(traces) and _looks_like_missed_layer2(
            clean_user_message, assistant_text
        ):
            messages.append({"role": "assistant", "content": assistant_text})
            messages.append({"role": "user", "content": _LAYER2_RECOVERY_NUDGE})
            retry_response = await provider.chat(
                messages,
                tools,
                temperature=temperature,
                num_ctx=num_ctx,
            )
            if settings["provider_mode"] == "ollama":
                self._mark_ollama_active()

            if retry_response.tool_calls:
                await self._execute_response_tool_calls(
                    retry_response,
                    messages,
                    traces,
                    requester=requester,
                )
                followup_response = await provider.chat(
                    messages,
                    tools,
                    temperature=temperature,
                    num_ctx=num_ctx,
                )
                if settings["provider_mode"] == "ollama":
                    self._mark_ollama_active()
                assistant_text = followup_response.content.strip() or _summarize_traces(traces)

            if not _has_layer2_trace(traces):
                default_cwd = (settings.get("allowed_roots") or [str(Path.home())])[0]
                parsed = _parse_deterministic_layer2_fallback(
                    clean_user_message,
                    default_cwd=default_cwd,
                )
                if parsed is not None:
                    fb_tool_name, fb_args = parsed
                    tool_res = await self.tool_registry.execute(
                        fb_tool_name,
                        fb_args,
                        requester=requester,
                    )
                    traces.append(
                        {
                            "id": "fallback-0",
                            "name": fb_tool_name,
                            "arguments": fb_args,
                            "ok": tool_res["ok"],
                            "result": tool_res.get("result"),
                            "error": tool_res.get("error"),
                            "fallback": True,
                        }
                    )
                    if tool_res["ok"]:
                        result_obj = tool_res.get("result") or {}
                        approval_id = result_obj.get("approval_id")
                        approval_row = result_obj.get("approval") or {}
                        summary = str(approval_row.get("summary") or fb_tool_name)
                        assistant_text = (
                            f"Queued for approval #{approval_id}: {summary}. "
                            "Review it in Approvals — nothing has run yet."
                        )
                    else:
                        assistant_text = (
                            f"Could not queue that request: {tool_res.get('error')}"
                        )
                elif _FALSE_QUEUE_CLAIM_RE.search(assistant_text):
                    assistant_text = f"{assistant_text}{_NO_QUEUE_NOTE}"

        if not assistant_text:
            assistant_text = _summarize_traces(traces) if traces else ""

        # Guard against small models mimicking past execution/approval notices when no tool ran.
        if (
            not traces
            and _FAKE_EXEC_CLAIM_RE.search(assistant_text)
            and _NO_TOOL_RAN_NOTE.strip() not in assistant_text
        ):
            assistant_text = f"{assistant_text}{_NO_TOOL_RAN_NOTE}"

        user_msg = self.db.add_chat_message("user", clean_user_message)
        assistant_msg = self.db.add_chat_message(
            "assistant",
            assistant_text,
            tool_calls=traces or None,
        )
        return {
            "user_message": user_msg,
            "assistant_message": assistant_msg,
            "tool_traces": traces,
            "llm_status": await self.get_status(),
        }

    async def run_cancellable_chat(
        self,
        message: str,
        *,
        caller: str = "ui",
    ) -> dict[str, Any]:
        """Run a chat turn inside a tracked task so active generation can be cancelled."""
        task = asyncio.create_task(self.chat(message, caller=caller))
        self._active_ui_chat_tasks.add(task)
        try:
            return await task
        finally:
            self._active_ui_chat_tasks.discard(task)

    def cancel_active_chats(self) -> int:
        """Cancel all in-flight tracked chat tasks and return the count cancelled."""
        cancelled = 0
        for task in list(self._active_ui_chat_tasks):
            if not task.done():
                task.cancel()
                cancelled += 1
        return cancelled

    async def complete(
        self,
        *,
        prompt: str | None = None,
        messages: list[dict[str, Any]] | None = None,
        system_prompt: str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        caller: str = "local_agent",
    ) -> dict[str, Any]:
        """Run a single-shot stateless completion without tool execution or chat persistence."""
        clean_system = system_prompt.strip() if isinstance(system_prompt, str) else ""
        built_messages: list[dict[str, Any]] = []

        if messages is not None and len(messages) > 0:
            for item in messages:
                if not isinstance(item, dict):
                    raise ValueError("Each message must be an object with role and content")
                role = item.get("role")
                content = item.get("content")
                if role not in _VALID_COMPLETE_ROLES or not isinstance(content, str):
                    raise ValueError(
                        "Each message must have role in {'system', 'user', 'assistant'} "
                        "and string content"
                    )
                built_messages.append({"role": role, "content": content})
            if clean_system and built_messages[0]["role"] != "system":
                built_messages.insert(0, {"role": "system", "content": clean_system})
        elif isinstance(prompt, str) and prompt.strip():
            if clean_system:
                built_messages.append({"role": "system", "content": clean_system})
            built_messages.append({"role": "user", "content": prompt.strip()})
        else:
            raise ValueError("Either a non-empty prompt or a non-empty messages list is required")

        settings = self.db.get_llm_settings()
        state = self._compute_state(settings)
        is_agent_caller = caller in _AGENT_CALLERS

        if state == LLMState.OFF:
            raise LLMDisabledError("LLM is disabled (OFF)")
        if (
            settings["provider_mode"] == "ollama"
            and state == LLMState.IDLE
            and is_agent_caller
            and not settings["auto_wake_for_agents"]
        ):
            raise LLMSleepingError("LLM is sleeping (IDLE) and Auto-Wake for Agents is OFF")

        if settings["provider_mode"] == "external":
            provider: BaseLLMProvider = self._build_external_provider(settings)
            num_ctx: int | None = None
        else:
            provider = self._build_ollama_provider(settings)
            num_ctx = settings["ollama_num_ctx"]

        effective_temperature = (
            float(temperature)
            if temperature is not None
            else float(settings["ollama_temperature"])
        )
        # Run with tools=[] so external agents cannot trigger an autonomous tool loop.
        response = await provider.chat(
            built_messages,
            [],
            temperature=effective_temperature,
            num_ctx=num_ctx,
            max_tokens=max_tokens,
        )
        if settings["provider_mode"] == "ollama":
            self._mark_ollama_active()

        content = response.content.strip()
        return {
            "content": content,
            "model": response.model,
            "provider_mode": settings["provider_mode"],
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": content},
                    "finish_reason": "stop",
                }
            ],
        }
