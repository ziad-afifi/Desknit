"""Linux (Ubuntu) OS adapter implementation."""

from __future__ import annotations

import asyncio
import os
import shutil
import signal
from pathlib import Path

import psutil

from backend.os_adapters.base import OSAdapter

_PREFERRED_SENSOR_KEYS = ("coretemp", "k10temp", "zenpower", "acpitz")


class LinuxAdapter(OSAdapter):
    """OS adapter for Linux desktops."""

    def config_dir(self) -> Path:
        xdg_config = os.environ.get("XDG_CONFIG_HOME")
        base = Path(xdg_config) if xdg_config else Path.home() / ".config"
        return base / "desknit"

    def default_shell(self) -> list[str]:
        return ["/bin/sh", "-c"]

    async def spawn_process(
        self,
        command: str,
        cwd: Path,
        env: dict[str, str] | None = None,
    ) -> asyncio.subprocess.Process:
        merged_env = os.environ.copy()
        if env:
            merged_env.update(env)
        # start_new_session puts the child in its own process group so killpg stops descendants.
        return await asyncio.create_subprocess_shell(
            command,
            cwd=str(cwd),
            env=merged_env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )

    async def kill_process_tree(
        self,
        proc: asyncio.subprocess.Process,
        timeout: float = 5.0,
    ) -> None:
        if proc.returncode is not None:
            return
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except ProcessLookupError:
            return

        try:
            await asyncio.wait_for(proc.wait(), timeout=timeout)
        except TimeoutError:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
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

        for key in _PREFERRED_SENSOR_KEYS:
            for entry in readings.get(key, ()):
                current = getattr(entry, "current", None)
                if current is not None and current > 0:
                    return round(float(current), 1)

        for entries in readings.values():
            for entry in entries:
                current = getattr(entry, "current", None)
                if current is not None and current > 0:
                    return round(float(current), 1)

        return None

    def elevate_command(self, command: list[str]) -> list[str]:
        return ["pkexec", *command]

    async def run_elevated_shell(
        self,
        command: str,
        cwd: Path,
        timeout: float = 60.0,
    ) -> tuple[int, str, str]:
        """Run an approved shell command via Polkit pkexec (Tier-3 interactive elevation)."""
        pkexec_bin = shutil.which("pkexec")
        if pkexec_bin is None:
            raise FileNotFoundError("pkexec is not installed on this system")

        proc = await asyncio.create_subprocess_exec(
            pkexec_bin,
            "/bin/sh",
            "-c",
            command,
            cwd=str(cwd),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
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
