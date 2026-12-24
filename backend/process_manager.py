"""Async process manager, ring buffer log storage, and live pub/sub fan-out."""

from __future__ import annotations

import asyncio
import re
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from backend.config import PROCESS_STOP_TIMEOUT_SEC, RING_BUFFER_MAX_LINES
from backend.external_probe import is_pid_safe_to_stop
from backend.os_adapters import OSAdapter, get_os_adapter

_SUBSCRIBER_QUEUE_MAXSIZE = 256
_STREAM_READ_CHUNK_SIZE = 8192
_ACTIVE_STATES = frozenset({"STARTING", "RUNNING"})
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_LOCAL_URL_RE = re.compile(
    r"https?://(?:127\.0\.0\.1|0\.0\.0\.0|localhost|\[::1\])(?::\d+)?(?:/[^\s\"'<>]*)?",
    re.IGNORECASE,
)


def _extract_local_url(line: str) -> str | None:
    """Extract and normalize the first local http(s) URL from a log line."""
    clean = _ANSI_ESCAPE_RE.sub("", line)
    match = _LOCAL_URL_RE.search(clean)
    if not match:
        return None
    raw_url = match.group(0).rstrip(".,;:)]}'\"")
    # Normalize wildcard/loopback IPv6 hosts so the URL opens cleanly across Linux and Windows.
    return re.sub(
        r"^(https?://)(?:0\.0\.0\.0|\[::1\])(?=[:/]|$)",
        r"\g<1>127.0.0.1",
        raw_url,
        flags=re.IGNORECASE,
    )


def _utc_now_iso() -> str:
    """Return the current UTC time formatted as an ISO-8601 string."""
    return datetime.now(UTC).isoformat()


class ActionState(StrEnum):
    """Lifecycle states for a managed action."""

    STOPPED = "STOPPED"
    STARTING = "STARTING"
    RUNNING = "RUNNING"
    EXTERNAL_RUNNING = "EXTERNAL_RUNNING"
    SUCCESS = "SUCCESS"
    ERROR = "ERROR"


class ActionAlreadyRunningError(RuntimeError):
    """Raised when attempting to start an action that is already active."""


@dataclass
class _ActionRuntime:
    """Internal per-action execution state and bounded log buffer."""

    logs: deque[dict[str, Any]]
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    process: asyncio.subprocess.Process | None = None
    reader_tasks: list[asyncio.Task[None]] = field(default_factory=list)
    waiter_task: asyncio.Task[None] | None = None
    stop_requested: bool = False
    state: ActionState = ActionState.STOPPED
    pid: int | None = None
    returncode: int | None = None
    started_at: str | None = None
    ended_at: str | None = None
    stop_cmd: str | None = None
    cwd: Path | None = None
    env_vars: dict[str, str] | None = None
    is_one_shot: bool = False
    detected_url: str | None = None


