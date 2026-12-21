"""Tests for Tier-2 desknit-root-helper hardening, sudoers example, and Tier-3 elevation."""

from __future__ import annotations

import asyncio
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest

from backend.os_adapters.linux import LinuxAdapter
from backend.os_adapters.windows import WindowsAdapter

REPO_ROOT = Path(__file__).resolve().parent.parent
HELPER_PATH = REPO_ROOT / "scripts" / "desknit-root-helper"
SUDOERS_PATH = REPO_ROOT / "scripts" / "desknit.sudoers.example"


class _FakeProcess:
    def __init__(self, returncode: int = 0, stdout: bytes = b"", stderr: bytes = b"") -> None:
        self.pid = 4242
        self.returncode = returncode
        self._stdout = stdout
        self._stderr = stderr

    async def communicate(self) -> tuple[bytes, bytes]:
        return (self._stdout, self._stderr)

    async def wait(self) -> int:
        return self.returncode


def test_root_helper_syntax_and_arg_check_order() -> None:
    syntax = subprocess.run(
        ["bash", "-n", str(HELPER_PATH)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert syntax.returncode == 0, syntax.stderr

    content = HELPER_PATH.read_text(encoding="utf-8")
    arg_check_pos = content.find("$# -ne 1")
    action_assign_pos = content.find("ACTION=")
    assert arg_check_pos != -1, "Missing argument count check '$# -ne 1'"
    assert action_assign_pos != -1, "Missing ACTION assignment"
    assert arg_check_pos < action_assign_pos, (
        "Argument count check '$# -ne 1' must appear BEFORE ACTION assignment"
    )


def test_root_helper_rejects_zero_args() -> None:
    result = subprocess.run(
        ["bash", str(HELPER_PATH)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 126
    assert "DENIED" in result.stderr


def test_root_helper_rejects_multiple_args() -> None:
    result = subprocess.run(
        ["bash", str(HELPER_PATH), "read-sensors", "extra"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 126
    assert "DENIED" in result.stderr


@pytest.mark.parametrize("bad_action", ["rm -rf /", "--help", "bash"])
def test_root_helper_rejects_disallowed_actions(bad_action: str) -> None:
    result = subprocess.run(
        ["bash", str(HELPER_PATH), bad_action],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 126
    assert "DENIED" in result.stderr


def test_sudoers_example_scoped_to_helper_only() -> None:
    content = SUDOERS_PATH.read_text(encoding="utf-8")
    assert "/usr/local/bin/desknit-root-helper" in content

    active_lines = [
        line.strip()
        for line in content.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert active_lines, "Expected at least one active sudoers rule line"
    for line in active_lines:
        assert not re.search(r"NOPASSWD:\s*ALL\b", line), f"Unsafe sudoers rule: {line}"
        assert "/usr/local/bin/desknit-root-helper" in line


def test_linux_run_elevated_shell_invokes_pkexec(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    captured: dict[str, Any] = {}

    async def fake_exec(*args: Any, **kwargs: Any) -> _FakeProcess:
        captured["args"] = args
        captured["kwargs"] = kwargs
        return _FakeProcess(returncode=0, stdout=b"ok\n", stderr=b"")

    monkeypatch.setattr("backend.os_adapters.linux.shutil.which", lambda name: "/usr/bin/pkexec")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)

    adapter = LinuxAdapter()
    code, out, err = asyncio.run(
        adapter.run_elevated_shell("echo hello", cwd=tmp_path, timeout=10.0)
    )

    assert (code, out, err) == (0, "ok\n", "")
    assert captured["args"] == ("/usr/bin/pkexec", "/bin/sh", "-c", "echo hello")
    assert captured["kwargs"]["cwd"] == str(tmp_path)
    assert captured["kwargs"]["start_new_session"] is True


def test_linux_run_elevated_shell_missing_pkexec(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr("backend.os_adapters.linux.shutil.which", lambda name: None)

    adapter = LinuxAdapter()
    with pytest.raises(FileNotFoundError, match="pkexec"):
        asyncio.run(adapter.run_elevated_shell("echo hello", cwd=tmp_path))


def test_windows_run_elevated_shell_invokes_runas_with_escaping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    async def fake_exec(*args: Any, **kwargs: Any) -> _FakeProcess:
        captured["args"] = args
        captured["kwargs"] = kwargs
        return _FakeProcess(returncode=0, stdout=b"done", stderr=b"")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)

    adapter = WindowsAdapter()
    cwd = Path("/tmp/it's-a-dir")
    cmd = "echo 'hi'"
    code, out, err = asyncio.run(adapter.run_elevated_shell(cmd, cwd=cwd, timeout=15.0))

    assert (code, out, err) == (0, "done", "")
    args = captured["args"]
    assert args[:3] == ("powershell", "-NoProfile", "-Command")
    ps_script = args[3]
    assert "Start-Process" in ps_script
    assert "-Verb RunAs" in ps_script
    assert "echo ''hi''" in ps_script
    assert "it''s-a-dir" in ps_script
    assert captured["kwargs"]["cwd"] == str(cwd)
