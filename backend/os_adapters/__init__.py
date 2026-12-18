"""Cross-platform OS adapter factory and exports."""

from __future__ import annotations

import sys

from backend.os_adapters.base import OSAdapter, TelemetrySnapshot
from backend.os_adapters.linux import LinuxAdapter
from backend.os_adapters.windows import WindowsAdapter


def get_os_adapter() -> OSAdapter:
    """Return the OS adapter matching the current platform."""
    if sys.platform == "win32":
        return WindowsAdapter()
    return LinuxAdapter()


__all__ = [
    "LinuxAdapter",
    "OSAdapter",
    "TelemetrySnapshot",
    "WindowsAdapter",
    "get_os_adapter",
]