def _flatten_chain_steps(
    action: dict[str, Any],
    resolver: Callable[[int], dict[str, Any] | None] | None,
    visited: set[int],
) -> list[dict[str, Any]]:
    """Recursively expand hybrid chain steps into runnable commands while detecting cycles."""
    action_id = int(action["id"])
    # Branch-local visited set detects true cycles without rejecting diamond DAG reuse.
    next_visited = visited | {action_id}
    base_cwd = Path(action["cwd"])
    base_env = action.get("env_vars") if isinstance(action.get("env_vars"), dict) else {}

    flattened: list[dict[str, Any]] = []
    for step in action.get("steps") or []:
        step_type = step.get("type")
        if step_type == "command":
            step_cwd = Path(step["cwd"]) if step.get("cwd") else base_cwd
            step_env = step.get("env_vars") if isinstance(step.get("env_vars"), dict) else {}
            flattened.append(
                {
                    "label": step.get("label") or step["command"],
                    "command": step["command"],
                    "cwd": step_cwd,
                    "stop_cmd": None,
                    "env_vars": {**base_env, **step_env},
                    "is_one_shot": True,
                }
            )
        elif step_type == "action":
            ref_id = int(step["action_id"])
            if ref_id in next_visited:
                raise ValueError("Circular action reference detected in chain")
            if resolver is None:
                raise ValueError(
                    f"Referenced action {ref_id} cannot be resolved (no action_resolver configured)"
                )
            ref_action = resolver(ref_id)
            if ref_action is None:
                raise ValueError(f"Referenced action {ref_id} not found")
            if ref_action.get("steps"):
                flattened.extend(_flatten_chain_steps(ref_action, resolver, next_visited))
            else:
                ref_stop = ref_action.get("stop_cmd")
                ref_env = (
                    dict(ref_action["env_vars"])
                    if isinstance(ref_action.get("env_vars"), dict)
                    else {}
                )
                flattened.append(
                    {
                        "label": ref_action["name"],
                        "command": ref_action["start_cmd"],
                        "cwd": Path(ref_action["cwd"]),
                        "stop_cmd": (
                            ref_stop.strip()
                            if isinstance(ref_stop, str) and ref_stop.strip()
                            else None
                        ),
                        "env_vars": ref_env,
                        "is_one_shot": bool(ref_action.get("is_one_shot", False)),
                    }
                )
        else:
            raise ValueError(f"Invalid chain step type: {step_type!r}")
    return flattened


