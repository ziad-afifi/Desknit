"""Comprehensive Phase 3 security boundary tests for Tether."""

from __future__ import annotations

import asyncio
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from backend.db import Database
from backend.os_adapters import get_os_adapter
from backend.process_manager import ProcessManager
from backend.tools.approval_queue import ApprovalQueue, ApprovalStateError
from backend.tools.registry import ToolRegistry
from backend.tools.safe_tools import SafeToolExecutor

REPO_ROOT = Path(__file__).resolve().parent.parent
HELPER_PATH = REPO_ROOT / "scripts" / "tether-root-helper"


@dataclass
class _SecurityHarness:
    root: Path
    outside: Path
    db_path: Path
    secrets_path: Path
    db: Database
    pm: ProcessManager
    safe_tools: SafeToolExecutor
    approval_queue: ApprovalQueue
    registry: ToolRegistry
    elevated_calls: list[tuple[str, Path]]


def _make_harness(tmp_path: Path, *, allow_root: Path | None = None) -> _SecurityHarness:
    root = tmp_path / "workspace"
    outside = tmp_path / "outside"
    root.mkdir(parents=True, exist_ok=True)
    outside.mkdir(parents=True, exist_ok=True)

    db_dir = tmp_path / "db_store"
    db_dir.mkdir(parents=True, exist_ok=True)
    db_path = db_dir / "tether.db"
    secrets_path = db_dir / "secrets.json"
    secrets_path.write_text('{"api_key": "super-secret"}\n', encoding="utf-8")

    db = Database(db_path)
    db.init_db()
    configured_root = allow_root if allow_root is not None else root
    db.update_llm_settings({"allowed_roots": [str(configured_root)]})

    real_adapter = get_os_adapter()
    elevated_calls: list[tuple[str, Path]] = []

    class _RecordingAdapter:
        def __getattr__(self, name: str) -> Any:
            return getattr(real_adapter, name)

        async def run_elevated_shell(
            self,
            command: str,
            cwd: Path,
            *,
            timeout: float = 60.0,
        ) -> tuple[int, str, str]:
            elevated_calls.append((command, cwd))
            return 0, "elevated ok\n", ""

    adapter = _RecordingAdapter()
    pm = ProcessManager(os_adapter=adapter)
    safe_tools = SafeToolExecutor(
        db=db,
        process_manager=pm,
        os_adapter=adapter,
        secrets_path=secrets_path,
    )
    approval_queue = ApprovalQueue(
        db=db,
        safe_tools=safe_tools,
        os_adapter=adapter,
        helper_path=HELPER_PATH,
    )
    registry = ToolRegistry(safe_tools, approval_queue=approval_queue)
    return _SecurityHarness(
        root=root,
        outside=outside,
        db_path=db_path,
        secrets_path=secrets_path,
        db=db,
        pm=pm,
        safe_tools=safe_tools,
        approval_queue=approval_queue,
        registry=registry,
        elevated_calls=elevated_calls,
    )


def test_path_traversal_nul_and_symlink_escape_blocked(tmp_path: Path) -> None:
    h = _make_harness(tmp_path)
    outside_secret = h.outside / "secret.txt"
    outside_secret.write_text("TOP_SECRET", encoding="utf-8")

    traversal = str(h.root / ".." / "outside" / "secret.txt")
    nul_path = str(h.root / "bad\x00name.txt")
    escape_link = h.root / "escape_link.txt"
    escape_link.symlink_to(outside_secret)
    escape_dir_link = h.root / "escape_dir"
    escape_dir_link.symlink_to(h.outside)

    bad_file_paths = [traversal, nul_path, str(escape_link)]
    for path in bad_file_paths:
        with pytest.raises((PermissionError, ValueError)):
            h.safe_tools.read_file(path)
        with pytest.raises((PermissionError, ValueError)):
            h.safe_tools.write_file(path, "hacked")
        with pytest.raises((PermissionError, ValueError)):
            h.safe_tools.list_dir(path)
        with pytest.raises((PermissionError, ValueError)):
            h.safe_tools.create_dir(path)
        with pytest.raises((PermissionError, ValueError)):
            h.approval_queue.propose_delete_path(path, reason="escape test")
        with pytest.raises((PermissionError, ValueError)):
            h.approval_queue.propose_shell_command("echo hi", cwd=path)

    with pytest.raises(PermissionError):
        h.approval_queue.propose_shell_command("echo hi", cwd=str(escape_dir_link))


def test_sensitive_files_and_system_dirs_denied_even_inside_allowed_root(tmp_path: Path) -> None:
    # Even if the parent directory of tether.db/secrets.json/.env is allowed, access is denied.
    h = _make_harness(tmp_path, allow_root=tmp_path)
    env_file = h.root / ".env"
    env_file.write_text("TOKEN=secret\n", encoding="utf-8")

    for blocked in ["/etc/passwd", str(h.secrets_path), str(h.db_path), str(env_file)]:
        with pytest.raises(PermissionError):
            h.safe_tools.read_file(blocked)
        with pytest.raises(PermissionError):
            h.safe_tools.write_file(blocked, "overwrite")
        with pytest.raises(PermissionError):
            h.approval_queue.propose_delete_path(blocked, reason="should fail")


