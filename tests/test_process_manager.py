"""Tests for ProcessManager lifecycle, ring buffer, and pub/sub fan-out."""

from __future__ import annotations

import asyncio
import shlex
import sys
from pathlib import Path

import psutil
import pytest

from backend.process_manager import ActionAlreadyRunningError, ActionState, ProcessManager


def _py_cmd(code: str) -> str:
    """Build a cross-platform command string running Python code."""
    return f"{shlex.quote(sys.executable)} -u -c {shlex.quote(code)}"


def _make_action(
    action_id: int,
    cmd: str,
    cwd: Path,
    *,
    name: str | None = None,
    is_one_shot: bool = False,
    stop_cmd: str | None = None,
    env_vars: dict[str, str] | None = None,
) -> dict[str, object]:
    return {
        "id": action_id,
        "name": name or f"Action {action_id}",
        "start_cmd": cmd,
        "stop_cmd": stop_cmd,
        "cwd": str(cwd),
        "env_vars": env_vars,
        "is_one_shot": is_one_shot,
    }


async def _wait_for_log(
    queue: asyncio.Queue[dict[str, object]],
    substring: str,
    timeout: float = 5.0,
) -> dict[str, object]:
    async def _poll() -> dict[str, object]:
        while True:
            entry = await queue.get()
            if substring in str(entry["line"]):
                return entry

    return await asyncio.wait_for(_poll(), timeout=timeout)


async def _wait_for_state(
    manager: ProcessManager,
    action_id: int,
    target_state: ActionState,
    timeout: float = 5.0,
) -> dict[str, object]:
    async def _poll() -> dict[str, object]:
        while True:
            status = manager.get_status(action_id)
            if status["state"] == target_state.value:
                return status
            await asyncio.sleep(0.02)

    return await asyncio.wait_for(_poll(), timeout=timeout)


async def _wait_for_pid_gone(pid: int, timeout: float = 5.0) -> bool:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if not psutil.pid_exists(pid):
            return True
        await asyncio.sleep(0.05)
    return not psutil.pid_exists(pid)


async def test_long_running_streams_logs_preserves_ansi_and_kills_grandchild(
    tmp_path: Path,
) -> None:
    manager = ProcessManager()
    log_q = manager.subscribe_logs(1)

    script = (
        "import subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        "print(f'CHILD_PID={child.pid}', flush=True)\n"
        "print('\\x1b[32mgreen-out\\x1b[0m', flush=True)\n"
        "print('\\x1b[31mred-err\\x1b[0m', file=sys.stderr, flush=True)\n"
        "time.sleep(60)\n"
    )
    action = _make_action(1, _py_cmd(script), tmp_path, name="Long Runner")

    try:
        status = await manager.start_action(action)
        assert status["state"] == ActionState.RUNNING.value
        assert isinstance(status["pid"], int)

        child_entry = await _wait_for_log(log_q, "CHILD_PID=")
        out_entry = await _wait_for_log(log_q, "green-out")
        err_entry = await _wait_for_log(log_q, "red-err")

        child_pid = int(str(child_entry["line"]).split("=", 1)[1])
        assert psutil.pid_exists(child_pid)
        assert out_entry["stream"] == "stdout"
        assert "\x1b[32mgreen-out\x1b[0m" == out_entry["line"]
        assert err_entry["stream"] == "stderr"
        assert "\x1b[31mred-err\x1b[0m" == err_entry["line"]

        buffered = manager.get_logs(1)
        assert any(entry["line"] == "\x1b[32mgreen-out\x1b[0m" for entry in buffered)
        assert any(entry["line"] == "\x1b[31mred-err\x1b[0m" for entry in buffered)

        stopped = await manager.stop_action(1)
        assert stopped["state"] == ActionState.STOPPED.value
        assert stopped["pid"] is None
        assert await _wait_for_pid_gone(child_pid)
        assert await _wait_for_pid_gone(int(status["pid"]))
    finally:
        manager.unsubscribe_logs(1, log_q)
        await manager.shutdown_all()


async def test_one_shot_success(tmp_path: Path) -> None:
    manager = ProcessManager()
    action = _make_action(
        2,
        _py_cmd("print('line-1'); print('line-2')"),
        tmp_path,
        name="Seeder",
        is_one_shot=True,
    )

    try:
        await manager.start_action(action)
        status = await _wait_for_state(manager, 2, ActionState.SUCCESS)
        assert status["returncode"] == 0
        lines = [entry["line"] for entry in manager.get_logs(2)]
        assert "line-1" in lines
        assert "line-2" in lines
    finally:
        await manager.shutdown_all()


