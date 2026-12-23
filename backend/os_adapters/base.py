"""Abstract OS adapter interface and telemetry snapshot model."""

from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import psutil

_RAM_WARNING_THRESHOLD = 85.0


@dataclass
class TelemetrySnapshot:
    """Point-in-time system resource metrics."""

    cpu_percent: float
    ram_used_mb: float
    ram_total_mb: float
    ram_percent: float
    ram_warning: bool
    temperature_c: float | None
    temperature_label: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize the snapshot to a JSON-friendly dictionary."""
        return {
            "cpu_percent": self.cpu_percent,
            "ram_used_mb": self.ram_used_mb,
            "ram_total_mb": self.ram_total_mb,
            "ram_percent": self.ram_percent,
            "ram_warning": self.ram_warning,
            "temperature_c": self.temperature_c,
            "temperature_label": self.temperature_label,
        }


class OSAdapter(ABC):
    """Platform-specific operations required by Desknit core modules."""

    @abstractmethod
    def config_dir(self) -> Path:
        """Return the OS-appropriate configuration directory for Desknit."""

    @abstractmethod
    def default_shell(self) -> list[str]:
        """Return the command prefix used to run shell commands."""

    @abstractmethod
    async def spawn_process(
        self,
        command: str,
        cwd: Path,
        env: dict[str, str] | None = None,
    ) -> asyncio.subprocess.Process:
        """Spawn a command in its own process group/session with piped stdio."""

    @abstractmethod
    async def kill_process_tree(
        self,
        proc: asyncio.subprocess.Process,
        timeout: float = 5.0,
    ) -> None:
        """Terminate a spawned process and any child processes it created."""

    @abstractmethod
    async def kill_pid_tree(
        self,
        pid: int,
        timeout: float = 5.0,
    ) -> bool:
        """Terminate an external process tree without killing unrelated parent terminals."""

    @abstractmethod
    def get_temperatures(self) -> float | None:
        """Return a representative CPU/system temperature in °C, or None."""

    @abstractmethod
    def elevate_command(self, command: list[str]) -> list[str]:
        """Wrap a command list with the platform's interactive elevation prompt."""

    @abstractmethod
    async def run_elevated_shell(
        self,
        command: str,
        cwd: Path,
        timeout: float = 60.0,
    ) -> tuple[int, str, str]:
        """Run an approved shell command with native OS interactive elevation (Tier 3)."""

    def get_telemetry(self) -> TelemetrySnapshot:
        """Collect CPU, RAM, and temperature metrics without failing on missing sensors."""
        cpu_percent = round(float(psutil.cpu_percent(interval=None)), 1)
        mem = psutil.virtual_memory()
        ram_used_mb = round(mem.used / (1024 * 1024), 1)
        ram_total_mb = round(mem.total / (1024 * 1024), 1)
        ram_percent = round(float(mem.percent), 1)
        ram_warning = ram_percent > _RAM_WARNING_THRESHOLD

        try:
            temperature_c = self.get_temperatures()
        except Exception:
            temperature_c = None

        temperature_label = (
            f"{temperature_c:.1f}°C" if isinstance(temperature_c, (int, float)) else "N/A"
        )
        return TelemetrySnapshot(
            cpu_percent=cpu_percent,
            ram_used_mb=ram_used_mb,
            ram_total_mb=ram_total_mb,
            ram_percent=ram_percent,
            ram_warning=ram_warning,
            temperature_c=float(temperature_c) if temperature_c is not None else None,
            temperature_label=temperature_label,
        )
