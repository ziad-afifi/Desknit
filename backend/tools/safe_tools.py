"""Layer-1 safe typed tools with strict path sandboxing and zero shell=True calls."""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import sys
from pathlib import Path
from typing import Any

import psutil

from backend.config import get_secrets_path, get_tldr_cache_dir
from backend.db import Database
from backend.os_adapters import OSAdapter
from backend.process_manager import ActionAlreadyRunningError, ProcessManager

_MAX_DIR_ENTRIES = 200
_MIN_READ_BYTES = 1
_DEFAULT_READ_BYTES = 32768
_MAX_READ_BYTES = 65536
_MIN_LOG_TAIL = 1
_DEFAULT_LOG_TAIL = 50
_MAX_LOG_TAIL = 200
_MAX_TLDR_CHARS = 8192

_DOCKER_LIST_TIMEOUT_SEC = 10.0
_DOCKER_ACTION_TIMEOUT_SEC = 15.0
_TLDR_CLI_TIMEOUT_SEC = 10.0
_BYTES_PER_GB = 1024**3

# Strict allowlists prevent option injection (leading '-') and shell/path metacharacters.
_CONTAINER_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$")
_TLDR_COMMAND_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}$")

_POSIX_DENY_DIRS = (
    "/etc",
    "/usr",
    "/boot",
    "/sys",
    "/proc",
    "/dev",
    "/sbin",
)

_WINDOWS_DENY_PREFIXES = (
    r"c:\windows",
    r"c:\program files",
    r"c:\program files (x86)",
    r"c:\programdata",
)


def _is_env_file(name: str) -> bool:
    """Block .env and .env.* secret files while keeping harmless .env.example readable."""
    return name == ".env" or (name.startswith(".env.") and name != ".env.example")


def _is_denied_system_path(target: Path) -> bool:
    """Check POSIX and Windows sensitive system directories against the resolved target."""
    if sys.platform != "win32":
        for raw_deny in _POSIX_DENY_DIRS:
            deny_path = Path(raw_deny)
            if target == deny_path or target.is_relative_to(deny_path):
                return True
            resolved_deny = deny_path.resolve()
            if target == resolved_deny or target.is_relative_to(resolved_deny):
                return True

    # Check Windows prefixes case-insensitively on all platforms for consistent validation.
    lower_str = str(target).lower().replace("/", "\\")
    for prefix in _WINDOWS_DENY_PREFIXES:
        if lower_str == prefix or lower_str.startswith(prefix + "\\"):
            return True
    return False


def _validate_container_name(name: str) -> str:
    if not isinstance(name, str) or not _CONTAINER_NAME_RE.fullmatch(name):
        raise ValueError(
            "Invalid container name. Expected 1-128 chars matching "
            "^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$"
        )
    return name


def _validate_tldr_command(command_name: str) -> str:
    if (
        not isinstance(command_name, str)
        or ".." in command_name
        or not _TLDR_COMMAND_RE.fullmatch(command_name)
    ):
        raise ValueError(
            "Invalid command name for tldr lookup. Expected 1-64 chars matching "
            "^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}$ without '..'"
        )
    return command_name


def _clamp_int(value: int, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"Expected an integer value between {low} and {high}")
    return max(low, min(high, value))


async def _run_subprocess_capture(
    *args: str,
    timeout: float,
) -> tuple[int | None, str, str]:
    """Run an argv-only subprocess (never shell=True) with a strict timeout."""
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout_bytes, stderr_bytes = await asyncio.wait_for(
            proc.communicate(),
            timeout=timeout,
        )
    except TimeoutError:
        proc.kill()
        await proc.wait()
        raise
    stdout_text = stdout_bytes.decode("utf-8", errors="replace")
    stderr_text = stderr_bytes.decode("utf-8", errors="replace")
    return proc.returncode, stdout_text, stderr_text


