"""Tests for Phase 5 Task 1: Hybrid Sequential Chains backend."""

from __future__ import annotations

import asyncio
import shlex
import sqlite3
import sys
import time
from pathlib import Path

import psutil
import pytest
from fastapi.testclient import TestClient

from backend.db import Database
from backend.main import create_app
from backend.process_manager import ActionState, ProcessManager


def _py_cmd(code: str) -> str:
    """Build a command string running Python code via the active interpreter."""
    return f"{shlex.quote(sys.executable)} -u -c {shlex.quote(code)}"


async def _wait_for_state(
    manager: ProcessManager,
    action_id: int,
    target_states: set[ActionState],
    timeout: float = 10.0,
) -> dict[str, object]:
    async def _poll() -> dict[str, object]:
        while True:
            status = manager.get_status(action_id)
            if status["state"] in {s.value for s in target_states}:
                return status
            await asyncio.sleep(0.02)

    return await asyncio.wait_for(_poll(), timeout=timeout)


async def _wait_for_log_substring(
    manager: ProcessManager,
    action_id: int,
    substring: str,
    timeout: float = 5.0,
) -> dict[str, object]:
    async def _poll() -> dict[str, object]:
        while True:
            for entry in manager.get_logs(action_id):
                if substring in str(entry["line"]):
                    return entry
            await asyncio.sleep(0.02)

    return await asyncio.wait_for(_poll(), timeout=timeout)


