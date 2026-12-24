"""Unit tests for live local URL detection and safe external URL opening."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from backend.main import PyWebViewBridge
from backend.process_manager import ActionState, ProcessManager


def test_process_manager_extracts_ansi_and_normalizes_wildcard_url() -> None:
    pm = ProcessManager()
    action_id = 101
    runtime = pm._get_or_create_runtime(action_id)
    runtime.state = ActionState.RUNNING

    status_queue = pm.subscribe_status()
    pm._append_log(
        action_id,
        "stderr",
        "\x1b[32mINFO:\x1b[0m Uvicorn running on http://0.0.0.0:8000 (Press CTRL+C to quit)\n",
    )

    status = pm.get_status(action_id)
    assert status["detected_url"] == "http://127.0.0.1:8000"

    event = status_queue.get_nowait()
    assert event["type"] == "status"
    assert event["detected_url"] == "http://127.0.0.1:8000"


def test_process_manager_preserves_localhost_url_with_trailing_slash() -> None:
    pm = ProcessManager()
    action_id = 102
    runtime = pm._get_or_create_runtime(action_id)
    runtime.state = ActionState.RUNNING

    pm._append_log(action_id, "stdout", "  ➜  Local:   http://localhost:5173/\n")
    assert pm.get_status(action_id)["detected_url"] == "http://localhost:5173/"


def test_process_manager_ignores_external_non_local_urls() -> None:
    pm = ProcessManager()
    action_id = 103
    runtime = pm._get_or_create_runtime(action_id)
    runtime.state = ActionState.RUNNING

    pm._append_log(action_id, "stdout", "Docs available at https://example.com/guide\n")
    assert pm.get_status(action_id)["detected_url"] is None


def test_process_manager_resets_detected_url_on_stop(tmp_path: Path) -> None:
    async def _run() -> None:
        pm = ProcessManager()
        action = {
            "id": 104,
            "name": "Local Web",
            "cwd": str(tmp_path),
            "start_cmd": (
                f'"{sys.executable}" -u -c "'
                "import time; print('Listening on http://127.0.0.1:8123', flush=True); "
                'time.sleep(30)"'
            ),
            "stop_cmd": None,
            "env_vars": {},
            "is_one_shot": False,
        }
        await pm.start_action(action)
        try:
            deadline = asyncio.get_running_loop().time() + 5.0
            while pm.get_status(104)["detected_url"] is None:
                if asyncio.get_running_loop().time() >= deadline:
                    pytest.fail("Timed out waiting for detected_url")
                await asyncio.sleep(0.05)

            assert pm.get_status(104)["detected_url"] == "http://127.0.0.1:8123"
        finally:
            stopped = await pm.stop_action(104)

        assert stopped["detected_url"] is None

    asyncio.run(_run())


def test_bridge_open_url_accepts_http_and_https() -> None:
    bridge = PyWebViewBridge()
    with patch("backend.main.webbrowser.open", return_value=True) as mock_open:
        assert bridge.open_url("http://127.0.0.1:8080") is True
        assert bridge.open_url("https://localhost:3000") is True

    assert mock_open.call_count == 2
    mock_open.assert_any_call("http://127.0.0.1:8080")
    mock_open.assert_any_call("https://localhost:3000")


@pytest.mark.parametrize(
    "bad_url",
    [
        "file:///etc/passwd",
        "javascript:alert(1)",
        "",
        "   ",
        "http://",
        "https://",
        "ftp://127.0.0.1:21",
    ],
)
def test_bridge_open_url_rejects_unsafe_or_invalid_urls(bad_url: str) -> None:
    bridge = PyWebViewBridge()
    with patch("backend.main.webbrowser.open") as mock_open:
        assert bridge.open_url(bad_url) is False
        mock_open.assert_not_called()