class SafeToolExecutor:
    """Executor for all 13 Phase-2 Layer-1 safe typed tools."""

    def __init__(
        self,
        db: Database,
        process_manager: ProcessManager,
        os_adapter: OSAdapter,
        secrets_path: Path | None = None,
        tldr_cache_dir: Path | None = None,
    ) -> None:
        self.db = db
        self.process_manager = process_manager
        self.os_adapter = os_adapter
        self._secrets_path = Path(secrets_path) if secrets_path is not None else None
        self._tldr_cache_dir = Path(tldr_cache_dir) if tldr_cache_dir is not None else None

    def _effective_secrets_path(self) -> Path:
        return self._secrets_path if self._secrets_path is not None else get_secrets_path()

    def _effective_tldr_cache_dir(self) -> Path:
        return self._tldr_cache_dir if self._tldr_cache_dir is not None else get_tldr_cache_dir()

    def _sensitive_desknit_files(self) -> set[Path]:
        """Return resolved paths of Desknit's (and legacy Tether's) secrets and DB files."""
        db_resolved = Path(self.db.db_path).expanduser().resolve()
        secrets_resolved = self._effective_secrets_path().expanduser().resolve()
        db_dir = db_resolved.parent
        # Protect both current desknit.db* and any legacy tether.db* backup in the same directory.
        return {
            secrets_resolved,
            db_resolved,
            Path(f"{db_resolved}-wal"),
            Path(f"{db_resolved}-shm"),
            (db_dir / "desknit.db").resolve(),
            (db_dir / "desknit.db-wal").resolve(),
            (db_dir / "desknit.db-shm").resolve(),
            (db_dir / "tether.db").resolve(),
            (db_dir / "tether.db-wal").resolve(),
            (db_dir / "tether.db-shm").resolve(),
        }

    def resolve_safe_path(self, raw_path: str) -> Path:
        """Resolve a user/model path and enforce denylist + allowed_roots sandboxing."""
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise ValueError("Path must be a non-empty string")
        if "\x00" in raw_path:
            raise ValueError("Path must not contain NUL bytes")

        # Resolving symlinks and '..' before checks prevents traversal and symlink escapes.
        target = Path(raw_path).expanduser().resolve()

        if _is_denied_system_path(target):
            raise PermissionError(f"Access to system path is denied: {target}")

        if target in self._sensitive_desknit_files() or _is_env_file(target.name):
            raise PermissionError(f"Access to sensitive file is denied: {target}")

        raw_roots = self.db.get_llm_settings().get("allowed_roots", [])
        allowed_roots = [
            Path(root).expanduser().resolve()
            for root in raw_roots
            if isinstance(root, str) and root.strip()
        ]
        if not any(target.is_relative_to(root) for root in allowed_roots):
            raise PermissionError(f"Path is outside configured allowed_roots: {target}")

        return target

    # --- Filesystem tools (1-4) ---

    def list_dir(self, path: str) -> dict[str, Any]:
        """List directory contents sorted dirs-first, capped at 200 entries."""
        target = self.resolve_safe_path(path)
        if not target.exists():
            raise FileNotFoundError(f"Directory not found: {target}")
        if not target.is_dir():
            raise NotADirectoryError(f"Path is not a directory: {target}")

        raw_items = list(target.iterdir())
        raw_items.sort(key=lambda item: (not item.is_dir(), item.name.lower()))
        truncated = len(raw_items) > _MAX_DIR_ENTRIES
        entries: list[dict[str, Any]] = []
        for item in raw_items[:_MAX_DIR_ENTRIES]:
            is_dir = item.is_dir()
            size_bytes: int | None = None
            if not is_dir:
                try:
                    size_bytes = item.stat(follow_symlinks=False).st_size
                except OSError:
                    size_bytes = None
            entries.append(
                {
                    "name": item.name,
                    "type": "dir" if is_dir else "file",
                    "size_bytes": size_bytes,
                }
            )
        return {
            "path": str(target),
            "entries": entries,
            "truncated": truncated,
        }

    def create_dir(self, path: str) -> dict[str, Any]:
        """Create a directory (and missing parents) inside an allowed root."""
        target = self.resolve_safe_path(path)
        target.mkdir(parents=True, exist_ok=True)
        return {"path": str(target), "created": True}

    def read_file(self, path: str, max_bytes: int = _DEFAULT_READ_BYTES) -> dict[str, Any]:
        """Read UTF-8 text from an allowed file with clamped byte limit."""
        target = self.resolve_safe_path(path)
        if not target.exists():
            raise FileNotFoundError(f"File not found: {target}")
        if target.is_dir():
            raise IsADirectoryError(f"Path is a directory, not a file: {target}")

        limit = _clamp_int(max_bytes, _MIN_READ_BYTES, _MAX_READ_BYTES)
        file_size = target.stat().st_size
        with target.open("rb") as fh:
            data = fh.read(limit + 1)

        truncated = len(data) > limit
        if truncated:
            data = data[:limit]
        text = data.decode("utf-8", errors="replace")
        return {
            "path": str(target),
            "content": text,
            "truncated": truncated,
            "size_bytes": file_size,
        }

    def write_file(self, path: str, content: str) -> dict[str, Any]:
        """Write UTF-8 text to an allowed file, validating both file and parent paths."""
        if not isinstance(content, str):
            raise ValueError("content must be a string")
        target = self.resolve_safe_path(path)
        # Explicitly verify the parent directory also falls within allowed roots.
        parent = self.resolve_safe_path(str(target.parent))
        parent.mkdir(parents=True, exist_ok=True)
        encoded = content.encode("utf-8")
        target.write_bytes(encoded)
        return {"path": str(target), "bytes_written": len(encoded)}

    # --- System health & action tools (5-9) ---

    def get_system_health(self) -> dict[str, Any]:
        """Return OS telemetry merged with home directory disk usage metrics."""
        health = self.os_adapter.get_telemetry().to_dict()
        disk = psutil.disk_usage(str(Path.home()))
        health["disk_used_gb"] = round(disk.used / _BYTES_PER_GB, 2)
        health["disk_total_gb"] = round(disk.total / _BYTES_PER_GB, 2)
        health["disk_percent"] = round(float(disk.percent), 1)
        return health

    def list_sections_and_actions(self) -> dict[str, Any]:
        """Return all sections and actions enriched with live runtime status."""
        sections = self.db.list_sections_with_actions()
        enriched_sections: list[dict[str, Any]] = []
        for section in sections:
            enriched_actions = [
                {
                    **action,
                    "runtime": self.process_manager.get_status(action["id"]),
                }
                for action in section.get("actions", [])
            ]
            enriched_sections.append({**section, "actions": enriched_actions})
        return {"sections": enriched_sections}

    def _require_action(self, action_id: int) -> dict[str, Any]:
        if isinstance(action_id, bool) or not isinstance(action_id, int):
            raise ValueError("action_id must be an integer")
        action = self.db.get_action(action_id)
        if action is None:
            raise ValueError(f"Action not found: {action_id}")
        return action

    async def run_action(self, action_id: int) -> dict[str, Any]:
        """Start a configured Quick Action by ID."""
        action = self._require_action(action_id)
        try:
            status = await self.process_manager.start_action(action)
        except ActionAlreadyRunningError:
            return {
                "action_id": action_id,
                "already_running": True,
                "status": self.process_manager.get_status(action_id),
            }
        return {
            "action_id": action_id,
            "already_running": False,
            "status": status,
        }

    async def stop_action(self, action_id: int) -> dict[str, Any]:
        """Stop a running Quick Action by ID."""
        self._require_action(action_id)
        status = await self.process_manager.stop_action(action_id)
        return {"action_id": action_id, "status": status}

    def get_action_logs(self, action_id: int, tail: int = _DEFAULT_LOG_TAIL) -> dict[str, Any]:
        """Return the last N buffered log lines for a Quick Action."""
        action = self._require_action(action_id)
        clamped_tail = _clamp_int(tail, _MIN_LOG_TAIL, _MAX_LOG_TAIL)
        return {
            "action_id": action_id,
            "name": action["name"],
            "status": self.process_manager.get_status(action_id),
            "logs": self.process_manager.get_logs(action_id, tail=clamped_tail),
        }

    # --- Docker tools (10-12) ---

    async def docker_list(self) -> dict[str, Any]:
        """List all Docker containers using JSON-lines CLI output."""
        try:
            returncode, stdout_text, stderr_text = await _run_subprocess_capture(
                "docker",
                "ps",
                "-a",
                "--format",
                "{{json .}}",
                timeout=_DOCKER_LIST_TIMEOUT_SEC,
            )
        except FileNotFoundError:
            return {
                "available": False,
                "error": "Docker CLI is not installed or not on PATH.",
                "containers": [],
            }
        except TimeoutError:
            return {
                "available": False,
                "error": f"Docker CLI timed out after {_DOCKER_LIST_TIMEOUT_SEC:.0f}s.",
                "containers": [],
            }

        if returncode != 0:
            return {
                "available": False,
                "error": stderr_text.strip() or f"docker ps exited with code {returncode}",
                "containers": [],
            }

        containers: list[dict[str, str]] = []
        for raw_line in stdout_text.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                parsed = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(parsed, dict):
                continue
            containers.append(
                {
                    "id": str(parsed.get("ID", "")),
                    "name": str(parsed.get("Names", "")),
                    "image": str(parsed.get("Image", "")),
                    "status": str(parsed.get("Status", "")),
                    "state": str(parsed.get("State", "")),
                }
            )
        return {"available": True, "containers": containers}

    async def _docker_container_op(self, op: str, name: str) -> dict[str, Any]:
        clean_name = _validate_container_name(name)
        try:
            returncode, stdout_text, stderr_text = await _run_subprocess_capture(
                "docker",
                op,
                clean_name,
                timeout=_DOCKER_ACTION_TIMEOUT_SEC,
            )
        except FileNotFoundError:
            return {
                "available": False,
                "container": clean_name,
                "error": "Docker CLI is not installed or not on PATH.",
            }
        except TimeoutError:
            return {
                "available": False,
                "container": clean_name,
                "error": f"docker {op} timed out after {_DOCKER_ACTION_TIMEOUT_SEC:.0f}s.",
            }

        if returncode != 0:
            return {
                "available": True,
                "ok": False,
                "container": clean_name,
                "error": stderr_text.strip() or f"docker {op} exited with code {returncode}",
            }
        return {
            "available": True,
            "ok": True,
            "container": clean_name,
            "output": stdout_text.strip() or clean_name,
        }

    async def docker_start(self, name: str) -> dict[str, Any]:
        """Start a Docker container after strict name validation."""
        return await self._docker_container_op("start", name)

    async def docker_stop(self, name: str) -> dict[str, Any]:
        """Stop a Docker container after strict name validation."""
        return await self._docker_container_op("stop", name)

    # --- Local tldr lookup tool (13) ---

    async def lookup_tldr(self, command_name: str) -> dict[str, Any]:
        """Look up offline tldr documentation from local cache first, then tldr CLI."""
        clean_cmd = _validate_tldr_command(command_name)
        cache_dir = self._effective_tldr_cache_dir()
        platforms = (
            ("windows", "common", "linux")
            if sys.platform == "win32"
            else ("linux", "common", "osx", "windows")
        )

        candidates = [cache_dir / plat / f"{clean_cmd}.md" for plat in platforms]
        candidates.append(cache_dir / f"{clean_cmd}.md")

        for candidate in candidates:
            if candidate.is_file():
                content = candidate.read_text(encoding="utf-8", errors="replace")
                truncated = len(content) > _MAX_TLDR_CHARS
                if truncated:
                    content = content[:_MAX_TLDR_CHARS]
                return {
                    "found": True,
                    "command": clean_cmd,
                    "source": "local-cache",
                    "content": content,
                    "truncated": truncated,
                }

        if shutil.which("tldr"):
            try:
                returncode, stdout_text, _ = await _run_subprocess_capture(
                    "tldr",
                    clean_cmd,
                    timeout=_TLDR_CLI_TIMEOUT_SEC,
                )
            except (FileNotFoundError, TimeoutError):
                returncode = 1
                stdout_text = ""
            if returncode == 0 and stdout_text.strip():
                content = stdout_text
                truncated = len(content) > _MAX_TLDR_CHARS
                if truncated:
                    content = content[:_MAX_TLDR_CHARS]
                return {
                    "found": True,
                    "command": clean_cmd,
                    "source": "cli",
                    "content": content,
                    "truncated": truncated,
                }

        return {
            "found": False,
            "command": clean_cmd,
            "source": "none",
            "message": "No local tldr page found in cache or CLI.",
        }
