"""Async process manager, ring buffer log storage, and live pub/sub fan-out."""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from backend.config import PROCESS_STOP_TIMEOUT_SEC, RING_BUFFER_MAX_LINES
from backend.os_adapters import OSAdapter, get_os_adapter

_SUBSCRIBER_QUEUE_MAXSIZE = 256
_STREAM_READ_CHUNK_SIZE = 8192
_ACTIVE_STATES = frozenset({"STARTING", "RUNNING"})


def _utc_now_iso() -> str:
    """Return the current UTC time formatted as an ISO-8601 string."""
    return datetime.now(UTC).isoformat()


class ActionState(StrEnum):
    """Lifecycle states for a managed action."""

    STOPPED = "STOPPED"
    STARTING = "STARTING"
    RUNNING = "RUNNING"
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


class ProcessManager:
    """Manage action subprocesses, ring-buffered logs, and subscriber queues."""

    def __init__(
        self,
        os_adapter: OSAdapter | None = None,
        max_buffer_lines: int = RING_BUFFER_MAX_LINES,
        stop_timeout: float = PROCESS_STOP_TIMEOUT_SEC,
    ) -> None:
        self.os_adapter: OSAdapter = os_adapter if os_adapter is not None else get_os_adapter()
        self.max_buffer_lines = max_buffer_lines
        self.stop_timeout = stop_timeout
        self._runtimes: dict[int, _ActionRuntime] = {}
        self._log_subscribers: dict[int, set[asyncio.Queue[dict[str, Any]]]] = {}
        self._status_subscribers: set[asyncio.Queue[dict[str, Any]]] = set()

    def _get_or_create_runtime(self, action_id: int) -> _ActionRuntime:
        runtime = self._runtimes.get(action_id)
        if runtime is None:
            runtime = _ActionRuntime(logs=deque(maxlen=self.max_buffer_lines))
            self._runtimes[action_id] = runtime
        return runtime

    def _status_payload(self, action_id: int, runtime: _ActionRuntime | None) -> dict[str, Any]:
        if runtime is None:
            return {
                "type": "status",
                "action_id": action_id,
                "state": ActionState.STOPPED.value,
                "pid": None,
                "returncode": None,
                "started_at": None,
                "ended_at": None,
            }
        return {
            "type": "status",
            "action_id": action_id,
            "state": runtime.state.value,
            "pid": runtime.pid,
            "returncode": runtime.returncode,
            "started_at": runtime.started_at,
            "ended_at": runtime.ended_at,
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

    async def start_action(self, action: dict[str, Any]) -> dict[str, Any]:
        """Spawn an action process and start streaming its output."""
        action_id = int(action["id"])
        runtime = self._get_or_create_runtime(action_id)

        async with runtime.lock:
            if runtime.state.value in _ACTIVE_STATES:
                raise ActionAlreadyRunningError(f"Action {action_id} is already running")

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
            proc = runtime.process
            if proc is None or runtime.state.value not in _ACTIVE_STATES:
                return self.get_status(action_id)

            runtime.stop_requested = True
            self._append_log(action_id, "system", "--- Stopping action ---")

            stop_cmd = runtime.stop_cmd
            cwd = runtime.cwd
            env_vars = runtime.env_vars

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
                        await self.os_adapter.kill_process_tree(proc, timeout=self.stop_timeout)
                else:
                    if proc.returncode is None:
                        await self.os_adapter.kill_process_tree(proc, timeout=self.stop_timeout)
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
        """Return status snapshots for all known actions."""
        return {
            action_id: self._status_payload(action_id, runtime)
            for action_id, runtime in self._runtimes.items()
        }

    def get_active_action_ids(self) -> list[int]:
        """Return IDs of actions currently in STARTING or RUNNING state."""
        return [
            action_id
            for action_id, runtime in self._runtimes.items()
            if runtime.state.value in _ACTIVE_STATES
        ]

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
