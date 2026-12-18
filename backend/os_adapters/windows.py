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
        return Path(appdata) / "tether"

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