class ProcessManager:
    """Manage action subprocesses, ring-buffered logs, and subscriber queues."""

    def __init__(
        self,
        os_adapter: OSAdapter | None = None,
        max_buffer_lines: int = RING_BUFFER_MAX_LINES,
        stop_timeout: float = PROCESS_STOP_TIMEOUT_SEC,
        *,
        action_resolver: Callable[[int], dict[str, Any] | None] | None = None,
    ) -> None:
        self.os_adapter: OSAdapter = os_adapter if os_adapter is not None else get_os_adapter()
        self.max_buffer_lines = max_buffer_lines
        self.stop_timeout = stop_timeout
        self._action_resolver = action_resolver
        self._runtimes: dict[int, _ActionRuntime] = {}
        self._external_states: dict[int, dict[str, Any]] = {}
        self._log_subscribers: dict[int, set[asyncio.Queue[dict[str, Any]]]] = {}
        self._status_subscribers: set[asyncio.Queue[dict[str, Any]]] = set()

    def _get_or_create_runtime(self, action_id: int) -> _ActionRuntime:
        runtime = self._runtimes.get(action_id)
        if runtime is None:
            runtime = _ActionRuntime(logs=deque(maxlen=self.max_buffer_lines))
            self._runtimes[action_id] = runtime
        return runtime

    def _status_payload(self, action_id: int, runtime: _ActionRuntime | None) -> dict[str, Any]:
        # Active Desknit-managed state always takes precedence over external detection.
        if runtime is not None and runtime.state.value in _ACTIVE_STATES:
            return {
                "type": "status",
                "action_id": action_id,
                "state": runtime.state.value,
                "pid": runtime.pid,
                "returncode": runtime.returncode,
                "started_at": runtime.started_at,
                "ended_at": runtime.ended_at,
                "external": None,
                "detected_url": runtime.detected_url,
            }
        ext = self._external_states.get(action_id)
        if ext is not None:
            return {
                "type": "status",
                "action_id": action_id,
                "state": ActionState.EXTERNAL_RUNNING.value,
                "pid": ext.get("pid"),
                "returncode": None,
                "started_at": None,
                "ended_at": None,
                "external": ext,
                "detected_url": None,
            }
        if runtime is None:
            return {
                "type": "status",
                "action_id": action_id,
                "state": ActionState.STOPPED.value,
                "pid": None,
                "returncode": None,
                "started_at": None,
                "ended_at": None,
                "external": None,
                "detected_url": None,
            }
        return {
            "type": "status",
            "action_id": action_id,
            "state": runtime.state.value,
            "pid": runtime.pid,
            "returncode": runtime.returncode,
            "started_at": runtime.started_at,
            "ended_at": runtime.ended_at,
            "external": None,
            "detected_url": runtime.detected_url,
        }

    def _publish(
        self,
        queues: set[asyncio.Queue[dict[str, Any]]],
        payload: dict[str, Any],
    ) -> None:
        """Broadcast payload without blocking; drop oldest item for slow subscribers."""
        for queue in list(queues):
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                queue.put_nowait(payload)
            except asyncio.QueueFull:
                pass

    def _append_log(self, action_id: int, stream: str, line: str) -> None:
        runtime = self._get_or_create_runtime(action_id)
        entry = {
            "action_id": action_id,
            "stream": stream,
            "line": line.rstrip("\r\n"),
            "timestamp": _utc_now_iso(),
        }
        runtime.logs.append(entry)
        subscribers = self._log_subscribers.get(action_id)
        if subscribers:
            self._publish(subscribers, entry)

        if (
            stream in {"stdout", "stderr"}
            and runtime.state.value in _ACTIVE_STATES
            and runtime.detected_url is None
        ):
            detected_url = _extract_local_url(entry["line"])
            if detected_url is not None:
                runtime.detected_url = detected_url
                self._broadcast_status(action_id)

    def _broadcast_status(self, action_id: int) -> None:
        runtime = self._runtimes.get(action_id)
        if self._status_subscribers:
            self._publish(self._status_subscribers, self._status_payload(action_id, runtime))

    def broadcast_event(self, payload: dict[str, Any]) -> None:
        """Broadcast a non-blocking JSON event to all /ws/status subscribers."""
        if self._status_subscribers:
            self._publish(self._status_subscribers, payload)

    def subscribe_logs(self, action_id: int) -> asyncio.Queue[dict[str, Any]]:
        """Subscribe to live log entries for a specific action."""
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=_SUBSCRIBER_QUEUE_MAXSIZE)
        self._log_subscribers.setdefault(action_id, set()).add(queue)
        return queue

    def unsubscribe_logs(self, action_id: int, queue: asyncio.Queue[dict[str, Any]]) -> None:
        """Remove a log subscriber queue for an action."""
        subscribers = self._log_subscribers.get(action_id)
        if subscribers is None:
            return
        subscribers.discard(queue)
        if not subscribers:
            self._log_subscribers.pop(action_id, None)

    def subscribe_status(self) -> asyncio.Queue[dict[str, Any]]:
        """Subscribe to status transition events across all actions."""
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=_SUBSCRIBER_QUEUE_MAXSIZE)
        self._status_subscribers.add(queue)
        return queue

    def unsubscribe_status(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        """Remove a status subscriber queue."""
        self._status_subscribers.discard(queue)

    def has_status_subscribers(self) -> bool:
        """Return True when at least one /ws/status client is connected."""
        return bool(self._status_subscribers)

    def get_external_info(self, action_id: int) -> dict[str, Any] | None:
        """Return external runtime metadata for an action if detected."""
        return self._external_states.get(action_id)

    def update_external_states(self, detected: dict[int, dict[str, Any]]) -> list[int]:
        """Reconcile detected external states, broadcasting only changed actions."""
        active_ids = set(self.get_active_action_ids())
        filtered = {
            int(aid): info
            for aid, info in detected.items()
            if int(aid) not in active_ids
        }
        changed: list[int] = []
        all_ids = set(self._external_states.keys()) | set(filtered.keys())
        for aid in sorted(all_ids):
            if self._external_states.get(aid) != filtered.get(aid):
                changed.append(aid)

        self._external_states = filtered
        for aid in changed:
            self._broadcast_status(aid)
        return changed

    async def stop_external_action(
        self,
        action: dict[str, Any],
        external_info: dict[str, Any],
    ) -> dict[str, Any]:
        """Safely terminate an externally running service after explicit user confirmation."""
        action_id = int(action["id"])
        provider = external_info.get("provider")
        provider_label = external_info.get("provider_label") or "External process"

        if provider == "docker":
            stop_cmd = action.get("stop_cmd")
            cwd_str = action.get("cwd")
            container_names = list(external_info.get("container_names") or [])
            has_stop_cmd = (
                isinstance(stop_cmd, str)
                and bool(stop_cmd.strip())
                and bool(cwd_str)
                and Path(cwd_str).is_dir()
            )
            if has_stop_cmd:
                stop_proc = await self.os_adapter.spawn_process(
                    stop_cmd.strip(),
                    Path(cwd_str),
                    action.get("env_vars"),
                )
                try:
                    await asyncio.wait_for(stop_proc.wait(), timeout=self.stop_timeout)
                except TimeoutError:
                    await self.os_adapter.kill_process_tree(stop_proc, timeout=self.stop_timeout)
                    raise TimeoutError(
                        f"Timed out stopping external Docker service for {action['name']}"
                    ) from None
            elif container_names:
                proc = await asyncio.create_subprocess_exec(
                    "docker",
                    "stop",
                    *container_names,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                try:
                    await asyncio.wait_for(proc.wait(), timeout=max(self.stop_timeout, 10.0))
                except TimeoutError:
                    await self.os_adapter.kill_process_tree(proc, timeout=self.stop_timeout)
                    raise TimeoutError(
                        f"Timed out stopping Docker containers: {', '.join(container_names)}"
                    ) from None
        else:
            pid = external_info.get("pid")
            if isinstance(pid, int):
                if not is_pid_safe_to_stop(pid, self.get_managed_pids()):
                    raise PermissionError(
                        f"Refusing to stop protected or disallowed PID {pid}"
                    )
                killed = await self.os_adapter.kill_pid_tree(pid, timeout=self.stop_timeout)
                if not killed:
                    raise PermissionError(
                        f"Unable to stop external PID {pid} (permission denied)"
                    )

        self._external_states.pop(action_id, None)
        runtime = self._get_or_create_runtime(action_id)
        runtime.state = ActionState.STOPPED
        runtime.pid = None
        runtime.detected_url = None
        runtime.ended_at = _utc_now_iso()
        self._append_log(
            action_id,
            "system",
            f"--- Stopped external service ({provider_label}) ---",
        )
        self._broadcast_status(action_id)
        return self.get_status(action_id)

    async def _read_stream(
        self,
        action_id: int,
        stream_name: str,
        stream: asyncio.StreamReader,
    ) -> None:
        """Read a subprocess pipe in chunks so very long lines never hit LimitOverrunError."""
        buffer = bytearray()
        while True:
            chunk = await stream.read(_STREAM_READ_CHUNK_SIZE)
            if not chunk:
                break
            buffer.extend(chunk)
            while True:
                newline_idx = buffer.find(b"\n")
                if newline_idx == -1:
                    break
                raw_line = bytes(buffer[: newline_idx + 1])
                del buffer[: newline_idx + 1]
                self._append_log(
                    action_id,
                    stream_name,
                    raw_line.decode("utf-8", errors="replace"),
                )

        if buffer:
            self._append_log(
                action_id,
                stream_name,
                bytes(buffer).decode("utf-8", errors="replace"),
            )

    async def _watch_process(
        self,
        action_id: int,
        runtime: _ActionRuntime,
        proc: asyncio.subprocess.Process,
        reader_tasks: list[asyncio.Task[None]],
    ) -> None:
        """Wait for readers and process exit, then finalize state without taking the lock."""
        try:
            if reader_tasks:
                await asyncio.gather(*reader_tasks, return_exceptions=True)
            returncode = await proc.wait()
        except Exception as exc:
            returncode = proc.returncode
            self._append_log(action_id, "system", f"--- Process monitor error: {exc} ---")

        if runtime.stop_requested:
            final_state = ActionState.STOPPED
        elif runtime.is_one_shot:
            final_state = ActionState.SUCCESS if returncode == 0 else ActionState.ERROR
        else:
            final_state = ActionState.STOPPED if returncode == 0 else ActionState.ERROR

        runtime.process = None
        runtime.pid = None
        runtime.detected_url = None
        runtime.reader_tasks = []
        runtime.returncode = returncode
        runtime.ended_at = _utc_now_iso()
        runtime.state = final_state
        self._append_log(
            action_id,
            "system",
            f"--- Exited (code={returncode}, state={final_state.value}) ---",
        )
        self._broadcast_status(action_id)

    async def _run_chain(
        self,
        action_id: int,
        steps: list[dict[str, Any]],
        action: dict[str, Any],
    ) -> None:
        """Execute flattened chain steps sequentially, stopping on first error or stop request."""
        runtime = self._get_or_create_runtime(action_id)
        total = len(steps)

        for idx, step in enumerate(steps, start=1):
            if runtime.stop_requested:
                break

            self._append_log(
                action_id,
                "system",
                f"=== [Step {idx}/{total}] {step['label']} ===",
            )
            try:
                proc = await self.os_adapter.spawn_process(
                    step["command"],
                    step["cwd"],
                    env=step["env_vars"],
                )
            except Exception as exc:
                runtime.process = None
                runtime.pid = None
                runtime.reader_tasks = []
                runtime.ended_at = _utc_now_iso()
                runtime.state = ActionState.ERROR
                self._append_log(
                    action_id,
                    "system",
                    f"=== [Step {idx}/{total} FAILED to start: {exc}] Chain stopped ===",
                )
                self._broadcast_status(action_id)
                return

            # Attach current step metadata so live PID and stop_action target the active step.
            runtime.process = proc
            runtime.pid = proc.pid
            runtime.cwd = step["cwd"]
            runtime.stop_cmd = step["stop_cmd"]
            runtime.env_vars = step["env_vars"]
            self._broadcast_status(action_id)

            reader_tasks: list[asyncio.Task[None]] = []
            if proc.stdout is not None:
                reader_tasks.append(
                    asyncio.create_task(self._read_stream(action_id, "stdout", proc.stdout))
                )
            if proc.stderr is not None:
                reader_tasks.append(
                    asyncio.create_task(self._read_stream(action_id, "stderr", proc.stderr))
                )
            runtime.reader_tasks = reader_tasks

            if reader_tasks:
                await asyncio.gather(*reader_tasks, return_exceptions=True)
            returncode = await proc.wait()

            runtime.reader_tasks = []
            runtime.process = None
            runtime.pid = None

            if runtime.stop_requested:
                break

            if returncode != 0:
                self._append_log(
                    action_id,
                    "system",
                    f"=== [Step {idx}/{total} FAILED (exit {returncode})] Chain stopped ===",
                )
                runtime.state = ActionState.ERROR
                runtime.returncode = returncode
                runtime.ended_at = _utc_now_iso()
                self._broadcast_status(action_id)
                return

        if runtime.stop_requested:
            runtime.state = ActionState.STOPPED
            runtime.pid = None
            runtime.process = None
            runtime.ended_at = _utc_now_iso()
            self._append_log(action_id, "system", "--- Action stopped ---")
            self._broadcast_status(action_id)
        else:
            self._append_log(
                action_id,
                "system",
                f"=== Chain completed ({total}/{total} steps) ===",
            )
            runtime.state = ActionState.SUCCESS
            runtime.returncode = 0
            runtime.pid = None
            runtime.process = None
            runtime.ended_at = _utc_now_iso()
            self._broadcast_status(action_id)

    async def start_action(self, action: dict[str, Any]) -> dict[str, Any]:
        """Spawn an action process (or hybrid sequential chain) and start streaming its output."""
        action_id = int(action["id"])
        runtime = self._get_or_create_runtime(action_id)

        async with runtime.lock:
            if runtime.state.value in _ACTIVE_STATES:
                raise ActionAlreadyRunningError(f"Action {action_id} is already running")

            steps = action.get("steps")
            if isinstance(steps, list) and len(steps) > 0:
                try:
                    resolved_steps = _flatten_chain_steps(action, self._action_resolver, set())
                    for step in resolved_steps:
                        if not step["cwd"].is_dir():
                            raise FileNotFoundError(
                                f"Working directory does not exist: {step['cwd']}"
                            )
                except (ValueError, FileNotFoundError) as exc:
                    runtime.state = ActionState.ERROR
                    runtime.pid = None
                    runtime.process = None
                    runtime.returncode = None
                    runtime.ended_at = _utc_now_iso()
                    self._append_log(action_id, "system", f"--- Chain error: {exc} ---")
                    self._broadcast_status(action_id)
                    return self.get_status(action_id)

                runtime.stop_requested = False
                runtime.returncode = None
                runtime.started_at = _utc_now_iso()
                runtime.ended_at = None
                runtime.pid = None
                runtime.process = None
                runtime.stop_cmd = None
                runtime.detected_url = None
                runtime.is_one_shot = True
                runtime.state = ActionState.RUNNING
                self._broadcast_status(action_id)
                runtime.waiter_task = asyncio.create_task(
                    self._run_chain(action_id, resolved_steps, action)
                )
                return self.get_status(action_id)

            cwd = Path(action["cwd"])
            if not cwd.is_dir():
                runtime.state = ActionState.ERROR
                runtime.pid = None
                runtime.process = None
                runtime.returncode = None
                runtime.ended_at = _utc_now_iso()
                self._append_log(
                    action_id,
                    "system",
                    f"--- Working directory does not exist: {cwd} ---",
                )
                self._broadcast_status(action_id)
                raise FileNotFoundError(f"Working directory does not exist: {cwd}")

            env_vars = action.get("env_vars")
            stop_cmd = action.get("stop_cmd")
            runtime.stop_requested = False
            runtime.returncode = None
            runtime.ended_at = None
            runtime.pid = None
            runtime.detected_url = None
            runtime.stop_cmd = (
                stop_cmd.strip() if isinstance(stop_cmd, str) and stop_cmd.strip() else None
            )
            runtime.cwd = cwd
            runtime.env_vars = dict(env_vars) if isinstance(env_vars, dict) else None
            runtime.is_one_shot = bool(action.get("is_one_shot", False))
            runtime.state = ActionState.STARTING

            self._append_log(action_id, "system", f"--- Starting {action['name']} ---")
            self._broadcast_status(action_id)

            try:
                proc = await self.os_adapter.spawn_process(
                    action["start_cmd"],
                    cwd,
                    runtime.env_vars,
                )
            except Exception as exc:
                runtime.state = ActionState.ERROR
                runtime.pid = None
                runtime.process = None
                runtime.ended_at = _utc_now_iso()
                self._append_log(action_id, "system", f"--- Failed to start: {exc} ---")
                self._broadcast_status(action_id)
                raise

            runtime.process = proc
            runtime.pid = proc.pid
            runtime.started_at = _utc_now_iso()
            runtime.state = ActionState.RUNNING
            self._broadcast_status(action_id)

            reader_tasks: list[asyncio.Task[None]] = []
            if proc.stdout is not None:
                reader_tasks.append(
                    asyncio.create_task(self._read_stream(action_id, "stdout", proc.stdout))
                )
            if proc.stderr is not None:
                reader_tasks.append(
                    asyncio.create_task(self._read_stream(action_id, "stderr", proc.stderr))
                )
            runtime.reader_tasks = reader_tasks
            runtime.waiter_task = asyncio.create_task(
                self._watch_process(action_id, runtime, proc, reader_tasks)
            )

            return self.get_status(action_id)

    async def stop_action(self, action_id: int) -> dict[str, Any]:
        """Stop an active action gracefully, falling back to killing its process tree."""
        runtime = self._runtimes.get(action_id)
        if runtime is None:
            return self.get_status(action_id)

        async with runtime.lock:
            # Check state (not proc) so stop_action works even in the gap between chain steps.
            if runtime.state.value not in _ACTIVE_STATES:
                return self.get_status(action_id)

            proc = runtime.process
            runtime.stop_requested = True
            runtime.detected_url = None
            self._append_log(action_id, "system", "--- Stopping action ---")

            stop_cmd = runtime.stop_cmd
            cwd = runtime.cwd
            env_vars = runtime.env_vars

            if proc is not None:
                if stop_cmd and cwd is not None:
                    stop_proc: asyncio.subprocess.Process | None = None
                    try:
                        stop_proc = await self.os_adapter.spawn_process(stop_cmd, cwd, env_vars)
                        await asyncio.wait_for(
                            asyncio.gather(stop_proc.wait(), proc.wait()),
                            timeout=self.stop_timeout,
                        )
                    except Exception:
                        if stop_proc is not None and stop_proc.returncode is None:
                            await self.os_adapter.kill_process_tree(
                                stop_proc,
                                timeout=self.stop_timeout,
                            )
                        if proc.returncode is None:
                            await self.os_adapter.kill_process_tree(
                                proc,
                                timeout=self.stop_timeout,
                            )
                    else:
                        if proc.returncode is None:
                            await self.os_adapter.kill_process_tree(
                                proc,
                                timeout=self.stop_timeout,
                            )
                else:
                    await self.os_adapter.kill_process_tree(proc, timeout=self.stop_timeout)

            waiter_task = runtime.waiter_task
            if waiter_task is not None and not waiter_task.done():
                await waiter_task

            return self.get_status(action_id)

    async def start_many(self, actions: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Start inactive actions concurrently without letting one failure abort others."""

        async def _start_one(action: dict[str, Any]) -> dict[str, Any]:
            action_id = int(action["id"])
            runtime = self._runtimes.get(action_id)
            if runtime is not None and runtime.state.value in _ACTIVE_STATES:
                return self.get_status(action_id)
            try:
                return await self.start_action(action)
            except Exception:
                return self.get_status(action_id)

        if not actions:
            return []
        return list(await asyncio.gather(*(_start_one(action) for action in actions)))

    async def stop_many(self, action_ids: list[int]) -> list[dict[str, Any]]:
        """Stop multiple actions concurrently."""
        if not action_ids:
            return []
        return list(await asyncio.gather(*(self.stop_action(int(aid)) for aid in action_ids)))

    async def shutdown_all(self) -> None:
        """Stop every currently active action concurrently."""
        active_ids = self.get_active_action_ids()
        if active_ids:
            await self.stop_many(active_ids)

    def get_status(self, action_id: int) -> dict[str, Any]:
        """Return the current status snapshot for an action."""
        return self._status_payload(action_id, self._runtimes.get(action_id))

    def get_all_statuses(self) -> dict[int, dict[str, Any]]:
        """Return status snapshots for all known actions (managed or externally detected)."""
        all_ids = set(self._runtimes.keys()) | set(self._external_states.keys())
        return {
            action_id: self._status_payload(action_id, self._runtimes.get(action_id))
            for action_id in sorted(all_ids)
        }

    def get_active_action_ids(self) -> list[int]:
        """Return IDs of actions currently in STARTING or RUNNING state."""
        return [
            action_id
            for action_id, runtime in self._runtimes.items()
            if runtime.state.value in _ACTIVE_STATES
        ]

    def get_managed_pids(self) -> set[int]:
        """Return PIDs of all currently active managed processes.

        Used as a V2 prep hook so future scanners/radars can exclude Desknit-owned processes.
        """
        return {
            runtime.pid
            for runtime in self._runtimes.values()
            if runtime.state.value in _ACTIVE_STATES and runtime.pid is not None
        }

    def get_logs(self, action_id: int, tail: int | None = None) -> list[dict[str, Any]]:
        """Return buffered log entries for an action, optionally limited to the last N lines."""
        runtime = self._runtimes.get(action_id)
        if runtime is None:
            return []
        if tail is not None:
            if tail <= 0:
                return []
            return list(runtime.logs)[-tail:]
        return list(runtime.logs)

    def clear_logs(self, action_id: int) -> None:
        """Clear buffered log entries for an action."""
        runtime = self._runtimes.get(action_id)
        if runtime is not None:
            runtime.logs.clear()
