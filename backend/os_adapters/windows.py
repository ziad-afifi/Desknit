"""Windows OS adapter implementation."""

from __future__ import annotations

import asyncio
import os
import subprocess
from pathlib import Path

import psutil

from backend.os_adapters.base import OSAdapter

_CREATE_NEW_PROCESS_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)


class WindowsAdapter(OSAdapter):
    """OS adapter for Windows desktops."""

    def config_dir(self) -> Path:
        appdata = os.environ.get("APPDATA", str(Path.home() / "AppData" / "Roaming"))
        return Path(appdata) / "desknit"

    def default_shell(self) -> list[str]:
        return ["cmd", "/c"]

    async def spawn_process(
        self,
        command: str,
        cwd: Path,
        env: dict[str, str] | None = None,
    ) -> asyncio.subprocess.Process:
        merged_env = os.environ.copy()
        if env:
            merged_env.update(env)
        return await asyncio.create_subprocess_shell(
            command,
            cwd=str(cwd),
            env=merged_env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            creationflags=_CREATE_NEW_PROCESS_GROUP,
        )

    async def kill_process_tree(
        self,
        proc: asyncio.subprocess.Process,
        timeout: float = 5.0,
    ) -> None:
        if proc.returncode is not None:
            return
        try:
            killer = await asyncio.create_subprocess_exec(
                "taskkill",
                "/F",
                "/T",
                "/PID",
                str(proc.pid),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(killer.wait(), timeout=timeout)
            await asyncio.wait_for(proc.wait(), timeout=timeout)
        except Exception:
            try:
                proc.kill()
            except ProcessLookupError:
                return
            await proc.wait()

    async def kill_pid_tree(
        self,
        pid: int,
        timeout: float = 5.0,
    ) -> bool:
        """Terminate an externally started PID tree via taskkill (graceful then forced)."""
        if not psutil.pid_exists(pid):
            return True

        try:
            graceful = await asyncio.create_subprocess_exec(
                "taskkill",
                "/T",
                "/PID",
                str(pid),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(graceful.wait(), timeout=timeout)
        except Exception:
            pass

        if not psutil.pid_exists(pid):
            return True

        try:
            forced = await asyncio.create_subprocess_exec(
                "taskkill",
                "/F",
                "/T",
                "/PID",
                str(pid),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(forced.wait(), timeout=max(1.0, timeout))
        except Exception:
            return False

        return not psutil.pid_exists(pid)

    def get_temperatures(self) -> float | None:
        sensors_fn = getattr(psutil, "sensors_temperatures", None)
        if sensors_fn is None:
            return None
        try:
            readings = sensors_fn()
        except Exception:
            return None
        if not readings:
            return None
        return None

    def elevate_command(self, command: list[str]) -> list[str]:
        return ["powershell", "-NoProfile", "-Command", "Start-Process", "-Verb", "RunAs", *command]

    async def run_elevated_shell(
        self,
        command: str,
        cwd: Path,
        timeout: float = 60.0,
    ) -> tuple[int, str, str]:
        """Run an approved shell command via Windows UAC PowerShell RunAs (Tier 3)."""
        escaped_cmd = command.replace("'", "''")
        escaped_cwd = str(cwd).replace("'", "''")
        ps_script = (
            "$p = Start-Process -FilePath 'cmd.exe' "
            f"-ArgumentList '/c', '{escaped_cmd}' "
            f"-WorkingDirectory '{escaped_cwd}' "
            "-Verb RunAs -Wait -PassThru; "
            "exit $p.ExitCode"
        )
        proc = await asyncio.create_subprocess_exec(
            "powershell",
            "-NoProfile",
            "-Command",
            ps_script,
            cwd=str(cwd),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout_bytes, stderr_bytes = await asyncio.wait_for(
                proc.communicate(),
                timeout=timeout,
            )
        except TimeoutError:
            await self.kill_process_tree(proc)
            raise

        stdout_text = stdout_bytes.decode("utf-8", errors="replace") if stdout_bytes else ""
        stderr_text = stderr_bytes.decode("utf-8", errors="replace") if stderr_bytes else ""
        return (proc.returncode if proc.returncode is not None else 1, stdout_text, stderr_text)
