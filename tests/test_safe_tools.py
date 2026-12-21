"""Tests for Phase 2 Layer-1 SafeToolExecutor and ToolRegistry."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

from backend.db import Database
from backend.os_adapters import get_os_adapter
from backend.process_manager import ProcessManager
from backend.tools import ApprovalQueue, SafeToolExecutor, ToolRegistry


class _FakeProcess:
    """Minimal asyncio subprocess stand-in for Docker CLI tests."""

    def __init__(self, returncode: int, stdout: bytes = b"", stderr: bytes = b"") -> None:
        self.returncode = returncode
        self._stdout = stdout
        self._stderr = stderr
        self.killed = False

    async def communicate(self) -> tuple[bytes, bytes]:
        return self._stdout, self._stderr

    def kill(self) -> None:
        self.killed = True

    async def wait(self) -> int:
        return self.returncode


@pytest.fixture
def tool_env(tmp_path: Path):
    """Create isolated DB, secrets, tldr cache, allowed workspace, and executor."""
    allowed_root = tmp_path / "workspace"
    allowed_root.mkdir()
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    (outside_dir / "secret.txt").write_text("do-not-read", encoding="utf-8")

    db_path = tmp_path / "desknit.db"
    secrets_path = tmp_path / "secrets.json"
    secrets_path.write_text('{"api_key": "super-secret"}', encoding="utf-8")
    tldr_dir = tmp_path / "tldr"
    tldr_dir.mkdir()

    db = Database(db_path)
    db.init_db()
    db.update_llm_settings({"allowed_roots": [str(allowed_root)]})

    adapter = get_os_adapter()
    pm = ProcessManager(os_adapter=adapter)
    executor = SafeToolExecutor(
        db=db,
        process_manager=pm,
        os_adapter=adapter,
        secrets_path=secrets_path,
        tldr_cache_dir=tldr_dir,
    )
    approval_queue = ApprovalQueue(db=db, safe_tools=executor, os_adapter=adapter)
    registry = ToolRegistry(executor, approval_queue=approval_queue)
    return {
        "tmp_path": tmp_path,
        "allowed_root": allowed_root,
        "outside_dir": outside_dir,
        "db": db,
        "db_path": db_path,
        "secrets_path": secrets_path,
        "tldr_dir": tldr_dir,
        "pm": pm,
        "executor": executor,
        "approval_queue": approval_queue,
        "registry": registry,
    }


# --- Filesystem & sandboxing ---


def test_fs_crud_and_truncation(tool_env) -> None:
    executor: SafeToolExecutor = tool_env["executor"]
    root: Path = tool_env["allowed_root"]

    nested = root / "projects" / "alpha"
    assert executor.create_dir(str(nested))["created"] is True
    assert nested.is_dir()

    file_path = nested / "notes.txt"
    write_res = executor.write_file(str(file_path), "hello world " * 20)
    assert write_res["bytes_written"] == len(("hello world " * 20).encode("utf-8"))

    read_full = executor.read_file(str(file_path))
    assert read_full["truncated"] is False
    assert read_full["content"] == "hello world " * 20

    read_trunc = executor.read_file(str(file_path), max_bytes=10)
    assert read_trunc["truncated"] is True
    assert read_trunc["content"] == "hello worl"

    # Clamp max_bytes below minimum to 1.
    read_clamped = executor.read_file(str(file_path), max_bytes=0)
    assert read_clamped["truncated"] is True
    assert len(read_clamped["content"]) == 1

    listed = executor.list_dir(str(root / "projects"))
    assert listed["truncated"] is False
    assert listed["entries"] == [{"name": "alpha", "type": "dir", "size_bytes": None}]


def test_list_dir_sorted_dirs_first_and_capped(tool_env) -> None:
    executor: SafeToolExecutor = tool_env["executor"]
    root: Path = tool_env["allowed_root"]
    (root / "z_dir").mkdir()
    (root / "a_file.txt").write_text("x", encoding="utf-8")

    listed = executor.list_dir(str(root))
    assert listed["entries"][0]["type"] == "dir"
    assert listed["entries"][0]["name"] == "z_dir"
    assert listed["entries"][1]["type"] == "file"
    assert listed["entries"][1]["name"] == "a_file.txt"
    assert listed["entries"][1]["size_bytes"] == 1

    cap_dir = root / "many"
    cap_dir.mkdir()
    for i in range(205):
        (cap_dir / f"f{i:03d}.txt").write_text("1", encoding="utf-8")

    capped = executor.list_dir(str(cap_dir))
    assert len(capped["entries"]) == 200
    assert capped["truncated"] is True


def test_sandboxing_blocks_escapes_and_sensitive_files(tool_env) -> None:
    executor: SafeToolExecutor = tool_env["executor"]
    root: Path = tool_env["allowed_root"]
    outside: Path = tool_env["outside_dir"]

    # Path traversal outside allowed root
    with pytest.raises(PermissionError):
        executor.read_file(str(root / ".." / "outside" / "secret.txt"))

    # Symlink pointing outside allowed root
    symlink_path = root / "escape_link.txt"
    symlink_path.symlink_to(outside / "secret.txt")
    with pytest.raises(PermissionError):
        executor.read_file(str(symlink_path))

    # System path
    with pytest.raises(PermissionError):
        executor.read_file("/etc/passwd")

    # Even if tmp_path itself is added to allowed_roots, sensitive Desknit files stay blocked
    tool_env["db"].update_llm_settings({"allowed_roots": [str(tool_env["tmp_path"])]})
    with pytest.raises(PermissionError):
        executor.read_file(str(tool_env["secrets_path"]))
    with pytest.raises(PermissionError):
        executor.read_file(str(tool_env["db_path"]))
    with pytest.raises(PermissionError):
        executor.resolve_safe_path(f"{tool_env['db_path']}-wal")
    with pytest.raises(PermissionError):
        executor.resolve_safe_path(f"{tool_env['db_path']}-shm")

    env_file = root / ".env"
    env_file.write_text("TOKEN=abc", encoding="utf-8")
    with pytest.raises(PermissionError):
        executor.read_file(str(env_file))

    env_local = root / ".env.local"
    env_local.write_text("TOKEN=xyz", encoding="utf-8")
    with pytest.raises(PermissionError):
        executor.read_file(str(env_local))

    # .env.example is explicitly allowed
    env_example = root / ".env.example"
    env_example.write_text("TOKEN=", encoding="utf-8")
    assert executor.read_file(str(env_example))["content"] == "TOKEN="

    with pytest.raises(ValueError):
        executor.resolve_safe_path("   ")


# --- System health & actions ---


async def test_health_and_action_lifecycle(tool_env) -> None:
    executor: SafeToolExecutor = tool_env["executor"]
    db: Database = tool_env["db"]
    root: Path = tool_env["allowed_root"]

    health = executor.get_system_health()
    for key in ("cpu_percent", "ram_used_mb", "ram_total_mb", "ram_percent", "disk_total_gb"):
        assert key in health

    section = db.create_section("Tools Test")
    cmd = (
        f'"{sys.executable}" -u -c '
        '"import time; print(\'alive\', flush=True); time.sleep(10)"'
    )
    action = db.create_action(
        section_id=section["id"],
        name="Sleeper",
        start_cmd=cmd,
        cwd=str(root),
    )

    listed = executor.list_sections_and_actions()
    flat_actions = [a for s in listed["sections"] for a in s["actions"]]
    matching = [a for a in flat_actions if a["id"] == action["id"]]
    assert len(matching) == 1
    assert matching[0]["runtime"]["state"] == "STOPPED"

    started = await executor.run_action(action["id"])
    assert started["already_running"] is False
    assert started["status"]["state"] == "RUNNING"

    started_again = await executor.run_action(action["id"])
    assert started_again["already_running"] is True

    await asyncio.sleep(0.3)
    logs = executor.get_action_logs(action["id"], tail=500)
    assert logs["action_id"] == action["id"]
    assert logs["name"] == "Sleeper"
    assert any("alive" in entry["line"] for entry in logs["logs"])

    stopped = await executor.stop_action(action["id"])
    assert stopped["status"]["state"] == "STOPPED"

    with pytest.raises(ValueError):
        await executor.run_action(999999)


# --- Docker ---


async def test_docker_tools_and_validation(tool_env, monkeypatch: pytest.MonkeyPatch) -> None:
    executor: SafeToolExecutor = tool_env["executor"]
    calls: list[tuple[str, ...]] = []

    async def fake_exec(*args, **_kwargs):
        calls.append(tuple(args))
        if args[1] == "ps":
            payload = (
                json.dumps(
                    {
                        "ID": "abc123",
                        "Names": "postgres-dev",
                        "Image": "postgres:16",
                        "Status": "Up 2 hours",
                        "State": "running",
                    }
                )
                + "\n"
            ).encode("utf-8")
            return _FakeProcess(0, stdout=payload)
        return _FakeProcess(0, stdout=f"{args[2]}\n".encode())

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)

    listed = await executor.docker_list()
    assert listed["available"] is True
    assert listed["containers"] == [
        {
            "id": "abc123",
            "name": "postgres-dev",
            "image": "postgres:16",
            "status": "Up 2 hours",
            "state": "running",
        }
    ]

    started = await executor.docker_start("postgres-dev")
    assert started["ok"] is True
    stopped = await executor.docker_stop("postgres-dev")
    assert stopped["ok"] is True

    for bad_name in ("--help", "db; rm -rf /", "-a", "bad name"):
        with pytest.raises(ValueError):
            await executor.docker_start(bad_name)
        with pytest.raises(ValueError):
            await executor.docker_stop(bad_name)

    async def missing_docker(*_args, **_kwargs):
        raise FileNotFoundError("docker not found")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", missing_docker)
    unavailable = await executor.docker_list()
    assert unavailable["available"] is False
    assert unavailable["containers"] == []


# --- tldr ---


async def test_lookup_tldr(tool_env, monkeypatch: pytest.MonkeyPatch) -> None:
    executor: SafeToolExecutor = tool_env["executor"]
    tldr_dir: Path = tool_env["tldr_dir"]

    (tldr_dir / "linux").mkdir()
    (tldr_dir / "common").mkdir()
    (tldr_dir / "linux" / "tar.md").write_text("# tar\nArchive utility\n", encoding="utf-8")
    (tldr_dir / "common" / "git.md").write_text("# git\nVersion control\n", encoding="utf-8")

    tar = await executor.lookup_tldr("tar")
    assert tar["found"] is True
    assert tar["source"] == "local-cache"
    assert "Archive utility" in tar["content"]

    git = await executor.lookup_tldr("git")
    assert git["found"] is True
    assert git["source"] == "local-cache"
    assert "Version control" in git["content"]

    for bad_cmd in ("../etc/passwd", "-rf", "a..b", "ls;id"):
        with pytest.raises(ValueError):
            await executor.lookup_tldr(bad_cmd)

    monkeypatch.setattr("shutil.which", lambda _name: None)
    missing = await executor.lookup_tldr("nonexistentcmd")
    assert missing["found"] is False
    assert missing["source"] == "none"


# --- ToolRegistry ---


async def test_tool_registry_schemas_and_dispatch(tool_env) -> None:
    registry: ToolRegistry = tool_env["registry"]
    executor: SafeToolExecutor = tool_env["executor"]
    root: Path = tool_env["allowed_root"]

    schemas = registry.get_openai_tool_schemas()
    assert len(schemas) == 16
    names = {s["function"]["name"] for s in schemas}
    assert names == {
        "list_dir",
        "create_dir",
        "read_file",
        "write_file",
        "get_system_health",
        "list_sections_and_actions",
        "run_action",
        "stop_action",
        "get_action_logs",
        "docker_list",
        "docker_start",
        "docker_stop",
        "lookup_tldr",
        "delete_path",
        "propose_shell_command",
        "run_root_helper",
    }
    for schema in schemas:
        assert schema["function"]["parameters"]["additionalProperties"] is False

    # Without approval_queue attached, only the 13 Layer-1 schemas are exposed.
    layer1_only = ToolRegistry(executor)
    assert len(layer1_only.get_openai_tool_schemas()) == 13
    for gated in ("delete_path", "propose_shell_command", "run_root_helper"):
        blocked = await layer1_only.execute(gated, {})
        assert blocked["ok"] is False
        assert blocked["error"] == "Approval queue is not configured."

    # Valid dict & JSON-string dispatch
    target = root / "via_registry.txt"
    write_res = await registry.execute(
        "write_file",
        json.dumps({"path": str(target), "content": "ok"}),
    )
    assert write_res["ok"] is True
    assert write_res["tool"] == "write_file"

    read_res = await registry.execute("read_file", {"path": str(target)})
    assert read_res["ok"] is True
    assert read_res["result"]["content"] == "ok"

    # Phase 3 Layer-2 tools queue PENDING approvals and do NOT execute directly.
    del_res = await registry.execute(
        "delete_path",
        {"path": str(target), "reason": "cleanup"},
        requester="Local Agent",
    )
    assert del_res["ok"] is True
    assert del_res["result"]["status"] == "pending_approval"
    assert del_res["result"]["approval"]["status"] == "PENDING"
    assert del_res["result"]["approval"]["requester"] == "Local Agent"
    assert target.exists()

    marker = root / "should_not_exist.txt"
    shell_res = await registry.execute(
        "propose_shell_command",
        {"command": f"echo hi > {marker}", "cwd": str(root), "reason": "test"},
    )
    assert shell_res["ok"] is True
    assert shell_res["result"]["status"] == "pending_approval"
    assert shell_res["result"]["approval"]["status"] == "PENDING"
    assert not marker.exists()

    # Unknown tool & invalid JSON args
    unknown = await registry.execute("does_not_exist", {})
    assert unknown["ok"] is False
    assert "Unknown tool" in unknown["error"]

    bad_json = await registry.execute("list_dir", "{not-json")
    assert bad_json["ok"] is False
    assert bad_json["error"] == "Invalid JSON tool arguments"

    # Sandbox error wrapped cleanly
    denied = await registry.execute("read_file", {"path": "/etc/passwd"})
    assert denied["ok"] is False
