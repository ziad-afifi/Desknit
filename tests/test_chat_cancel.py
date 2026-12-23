"""Async and API tests for end-to-end chat generation cancellation."""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from backend.main import create_app


class _BlockingAsyncTransport(httpx.AsyncBaseTransport):
    """Mock transport that signals request arrival and blocks until cancelled."""

    def __init__(self, started: asyncio.Event, release: asyncio.Event) -> None:
        self.started = started
        self.release = release

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        del request
        self.started.set()
        await self.release.wait()
        return httpx.Response(
            200,
            json={"model": "test-model", "message": {"role": "assistant", "content": "late"}},
        )


def test_cancel_active_chat_aborts_inflight_and_saves_no_ghost_message(tmp_path: Path) -> None:
    async def _run() -> None:
        started = asyncio.Event()
        release = asyncio.Event()
        transport = _BlockingAsyncTransport(started=started, release=release)
        app = create_app(
            db_path=tmp_path / "test.db",
            secrets_path=tmp_path / "secrets.json",
            ollama_transport=transport,
        )
        async with app.router.lifespan_context(app):
            manager = app.state.llm_manager
            db = app.state.db

            task = asyncio.create_task(manager.run_cancellable_chat("hello", caller="ui"))
            try:
                await asyncio.wait_for(started.wait(), timeout=2.0)
                cancelled = manager.cancel_active_chats()
                assert cancelled == 1

                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(task, timeout=2.0)

                assert db.list_chat_messages() == []
            finally:
                release.set()
                if not task.done():
                    task.cancel()

    asyncio.run(_run())


def test_chat_cancel_endpoint_returns_zero_when_idle(tmp_path: Path) -> None:
    app = create_app(
        db_path=tmp_path / "test.db",
        secrets_path=tmp_path / "secrets.json",
    )
    with TestClient(app) as client:
        resp = client.post("/api/chat/cancel")
        assert resp.status_code == 200
        assert resp.json() == {"ok": True, "cancelled": 0}