async def test_one_shot_nonzero_sets_error(tmp_path: Path) -> None:
    manager = ProcessManager()
    action = _make_action(
        3,
        _py_cmd("import sys; print('boom', file=sys.stderr); sys.exit(2)"),
        tmp_path,
        name="Failing Job",
        is_one_shot=True,
    )

    try:
        await manager.start_action(action)
        status = await _wait_for_state(manager, 3, ActionState.ERROR)
        assert status["returncode"] == 2
        assert any(
            entry["stream"] == "stderr" and entry["line"] == "boom"
            for entry in manager.get_logs(3)
        )
    finally:
        await manager.shutdown_all()


async def test_long_running_crash_sets_error(tmp_path: Path) -> None:
    manager = ProcessManager()
    action = _make_action(
        4,
        _py_cmd("import sys; sys.exit(3)"),
        tmp_path,
        name="Crashing Service",
        is_one_shot=False,
    )

    try:
        await manager.start_action(action)
        status = await _wait_for_state(manager, 4, ActionState.ERROR)
        assert status["returncode"] == 3
    finally:
        await manager.shutdown_all()


async def test_ring_buffer_keeps_only_last_lines(tmp_path: Path) -> None:
    manager = ProcessManager(max_buffer_lines=10)
    action = _make_action(
        5,
        _py_cmd("for i in range(25): print(f'msg-{i}')"),
        tmp_path,
        is_one_shot=True,
    )

    try:
        await manager.start_action(action)
        await _wait_for_state(manager, 5, ActionState.SUCCESS)
        logs = manager.get_logs(5)
        assert len(logs) == 10
        assert logs[-2]["line"] == "msg-24"
        assert "Exited" in logs[-1]["line"]
        tail_logs = manager.get_logs(5, tail=3)
        assert len(tail_logs) == 3
        assert tail_logs[-1] == logs[-1]
    finally:
        await manager.shutdown_all()


async def test_start_many_stop_many_and_shutdown_all(tmp_path: Path) -> None:
    manager = ProcessManager()
    sleep_cmd = _py_cmd("import time; print('ready', flush=True); time.sleep(60)")
    actions = [
        _make_action(10, sleep_cmd, tmp_path),
        _make_action(11, sleep_cmd, tmp_path),
        _make_action(12, sleep_cmd, tmp_path),
    ]

    try:
        statuses = await manager.start_many(actions)
        assert [s["state"] for s in statuses] == [ActionState.RUNNING.value] * 3
        pids = [int(s["pid"]) for s in statuses if s["pid"] is not None]
        assert len(pids) == 3
        assert set(manager.get_active_action_ids()) == {10, 11, 12}

        stopped = await manager.stop_many([10, 11])
        assert [s["state"] for s in stopped] == [ActionState.STOPPED.value] * 2
        assert manager.get_active_action_ids() == [12]

        await manager.shutdown_all()
        assert manager.get_active_action_ids() == []
        for pid in pids:
            assert await _wait_for_pid_gone(pid)
    finally:
        await manager.shutdown_all()


async def test_clear_logs_duplicate_start_invalid_cwd_and_status_events(tmp_path: Path) -> None:
    manager = ProcessManager()
    status_q = manager.subscribe_status()

    try:
        missing_dir = tmp_path / "does-not-exist"
        with pytest.raises(FileNotFoundError):
            await manager.start_action(_make_action(20, _py_cmd("print(1)"), missing_dir))

        assert manager.get_status(20)["state"] == ActionState.ERROR.value
        assert any("does not exist" in e["line"] for e in manager.get_logs(20))

        action = _make_action(
            21,
            _py_cmd("import time; print('hello', flush=True); time.sleep(60)"),
            tmp_path,
        )
        await manager.start_action(action)

        with pytest.raises(ActionAlreadyRunningError):
            await manager.start_action(action)

        manager.clear_logs(21)
        assert manager.get_logs(21) == []

        await manager.stop_action(21)

        events: list[dict[str, object]] = []
        while not status_q.empty():
            events.append(status_q.get_nowait())

        states_20 = [e["state"] for e in events if e["action_id"] == 20]
        states_21 = [e["state"] for e in events if e["action_id"] == 21]
        assert ActionState.ERROR.value in states_20
        assert ActionState.STARTING.value in states_21
        assert ActionState.RUNNING.value in states_21
        assert ActionState.STOPPED.value in states_21
    finally:
        manager.unsubscribe_status(status_q)
        await manager.shutdown_all()
