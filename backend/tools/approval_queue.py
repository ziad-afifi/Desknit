"""Layer-2 approval queue, risk classifier, and scoped Tier-2 root-helper runner."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

from backend.config import (
    APPROVAL_EXEC_TIMEOUT_SEC,
    APPROVAL_MAX_OUTPUT_CHARS,
    ROOT_HELPER_ALL_ACTIONS,
    ROOT_HELPER_MUTATING_ACTIONS,
    ROOT_HELPER_PATH,
    ROOT_HELPER_READ_ACTIONS,
)
from backend.db import Database
from backend.os_adapters import OSAdapter
from backend.tools.safe_tools import SafeToolExecutor

_ROOT_HELPER_TIMEOUT_SEC = 15.0
_APPROVAL_RESULT_MAX_CHARS = 4000
_APPROVAL_RESULT_TAIL_LINES = 20

_logger = logging.getLogger(__name__)

_VENV_DIR_NAMES = (".venv", "venv")
_VENV_BIN_DIR_NAMES = ("bin", "Scripts")
_VENV_PYTHON_NAMES = ("python", "python.exe", "python3")

_SUDO_PREFIX_RE = re.compile(r"^\s*sudo\s+", re.IGNORECASE)

_CRITICAL_COMMAND_RE = re.compile(
    r"(?:"
    r"\brm\s+-[a-z]*r[a-z]*f[a-z]*\b|"
    r"\brm\s+-[a-z]*f[a-z]*r[a-z]*\b|"
    r"\bmkfs\b|"
    r"\bdd\s+if=|"
    r"\bshutdown\b|"
    r"\breboot\b|"
    r"\bpoweroff\b|"
    r"\bchmod\s+777\b|"
    r"\bchown\s+-R\b|"
    r"\bcurl\b[^|\n]*\|\s*(?:ba)?sh\b|"
    r"\bwget\b[^|\n]*\|\s*(?:ba)?sh\b|"
    r">\s*/dev/|"
    r"\bformat\s+"
    r")",
    re.IGNORECASE,
)

_HIGH_COMMAND_RE = re.compile(
    r"(?:"
    r"\brm\b|"
    r"\bdel\b|"
    r"\brmdir\b|"
    r"\bapt(?:-get)?\b|"
    r"\bsystemctl\b|"
    r"\bdocker\s+(?:rm|rmi|system\s+prune)\b|"
    r"\bgit\s+(?:reset|clean|push\s+--force)\b|"
    r"\bkill\b|"
    r"\bpkill\b"
    r")",
    re.IGNORECASE,
)


class ApprovalNotFoundError(KeyError):
    """Raised when an approval request ID does not exist."""


class ApprovalStateError(RuntimeError):
    """Raised when an approval request cannot transition from its current state."""


def classify_shell_risk(command: str, requires_sudo: bool = False) -> str:
    """Classify a proposed shell command into critical, high, or medium risk."""
    if requires_sudo or _CRITICAL_COMMAND_RE.search(command):
        return "critical"
    if _HIGH_COMMAND_RE.search(command):
        return "high"
    return "medium"


def _truncate_output(text: str) -> str:
    return text[:APPROVAL_MAX_OUTPUT_CHARS]


def _tail_non_empty_lines(text: str, max_lines: int = _APPROVAL_RESULT_TAIL_LINES) -> list[str]:
    """Return the last `max_lines` lines after trimming trailing blank lines."""
    if not text:
        return []
    lines = text.splitlines()
    while lines and not lines[-1].strip():
        lines.pop()
    return lines[-max_lines:]


def _format_approval_result_content(approval: dict[str, Any]) -> str:
    """Format a finalized approval outcome as plain text for chat and LLM rolling context."""
    approval_id = approval["id"]
    tool_name = approval["tool_name"]
    status = approval["status"]
    summary = str(approval.get("summary") or "")
    cwd = str(approval.get("cwd") or "").strip()
    returncode = approval.get("returncode")

    if status == "REJECTED":
        header_lines = [
            f"Approval #{approval_id} ({tool_name}) REJECTED by user — not executed.",
            f"Target: {summary}",
        ]
        return "\n".join(header_lines)

    exit_part = f" exit {returncode}" if returncode is not None else ""
    header_lines = [
        f"Approval #{approval_id} ({tool_name}) {status}{exit_part}",
        f"Target: {summary}",
    ]
    if cwd:
        header_lines.append(f"cwd: {cwd}")
    header = "\n".join(header_lines)

    stdout_tail = _tail_non_empty_lines(str(approval.get("output") or ""))
    stderr_tail = _tail_non_empty_lines(str(approval.get("error") or ""))
    if not stdout_tail and not stderr_tail:
        return header

    body_parts: list[str] = []
    if stdout_tail:
        body_parts.append("\n".join(stdout_tail))
    if stderr_tail:
        body_parts.append("[stderr]\n" + "\n".join(stderr_tail))
    output_marker = f"--- output (last {_APPROVAL_RESULT_TAIL_LINES} lines) ---"
    body = "\n".join(body_parts)
    full = f"{header}\n{output_marker}\n{body}"
    if len(full) <= _APPROVAL_RESULT_MAX_CHARS:
        return full

    # Preserve the header and marker; truncate from the start of the output body.
    prefix = f"{header}\n{output_marker}\n...[truncated]\n"
    remaining = max(0, _APPROVAL_RESULT_MAX_CHARS - len(prefix))
    if remaining == 0:
        return header[:_APPROVAL_RESULT_MAX_CHARS]
    return prefix + body[-remaining:]


def _detect_project_venv_bin(cwd: Path) -> Path | None:
    """Locate a project-local virtualenv bin/Scripts directory inside `cwd`.

    Rejects symlinked venv directories that resolve outside `cwd` so an untrusted
    repository cannot redirect approved commands to an arbitrary external binary path.
    """
    cwd_resolved = cwd.resolve()
    for venv_name in _VENV_DIR_NAMES:
        venv_dir = cwd / venv_name
        for bin_name in _VENV_BIN_DIR_NAMES:
            candidate = venv_dir / bin_name
            try:
                resolved = candidate.resolve()
                resolved.relative_to(cwd_resolved)
            except (OSError, ValueError):
                continue
            if not resolved.is_dir():
                continue
            if any((resolved / py_name).is_file() for py_name in _VENV_PYTHON_NAMES):
                return resolved
    return None


def _pending_response(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "status": "pending_approval",
        "approval_id": row["id"],
        "approval": row,
        "message": "Queued for user approval in Desknit UI. Not executed yet.",
    }


class ApprovalQueue:
    """Manages Layer-2 approval requests, Tier-2 root-helper calls, and UI-gated execution."""

    def __init__(
        self,
        db: Database,
        safe_tools: SafeToolExecutor,
        os_adapter: OSAdapter,
        *,
        helper_path: Path = ROOT_HELPER_PATH,
        exec_timeout: float = APPROVAL_EXEC_TIMEOUT_SEC,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.db = db
        self.safe_tools = safe_tools
        self.os_adapter = os_adapter
        self.helper_path = Path(helper_path)
        self.exec_timeout = float(exec_timeout)
        self._on_event = on_event

    def _emit_raw(self, payload: dict[str, Any]) -> None:
        if self._on_event is None:
            return
        try:
            self._on_event(payload)
        except Exception:
            # Event listener failures must never break queueing or execution state.
            return

    def _emit(self, event_type: str, approval: dict[str, Any]) -> None:
        payload = {
            "type": event_type,
            "approval": approval,
            "pending_count": self.db.count_pending_approvals(),
        }
        self._emit_raw(payload)

    def _post_approval_result_to_chat(self, approval: dict[str, Any]) -> None:
        """Persist one summary chat message for a finalized approval and broadcast it."""
        approval_id = approval["id"]
        status = approval["status"]
        tool_name = approval["tool_name"]
        summary = str(approval.get("summary") or "")
        rc = None if status == "REJECTED" else approval.get("returncode")
        content = _format_approval_result_content(approval)
        tool_calls = [
            {
                "id": f"approval-{approval_id}",
                "name": "approval_result",
                "arguments": {"approval_id": approval_id},
                "ok": status == "EXECUTED",
                "result": {
                    "approval_id": approval_id,
                    "status": status,
                    "returncode": rc,
                    "tool_name": tool_name,
                    "summary": summary,
                },
                "error": None,
            }
        ]
        try:
            msg = self.db.add_chat_message(
                role="assistant",
                content=content,
                tool_calls=tool_calls,
                tool_name="approval_result",
            )
        except Exception:
            # Chat-insert failures must never break approval state transitions.
            _logger.exception(
                "Failed to post approval #%s result into chat history", approval_id
            )
            return
        self._emit_raw({"type": "chat_message_added", "message": msg})

    def _assert_not_workspace_root(self, target: Path) -> None:
        home_resolved = Path.home().resolve()
        raw_roots = self.db.get_llm_settings().get("allowed_roots", [])
        resolved_allowed_roots = {
            Path(root).expanduser().resolve()
            for root in raw_roots
            if isinstance(root, str) and root.strip()
        }
        if target == home_resolved or target in resolved_allowed_roots:
            raise PermissionError(
                f"Refusing to delete home directory or configured workspace root: {target}"
            )

    # --- Queueing methods (NEVER execute mutating operations directly) ---

    def propose_delete_path(
        self,
        path: str,
        reason: str = "",
        requester: str = "User",
    ) -> dict[str, Any]:
        """Validate a path and queue a PENDING delete_path approval request."""
        target = self.safe_tools.resolve_safe_path(path)
        self._assert_not_workspace_root(target)
        if not target.exists():
            raise FileNotFoundError(f"Path not found: {target}")

        is_dir = target.is_dir()
        risk = "critical" if is_dir else "high"
        clean_reason = reason if isinstance(reason, str) else str(reason)
        row = self.db.create_approval_request(
            tool_name="delete_path",
            arguments={"path": str(target), "reason": clean_reason},
            summary=f"Delete {'directory' if is_dir else 'file'}: {target}",
            reason=clean_reason,
            cwd=str(target.parent),
            risk_level=risk,
            requires_sudo=False,
            requester=requester,
        )
        self._emit("approval_created", row)
        return _pending_response(row)

    def propose_shell_command(
        self,
        command: str,
        cwd: str,
        reason: str = "",
        requires_sudo: bool = False,
        requester: str = "User",
    ) -> dict[str, Any]:
        """Validate a shell proposal and queue a PENDING approval request."""
        if not isinstance(command, str) or not command.strip():
            raise ValueError("command must be a non-empty string")

        cwd_path = self.safe_tools.resolve_safe_path(cwd)
        if not cwd_path.exists():
            raise FileNotFoundError(f"Working directory not found: {cwd_path}")
        if not cwd_path.is_dir():
            raise NotADirectoryError(f"Working directory is not a directory: {cwd_path}")

        clean_cmd = command.strip()
        effective_sudo = bool(requires_sudo)
        # Strip leading `sudo ` so approved elevation always uses Tier-3 pkexec/UAC
        # instead of hanging on a headless stdin password prompt.
        if _SUDO_PREFIX_RE.match(clean_cmd):
            clean_cmd = _SUDO_PREFIX_RE.sub("", clean_cmd, count=1).strip()
            effective_sudo = True
            if not clean_cmd:
                raise ValueError("command must not be empty after stripping sudo")

        risk = classify_shell_risk(clean_cmd, effective_sudo)
        clean_reason = reason if isinstance(reason, str) else str(reason)
        arguments: dict[str, Any] = {
            "command": clean_cmd,
            "cwd": str(cwd_path),
            "reason": clean_reason,
            "requires_sudo": effective_sudo,
        }
        if not effective_sudo:
            venv_bin = _detect_project_venv_bin(cwd_path)
            if venv_bin is not None:
                arguments["venv_bin"] = str(venv_bin)
        row = self.db.create_approval_request(
            tool_name="propose_shell_command",
            arguments=arguments,
            summary=clean_cmd,
            reason=clean_reason,
            cwd=str(cwd_path),
            risk_level=risk,
            requires_sudo=effective_sudo,
            requester=requester,
        )
        self._emit("approval_created", row)
        return _pending_response(row)

    async def run_root_helper(
        self,
        action: str,
        reason: str = "",
        requester: str = "User",
    ) -> dict[str, Any]:
        """Run allowlisted read-only helper actions or queue mutating actions for approval."""
        if not isinstance(action, str) or action not in ROOT_HELPER_ALL_ACTIONS:
            allowed = ", ".join(ROOT_HELPER_ALL_ACTIONS)
            raise ValueError(f"Invalid root-helper action {action!r}; expected one of: {allowed}")

        if action in ROOT_HELPER_READ_ACTIONS:
            return await self._exec_root_helper(action)

        # Mutating helper actions must always pass through the Layer-2 Approval Queue.
        assert action in ROOT_HELPER_MUTATING_ACTIONS
        clean_reason = reason if isinstance(reason, str) else str(reason)
        row = self.db.create_approval_request(
            tool_name="run_root_helper",
            arguments={"action": action, "reason": clean_reason},
            summary=f"desknit-root-helper {action}",
            reason=clean_reason,
            risk_level="high",
            requires_sudo=True,
            requester=requester,
        )
        self._emit("approval_created", row)
        return _pending_response(row)

    # --- Tier-2 execution helper ---

    async def _exec_root_helper(self, action: str) -> dict[str, Any]:
        if not isinstance(action, str) or action not in ROOT_HELPER_ALL_ACTIONS:
            allowed = ", ".join(ROOT_HELPER_ALL_ACTIONS)
            raise ValueError(f"Invalid root-helper action {action!r}; expected one of: {allowed}")

        if not self.helper_path.is_file():
            return {
                "ok": False,
                "returncode": 127,
                "output": "",
                "error": (
                    f"Root helper not installed at {self.helper_path}. "
                    "See scripts/desknit.sudoers.example."
                ),
            }

        try:
            proc = await asyncio.create_subprocess_exec(
                "sudo",
                "-n",
                str(self.helper_path),
                action,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                stdout_bytes, stderr_bytes = await asyncio.wait_for(
                    proc.communicate(),
                    timeout=_ROOT_HELPER_TIMEOUT_SEC,
                )
            except TimeoutError:
                proc.kill()
                await proc.wait()
                return {
                    "ok": False,
                    "returncode": 124,
                    "output": "",
                    "error": f"Root helper timed out after {_ROOT_HELPER_TIMEOUT_SEC:.0f}s.",
                }
        except OSError as exc:
            return {
                "ok": False,
                "returncode": 1,
                "output": "",
                "error": _truncate_output(str(exc)),
            }

        rc = proc.returncode if proc.returncode is not None else 1
        stdout_text = stdout_bytes.decode("utf-8", errors="replace")
        stderr_text = stderr_bytes.decode("utf-8", errors="replace")
        return {
            "ok": rc == 0,
            "returncode": rc,
            "output": _truncate_output(stdout_text),
            "error": _truncate_output(stderr_text),
        }

    # --- Explicit UI decision & execution methods ---

    def reject(self, approval_id: int) -> dict[str, Any]:
        """Reject a PENDING approval request without executing it."""
        existing = self.db.get_approval_request(approval_id)
        if existing is None:
            raise ApprovalNotFoundError(f"Approval request not found: {approval_id}")

        updated = self.db.transition_approval_status(
            approval_id,
            "PENDING",
            "REJECTED",
            set_decided=True,
        )
        if updated is None:
            raise ApprovalStateError(
                f"Approval request {approval_id} is not in PENDING state"
            )
        self._emit("approval_updated", updated)
        self._post_approval_result_to_chat(updated)
        return updated

    async def approve_and_execute(self, approval_id: int) -> dict[str, Any]:
        """Atomically claim a PENDING approval request and execute it synchronously."""
        existing = self.db.get_approval_request(approval_id)
        if existing is None:
            raise ApprovalNotFoundError(f"Approval request not found: {approval_id}")

        claimed = self.db.transition_approval_status(
            approval_id,
            "PENDING",
            "APPROVED",
            set_decided=True,
        )
        if claimed is None:
            raise ApprovalStateError(
                f"Approval request {approval_id} is not in PENDING state"
            )

        tool_name = claimed["tool_name"]
        args = claimed["arguments"]

        final_status = "FAILED"
        output = ""
        error = ""
        returncode = 1

        try:
            if tool_name == "delete_path":
                final_status, returncode, output, error = await self._execute_delete_path(args)
            elif tool_name == "propose_shell_command":
                final_status, returncode, output, error = await self._execute_shell_command(args)
            elif tool_name == "run_root_helper":
                res = await self._exec_root_helper(str(args.get("action", "")))
                final_status = "EXECUTED" if res["ok"] else "FAILED"
                returncode = int(res["returncode"])
                output = str(res["output"])
                error = str(res["error"])
            else:
                error = f"Unsupported approval tool: {tool_name}"
        except Exception as exc:
            final_status = "FAILED"
            returncode = 1
            error = _truncate_output(str(exc))

        finalized = self.db.transition_approval_status(
            approval_id,
            "APPROVED",
            final_status,
            output=_truncate_output(output),
            error=_truncate_output(error),
            returncode=returncode,
            set_executed=True,
        )
        if finalized is None:
            raise ApprovalStateError(
                f"Approval request {approval_id} could not be finalized from APPROVED state"
            )
        self._emit("approval_updated", finalized)
        self._post_approval_result_to_chat(finalized)
        return finalized

    async def _execute_delete_path(
        self,
        args: dict[str, Any],
    ) -> tuple[str, int, str, str]:
        # Re-validate path and workspace root at execution time to prevent TOCTOU escapes.
        target = self.safe_tools.resolve_safe_path(str(args.get("path", "")))
        self._assert_not_workspace_root(target)
        if not target.exists():
            raise FileNotFoundError(f"Path not found: {target}")

        if target.is_dir():
            await asyncio.to_thread(shutil.rmtree, target)
        else:
            await asyncio.to_thread(target.unlink)
        return "EXECUTED", 0, f"Deleted: {target}", ""

    async def _execute_shell_command(
        self,
        args: dict[str, Any],
    ) -> tuple[str, int, str, str]:
        command = str(args.get("command", "")).strip()
        if not command:
            raise ValueError("command must be a non-empty string")

        # Re-validate cwd at execution time to prevent TOCTOU escapes.
        cwd_path = self.safe_tools.resolve_safe_path(str(args.get("cwd", "")))
        if not cwd_path.exists():
            raise FileNotFoundError(f"Working directory not found: {cwd_path}")
        if not cwd_path.is_dir():
            raise NotADirectoryError(f"Working directory is not a directory: {cwd_path}")

        if args.get("requires_sudo"):
            rc, out, err = await self.os_adapter.run_elevated_shell(
                command,
                cwd_path,
                timeout=self.exec_timeout,
            )
            return ("EXECUTED" if rc == 0 else "FAILED"), rc, out, err

        # Re-detect the project venv at execution time; never trust the stored arg.
        venv_bin = _detect_project_venv_bin(cwd_path)
        if venv_bin is not None:
            env = {
                "PATH": f"{venv_bin}{os.pathsep}{os.environ.get('PATH', '')}",
                "VIRTUAL_ENV": str(venv_bin.parent),
            }
            proc = await self.os_adapter.spawn_process(command, cwd_path, env=env)
        else:
            proc = await self.os_adapter.spawn_process(command, cwd_path)
        try:
            stdout_bytes, stderr_bytes = await asyncio.wait_for(
                proc.communicate(),
                timeout=self.exec_timeout,
            )
        except TimeoutError:
            await self.os_adapter.kill_process_tree(proc)
            return (
                "FAILED",
                124,
                "",
                f"Command timed out after {self.exec_timeout:.0f}s.",
            )

        rc = proc.returncode if proc.returncode is not None else 1
        out = stdout_bytes.decode("utf-8", errors="replace")
        err = stderr_bytes.decode("utf-8", errors="replace")
        return ("EXECUTED" if rc == 0 else "FAILED"), rc, out, err