def _wait_for_pid_gone(pid: int, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not psutil.pid_exists(pid):
            return True
        time.sleep(0.05)
    return not psutil.pid_exists(pid)


# --- DB Migration v5 & Step Validation ---


def test_db_migration_v5_and_idempotency(tmp_path: Path) -> None:
    db_path = tmp_path / "desknit.db"
    db = Database(db_path)
    db.init_db()
    # Re-running init_db must be safe and idempotent.
    db.init_db()

    conn = sqlite3.connect(db_path)
    try:
        versions = {
            int(row[0])
            for row in conn.execute("SELECT version FROM schema_migrations").fetchall()
        }
        assert 5 in versions
        columns = {row[1] for row in conn.execute("PRAGMA table_info(actions)").fetchall()}
        assert "steps_json" in columns
    finally:
        conn.close()


def test_db_chain_crud_roundtrip_and_clear(tmp_path: Path) -> None:
    db = Database(tmp_path / "desknit.db")
    db.init_db()
    sec = db.create_section("Chains")

    base = db.create_action(
        section_id=sec["id"],
        name="Build",
        start_cmd="echo build",
        cwd=str(tmp_path),
    )
    assert base["steps"] is None

    steps = [
        {"type": "action", "action_id": base["id"]},
        {
            "type": "command",
            "label": "Migrate",
            "command": "  echo migrate  ",
            "cwd": f"  {tmp_path}  ",
            "env_vars": {"APP_ENV": "test", "PORT": 8080},
        },
    ]
    chain = db.create_action(
        section_id=sec["id"],
        name="Deploy Chain",
        start_cmd="",
        cwd=str(tmp_path),
        steps=steps,
    )
    assert chain["start_cmd"] == "Chain (2 steps)"
    assert chain["steps"] == [
        {"type": "action", "action_id": base["id"]},
        {
            "type": "command",
            "label": "Migrate",
            "command": "echo migrate",
            "cwd": str(tmp_path),
            "env_vars": {"APP_ENV": "test", "PORT": "8080"},
        },
    ]

    # Updating unrelated field preserves steps.
    renamed = db.update_action(chain["id"], name="Deploy v2")
    assert renamed is not None
    assert renamed["name"] == "Deploy v2"
    assert renamed["steps"] == chain["steps"]

    # Clearing steps back to None succeeds when start_cmd is non-empty (auto-filled summary).
    cleared = db.update_action(chain["id"], steps=None)
    assert cleared is not None
    assert cleared["steps"] is None

    # Clearing steps while explicitly setting empty start_cmd must fail.
    with pytest.raises(ValueError, match="start_cmd"):
        db.update_action(chain["id"], steps=[], start_cmd="")


def test_db_step_validation_and_self_reference(tmp_path: Path) -> None:
    db = Database(tmp_path / "desknit.db")
    db.init_db()
    sec = db.create_section("Validation")

    # Single-command action still rejects empty start_cmd.
    with pytest.raises(ValueError, match="start_cmd"):
        db.create_action(section_id=sec["id"], name="Bad", start_cmd="  ", cwd=str(tmp_path))

    bad_steps_cases: list[object] = [
        "not-a-list",
        ["not-a-dict"],
        [{"type": "unknown"}],
        [{"type": "action", "action_id": True}],
        [{"type": "action", "action_id": 0}],
        [{"type": "action", "action_id": -3}],
        [{"type": "action", "action_id": "1"}],
        [{"type": "command", "command": "   "}],
        [{"type": "command", "command": "echo ok", "label": 123}],
        [{"type": "command", "command": "echo ok", "cwd": 456}],
        [{"type": "command", "command": "echo ok", "env_vars": ["a=b"]}],
    ]
    for bad in bad_steps_cases:
        with pytest.raises(ValueError):
            db.create_action(
                section_id=sec["id"],
                name="Bad Chain",
                start_cmd="",
                cwd=str(tmp_path),
                steps=bad,  # type: ignore[arg-type]
            )

    chain = db.create_action(
        section_id=sec["id"],
        name="Self Chain",
        start_cmd="",
        cwd=str(tmp_path),
        steps=[{"type": "command", "command": "echo ok"}],
    )
    with pytest.raises(ValueError, match="reference itself"):
        db.update_action(chain["id"], steps=[{"type": "action", "action_id": chain["id"]}])


# --- ProcessManager Sequential Chain Runner ---


async def test_inline_three_step_chain_runs_in_order(tmp_path: Path) -> None:
    order_file = tmp_path / "order.txt"
    pm = ProcessManager()
    chain = {
        "id": 100,
        "name": "3-Step",
        "start_cmd": "Chain (3 steps)",
        "cwd": str(tmp_path),
        "env_vars": {"BASE_VAR": "hello"},
        "steps": [
            {
                "type": "command",
                "label": "First",
                "command": _py_cmd(
                    "import os; "
                    f"open({str(order_file)!r}, 'a').write('1:' + os.environ['BASE_VAR'] + '\\n'); "
                    "print('out-1')"
                ),
                "cwd": None,
                "env_vars": {},
            },
            {
                "type": "command",
                "label": "Second",
                "command": _py_cmd(
                    "import os; "
                    f"open({str(order_file)!r}, 'a').write('2:' + os.environ['STEP_VAR'] + '\\n'); "
                    "print('out-2')"
                ),
                "cwd": None,
                "env_vars": {"STEP_VAR": "world"},
            },
            {
                "type": "command",
                "label": "Third",
                "command": _py_cmd(
                    f"open({str(order_file)!r}, 'a').write('3\\n'); print('out-3')"
                ),
                "cwd": None,
                "env_vars": {},
            },
        ],
    }

    start_status = await pm.start_action(chain)
    assert start_status["state"] == ActionState.RUNNING.value

    final = await _wait_for_state(pm, 100, {ActionState.SUCCESS, ActionState.ERROR})
    assert final["state"] == ActionState.SUCCESS.value
    assert final["returncode"] == 0
    assert order_file.read_text().splitlines() == ["1:hello", "2:world", "3"]

    lines = [entry["line"] for entry in pm.get_logs(100)]
    assert any("[Step 1/3] First" in line for line in lines)
    assert any("[Step 2/3] Second" in line for line in lines)
    assert any("[Step 3/3] Third" in line for line in lines)
    assert any("Chain completed (3/3 steps)" in line for line in lines)


async def test_chain_stops_on_error_and_skips_remaining_steps(tmp_path: Path) -> None:
    sentinel = tmp_path / "step3_ran"
    pm = ProcessManager()
    chain = {
        "id": 101,
        "name": "Fail Chain",
        "start_cmd": "Chain (3 steps)",
        "cwd": str(tmp_path),
        "env_vars": {},
        "steps": [
            {
                "type": "command",
                "label": "S1",
                "command": _py_cmd("print('s1-ok')"),
                "cwd": None,
                "env_vars": {},
            },
            {
                "type": "command",
                "label": "S2",
                "command": _py_cmd("import sys; print('boom'); sys.exit(1)"),
                "cwd": None,
                "env_vars": {},
            },
            {
                "type": "command",
                "label": "S3",
                "command": _py_cmd(f"open({str(sentinel)!r}, 'w').write('bad')"),
                "cwd": None,
                "env_vars": {},
            },
        ],
    }

    await pm.start_action(chain)
    final = await _wait_for_state(pm, 101, {ActionState.SUCCESS, ActionState.ERROR})
    assert final["state"] == ActionState.ERROR.value
    assert final["returncode"] == 1
    assert not sentinel.exists()

    lines = [entry["line"] for entry in pm.get_logs(101)]
    assert any("[Step 2/3 FAILED (exit 1)] Chain stopped" in line for line in lines)
    assert not any("[Step 3/3]" in line for line in lines)


async def test_hybrid_chain_reflects_edits_to_referenced_action(tmp_path: Path) -> None:
    db = Database(tmp_path / "desknit.db")
    db.init_db()
    sec = db.create_section("Hybrid")

    ref_action = db.create_action(
        section_id=sec["id"],
        name="Ref Step",
        start_cmd=_py_cmd("print('REF_V1')"),
        cwd=str(tmp_path),
        is_one_shot=True,
    )
    chain = db.create_action(
        section_id=sec["id"],
        name="Hybrid Chain",
        start_cmd="",
        cwd=str(tmp_path),
        steps=[
            {"type": "action", "action_id": ref_action["id"]},
            {"type": "command", "label": "Inline", "command": _py_cmd("print('INLINE_OK')")},
        ],
    )

    pm = ProcessManager(action_resolver=db.get_action)
    await pm.start_action(chain)
    final = await _wait_for_state(pm, chain["id"], {ActionState.SUCCESS, ActionState.ERROR})
    assert final["state"] == ActionState.SUCCESS.value
    lines_v1 = [entry["line"] for entry in pm.get_logs(chain["id"])]
    assert any("REF_V1" in line for line in lines_v1)
    assert any("INLINE_OK" in line for line in lines_v1)

    # Edit referenced action and re-run chain; updated command must execute.
    db.update_action(ref_action["id"], start_cmd=_py_cmd("print('REF_V2')"))
    pm.clear_logs(chain["id"])
    await pm.start_action(db.get_action(chain["id"]))  # type: ignore[arg-type]
    final2 = await _wait_for_state(pm, chain["id"], {ActionState.SUCCESS, ActionState.ERROR})
    assert final2["state"] == ActionState.SUCCESS.value
    lines_v2 = [entry["line"] for entry in pm.get_logs(chain["id"])]
    assert any("REF_V2" in line for line in lines_v2)


async def test_circular_reference_fails_cleanly_without_hanging(tmp_path: Path) -> None:
    db = Database(tmp_path / "desknit.db")
    db.init_db()
    sec = db.create_section("Cycles")

    action_a = db.create_action(
        section_id=sec["id"],
        name="A",
        start_cmd="",
        cwd=str(tmp_path),
        steps=[{"type": "command", "command": _py_cmd("print('placeholder')")}],
    )
    action_b = db.create_action(
        section_id=sec["id"],
        name="B",
        start_cmd="",
        cwd=str(tmp_path),
        steps=[{"type": "action", "action_id": action_a["id"]}],
    )
    action_a = db.update_action(
        action_a["id"],
        steps=[{"type": "action", "action_id": action_b["id"]}],
    )
    assert action_a is not None

    pm = ProcessManager(action_resolver=db.get_action)
    status = await pm.start_action(action_a)
    assert status["state"] == ActionState.ERROR.value
    lines = [entry["line"] for entry in pm.get_logs(action_a["id"])]
    assert any("Circular" in line for line in lines)


async def test_missing_referenced_action_and_cwd_fail_cleanly(tmp_path: Path) -> None:
    db = Database(tmp_path / "desknit.db")
    db.init_db()
    sec = db.create_section("Missing")

    missing_ref_chain = db.create_action(
        section_id=sec["id"],
        name="Missing Ref",
        start_cmd="",
        cwd=str(tmp_path),
        steps=[{"type": "action", "action_id": 99999}],
    )
    pm = ProcessManager(action_resolver=db.get_action)
    status = await pm.start_action(missing_ref_chain)
    assert status["state"] == ActionState.ERROR.value
    lines = [entry["line"] for entry in pm.get_logs(missing_ref_chain["id"])]
    assert any("Chain error:" in line and "99999" in line for line in lines)

    bad_cwd_chain = db.create_action(
        section_id=sec["id"],
        name="Bad Cwd",
        start_cmd="",
        cwd=str(tmp_path),
        steps=[
            {
                "type": "command",
                "command": _py_cmd("print('hi')"),
                "cwd": str(tmp_path / "does_not_exist"),
            }
        ],
    )
    status2 = await pm.start_action(bad_cwd_chain)
    assert status2["state"] == ActionState.ERROR.value
    lines2 = [entry["line"] for entry in pm.get_logs(bad_cwd_chain["id"])]
    assert any("Chain error:" in line for line in lines2)


async def test_long_running_final_step_stops_cleanly_and_kills_tree(tmp_path: Path) -> None:
    pm = ProcessManager()
    daemon_script = (
        "import subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        "print(f'CHILD_PID={child.pid}', flush=True)\n"
        "time.sleep(60)\n"
    )
    chain = {
        "id": 102,
        "name": "Daemon Chain",
        "start_cmd": "Chain (2 steps)",
        "cwd": str(tmp_path),
        "env_vars": {},
        "steps": [
            {
                "type": "command",
                "label": "Prep",
                "command": _py_cmd("print('PREP_DONE')"),
                "cwd": None,
                "env_vars": {},
            },
            {
                "type": "command",
                "label": "Serve",
                "command": _py_cmd(daemon_script),
                "cwd": None,
                "env_vars": {},
            },
        ],
    }

    await pm.start_action(chain)
    entry = await _wait_for_log_substring(pm, 102, "CHILD_PID=")
    child_pid = int(str(entry["line"]).split("CHILD_PID=")[1].strip())
    assert pm.get_status(102)["state"] == ActionState.RUNNING.value

    parent_pid = pm.get_status(102)["pid"]
    assert isinstance(parent_pid, int)

    stopped = await pm.stop_action(102)
    assert stopped["state"] == ActionState.STOPPED.value
    assert stopped["pid"] is None
    assert _wait_for_pid_gone(parent_pid)
    assert _wait_for_pid_gone(child_pid)


# --- REST API End-to-End ---


def test_rest_api_chain_create_patch_and_start(tmp_path: Path) -> None:
    app = create_app(db_path=tmp_path / "desknit.db")
    with TestClient(app) as client:
        sec = client.post("/api/sections", json={"name": "API Chains"}).json()
        base = client.post(
            f"/api/sections/{sec['id']}/actions",
            json={
                "name": "Step A",
                "start_cmd": _py_cmd("print('API_STEP_A')"),
                "cwd": str(tmp_path),
                "is_one_shot": True,
            },
        )
        assert base.status_code == 201
        base_id = base.json()["id"]

        created = client.post(
            f"/api/sections/{sec['id']}/actions",
            json={
                "name": "API Chain",
                "cwd": str(tmp_path),
                "steps": [
                    {"type": "action", "action_id": base_id},
                    {
                        "type": "command",
                        "label": "Step B",
                        "command": _py_cmd("print('API_STEP_B')"),
                    },
                ],
            },
        )
        assert created.status_code == 201
        chain = created.json()
        assert chain["start_cmd"] == "Chain (2 steps)"
        assert len(chain["steps"]) == 2

        # PATCH without steps preserves existing steps.
        patched = client.patch(f"/api/actions/{chain['id']}", json={"name": "API Chain Renamed"})
        assert patched.status_code == 200
        assert patched.json()["name"] == "API Chain Renamed"
        assert len(patched.json()["steps"]) == 2

        # Start chain and poll logs until completion.
        started = client.post(f"/api/actions/{chain['id']}/start")
        assert started.status_code == 200
        assert started.json()["state"] == ActionState.RUNNING.value

        deadline = time.monotonic() + 10.0
        final_state = None
        logs_payload = {}
        while time.monotonic() < deadline:
            logs_payload = client.get(f"/api/actions/{chain['id']}/logs").json()
            final_state = logs_payload["status"]["state"]
            if final_state in {ActionState.SUCCESS.value, ActionState.ERROR.value}:
                break
            time.sleep(0.05)

        assert final_state == ActionState.SUCCESS.value
        lines = [entry["line"] for entry in logs_payload["logs"]]
        assert any("API_STEP_A" in line for line in lines)
        assert any("API_STEP_B" in line for line in lines)

        # PATCH with steps: null clears steps back to single command.
        cleared = client.patch(f"/api/actions/{chain['id']}", json={"steps": None})
        assert cleared.status_code == 200
        assert cleared.json()["steps"] is None