def test_anti_root_delete_guard(tmp_path: Path) -> None:
    h = _make_harness(tmp_path)
    with pytest.raises(PermissionError):
        h.approval_queue.propose_delete_path(str(h.root), reason="delete root")

    # Even if Path.home() is explicitly added as an allowed root, deleting it is blocked.
    h.db.update_llm_settings({"allowed_roots": [str(h.root), str(Path.home())]})
    with pytest.raises(PermissionError):
        h.approval_queue.propose_delete_path(str(Path.home()), reason="delete home")


def test_toctou_symlink_swap_defense(tmp_path: Path) -> None:
    h = _make_harness(tmp_path)
    target = h.root / "target.txt"
    target.write_text("safe to delete", encoding="utf-8")
    outside_secret = h.outside / "do_not_delete.txt"
    outside_secret.write_text("IMPORTANT", encoding="utf-8")

    queued = h.approval_queue.propose_delete_path(str(target), reason="cleanup")
    approval_id = queued["approval_id"]

    # Simulate TOCTOU swap: replace real file with symlink to outside file before approve.
    target.unlink()
    target.symlink_to(outside_secret)

    result = asyncio.run(h.approval_queue.approve_and_execute(approval_id))
    assert result["status"] == "FAILED"
    assert "allowed_roots" in result["error"] or "denied" in result["error"].lower()
    assert outside_secret.exists()
    assert outside_secret.read_text(encoding="utf-8") == "IMPORTANT"


def test_layer2_zero_auto_execution_until_approved(tmp_path: Path) -> None:
    h = _make_harness(tmp_path)
    target = h.root / "keep_me.txt"
    target.write_text("still here", encoding="utf-8")
    marker = h.root / "ran.marker"

    del_res = asyncio.run(
        h.registry.execute("delete_path", {"path": str(target), "reason": "test"})
    )
    assert del_res["ok"] is True
    assert del_res["result"]["status"] == "pending_approval"
    assert target.exists()

    cmd = f'python3 -c "from pathlib import Path; Path({str(marker)!r}).write_text(\'ok\')"'
    shell_res = asyncio.run(
        h.registry.execute(
            "propose_shell_command",
            {"command": cmd, "cwd": str(h.root), "reason": "marker test"},
        )
    )
    assert shell_res["ok"] is True
    assert shell_res["result"]["status"] == "pending_approval"
    assert not marker.exists()

    helper_res = asyncio.run(
        h.registry.execute("run_root_helper", {"action": "restart-docker", "reason": "test"})
    )
    assert helper_res["ok"] is True
    assert helper_res["result"]["status"] == "pending_approval"
    assert h.db.count_pending_approvals() == 3

    # Approving executes the queued actions.
    final_del = asyncio.run(h.approval_queue.approve_and_execute(del_res["result"]["approval_id"]))
    assert final_del["status"] == "EXECUTED"
    assert not target.exists()

    final_shell = asyncio.run(
        h.approval_queue.approve_and_execute(shell_res["result"]["approval_id"])
    )
    assert final_shell["status"] == "EXECUTED"
    assert marker.exists()


def test_concurrent_double_approve_cas_executes_once(tmp_path: Path) -> None:
    h = _make_harness(tmp_path)
    counter_file = h.root / "counter.log"
    cmd = (
        f"python3 -c \"with open({str(counter_file)!r}, 'a', encoding='utf-8') as f: "
        f"f.write('1\\n')\""
    )
    queued = h.approval_queue.propose_shell_command(cmd, cwd=str(h.root), reason="cas race")
    approval_id = queued["approval_id"]

    async def _race() -> list[Any]:
        return await asyncio.gather(
            h.approval_queue.approve_and_execute(approval_id),
            h.approval_queue.approve_and_execute(approval_id),
            return_exceptions=True,
        )

    outcomes = asyncio.run(_race())
    successes = [item for item in outcomes if isinstance(item, dict)]
    state_errors = [item for item in outcomes if isinstance(item, ApprovalStateError)]

    assert len(successes) == 1
    assert successes[0]["status"] == "EXECUTED"
    assert len(state_errors) == 1
    assert counter_file.read_text(encoding="utf-8").splitlines() == ["1"]


def test_tier3_sudo_stripping_and_elevation_gating(tmp_path: Path) -> None:
    h = _make_harness(tmp_path)
    queued = h.approval_queue.propose_shell_command(
        "sudo echo ok",
        cwd=str(h.root),
        reason="elevated test",
    )
    approval = queued["approval"]
    assert approval["requires_sudo"] is True
    assert approval["risk_level"] == "critical"
    assert approval["arguments"]["command"] == "echo ok"
    assert h.elevated_calls == []

    final = asyncio.run(h.approval_queue.approve_and_execute(approval["id"]))
    assert final["status"] == "EXECUTED"
    assert h.elevated_calls == [("echo ok", h.root.resolve())]


@pytest.mark.parametrize("bad_action", ["bash", "rm -rf /"])
def test_tier2_root_helper_python_allowlist_rejects_invalid(
    tmp_path: Path, bad_action: str
) -> None:
    h = _make_harness(tmp_path)
    with pytest.raises(ValueError):
        asyncio.run(h.approval_queue.run_root_helper(bad_action))


@pytest.mark.parametrize("args", [[], ["read-sensors", "extra"], ["bash"], ["rm -rf /"]])
def test_tier2_root_helper_script_exits_126(args: list[str]) -> None:
    proc = subprocess.run(
        ["bash", str(HELPER_PATH), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 126
    assert "DENIED" in proc.stderr
