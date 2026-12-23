"""Tests for flexible local OpenAI-compatible providers and model discovery."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from backend.db import Database
from backend.llm_manager import (
    LLMConfigError,
    LLMManager,
    _is_local_host,
    normalize_provider_base_url,
)
from backend.main import create_app
from backend.os_adapters import get_os_adapter
from backend.process_manager import ProcessManager
from backend.secrets_store import SecretsStore
from backend.tools.registry import ToolRegistry
from backend.tools.safe_tools import SafeToolExecutor


def _make_client(
    tmp_path: Path,
    *,
    ollama_handler: Any = None,
    external_handler: Any = None,
) -> TestClient:
    ollama_transport = (
        httpx.MockTransport(ollama_handler) if ollama_handler is not None else None
    )
    external_transport = (
        httpx.MockTransport(external_handler) if external_handler is not None else None
    )
    app = create_app(
        db_path=tmp_path / "test.db",
        secrets_path=tmp_path / "secrets.json",
        ollama_transport=ollama_transport,
        external_transport=external_transport,
    )
    return TestClient(app)


def _make_manager(
    tmp_path: Path,
    *,
    ollama_handler: Any = None,
    external_handler: Any = None,
) -> tuple[Database, SecretsStore, LLMManager]:
    db = Database(tmp_path / "desknit.db")
    db.init_db()
    db.update_llm_settings({"allowed_roots": [str(tmp_path)]})
    secrets_path = tmp_path / "secrets.json"
    secrets = SecretsStore(secrets_path)
    adapter = get_os_adapter()
    pm = ProcessManager(os_adapter=adapter)
    executor = SafeToolExecutor(
        db=db,
        process_manager=pm,
        os_adapter=adapter,
        secrets_path=secrets_path,
        tldr_cache_dir=tmp_path / "tldr",
    )
    registry = ToolRegistry(executor)
    manager = LLMManager(
        db=db,
        secrets_store=secrets,
        tool_registry=registry,
        ollama_transport=httpx.MockTransport(ollama_handler) if ollama_handler else None,
        external_transport=httpx.MockTransport(external_handler) if external_handler else None,
    )
    return db, secrets, manager


def test_is_local_host_and_normalize_provider_base_url() -> None:
    assert normalize_provider_base_url("") == ""
    assert normalize_provider_base_url("   ") == ""

    # Explicit schemes are preserved verbatim (with trailing slash trimmed).
    assert normalize_provider_base_url("http://127.0.0.1:1234/v1/") == "http://127.0.0.1:1234/v1"
    assert normalize_provider_base_url("https://localhost:8443/v1/") == "https://localhost:8443/v1"
    assert normalize_provider_base_url("http://my-server.internal:8080/v1") == (
        "http://my-server.internal:8080/v1"
    )

    # Missing scheme defaults to http:// for local hosts and https:// for remote hosts.
    assert normalize_provider_base_url("127.0.0.1:1234/v1") == "http://127.0.0.1:1234/v1"
    assert normalize_provider_base_url("localhost:8080/v1/") == "http://localhost:8080/v1"
    assert normalize_provider_base_url("[::1]:8000/v1") == "http://[::1]:8000/v1"
    assert normalize_provider_base_url("0.0.0.0:1337/v1") == "http://0.0.0.0:1337/v1"
    assert normalize_provider_base_url("devbox.local:8080/v1") == "http://devbox.local:8080/v1"
    assert normalize_provider_base_url("openrouter.ai/api/v1/") == "https://openrouter.ai/api/v1"

    assert _is_local_host("127.0.0.1:1234/v1") is True
    assert _is_local_host("http://[::1]:8000/v1") is True
    assert _is_local_host("http://localhost:8080/v1") is True
    assert _is_local_host("https://api.openai.com/v1") is False


def test_keyless_local_openai_compatible_chat_omits_auth_header(tmp_path: Path) -> None:
    seen_headers: list[dict[str, str]] = []
    seen_urls: list[str] = []

    def external_handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        seen_headers.append({k.lower(): v for k, v in request.headers.items()})
        return httpx.Response(
            200,
            json={
                "model": "qwen2.5-coder-7b-instruct",
                "choices": [{"message": {"role": "assistant", "content": "Ready from LM Studio."}}],
            },
        )

    with _make_client(tmp_path, external_handler=external_handler) as client:
        patch_resp = client.patch(
            "/api/llm/settings",
            json={
                "provider_mode": "external",
                "external_provider_label": "LM Studio",
                "external_base_url": "http://127.0.0.1:1234/v1",
                "external_model_name": "qwen2.5-coder-7b-instruct",
                "clear_api_key": True,
            },
        )
        assert patch_resp.status_code == 200
        status = patch_resp.json()
        assert status["external_is_local"] is True
        assert status["has_api_key"] is False

        chat_resp = client.post("/api/chat/send", json={"message": "hello"})
        assert chat_resp.status_code == 200
        assert chat_resp.json()["assistant_message"]["content"] == "Ready from LM Studio."
        assert seen_urls == ["http://127.0.0.1:1234/v1/chat/completions"]
        assert "authorization" not in seen_headers[0]


def test_remote_openai_compatible_chat_still_requires_api_key(tmp_path: Path) -> None:
    db, _secrets, manager = _make_manager(tmp_path)
    db.update_llm_settings(
        {
            "provider_mode": "external",
            "external_provider_label": "OpenRouter",
            "external_base_url": "https://openrouter.ai/api/v1",
            "external_model_name": "openai/gpt-4o-mini",
        }
    )

    with pytest.raises(
        LLMConfigError,
        match="External LLM configuration requires base_url, model_name, and an API key",
    ):
        import asyncio

        asyncio.run(manager.chat("hello", caller="ui"))

    with _make_client(tmp_path) as client:
        client.patch(
            "/api/llm/settings",
            json={
                "provider_mode": "external",
                "external_base_url": "https://openrouter.ai/api/v1",
                "external_model_name": "openai/gpt-4o-mini",
                "clear_api_key": True,
            },
        )
        chat_resp = client.post("/api/chat/send", json={"message": "hello"})
        assert chat_resp.status_code == 400
        assert chat_resp.json()["error_code"] == "LLM_CONFIG_ERROR"


def test_llm_models_discovery_ollama_and_keyless_local_openai(tmp_path: Path) -> None:
    seen_ext_headers: list[dict[str, str]] = []

    def ollama_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/tags"
        return httpx.Response(
            200,
            json={
                "models": [
                    {"name": "qwen3:4b"},
                    {"name": "desknit-worker:latest"},
                    {"name": "qwen3:4b"},
                ]
            },
        )

    def external_handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "http://127.0.0.1:1234/v1/models"
        seen_ext_headers.append({k.lower(): v for k, v in request.headers.items()})
        return httpx.Response(
            200,
            json={
                "data": [
                    {"id": "llama-3.2-3b-instruct"},
                    {"id": "deepseek-r1-distill-qwen-7b"},
                    {"id": "llama-3.2-3b-instruct"},
                ]
            },
        )

    with _make_client(
        tmp_path,
        ollama_handler=ollama_handler,
        external_handler=external_handler,
    ) as client:
        ollama_resp = client.post(
            "/api/llm/models",
            json={"provider_mode": "ollama", "base_url": "127.0.0.1:11434"},
        )
        assert ollama_resp.status_code == 200
        assert ollama_resp.json() == {
            "provider_mode": "ollama",
            "base_url": "http://127.0.0.1:11434",
            "models": ["desknit-worker:latest", "qwen3:4b"],
        }

        ext_resp = client.post(
            "/api/llm/models",
            json={"provider_mode": "external", "base_url": "127.0.0.1:1234/v1"},
        )
        assert ext_resp.status_code == 200
        assert ext_resp.json() == {
            "provider_mode": "external",
            "base_url": "http://127.0.0.1:1234/v1",
            "models": ["deepseek-r1-distill-qwen-7b", "llama-3.2-3b-instruct"],
        }
        assert "authorization" not in seen_ext_headers[0]


def test_setup_status_returns_all_installed_ollama_models(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def ollama_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/tags"
        return httpx.Response(
            200,
            json={
                "models": [
                    {"name": "qwen3:8b"},
                    {"name": "llama3.2:1b"},
                    {"name": "desknit-worker:latest"},
                ]
            },
        )

    real_async_client = httpx.AsyncClient
    mock_transport = httpx.MockTransport(ollama_handler)

    def _patched_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs.setdefault("transport", mock_transport)
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr("backend.api.routes_network.httpx.AsyncClient", _patched_client)

    with _make_client(tmp_path) as client:
        resp = client.get("/api/setup/status")
        assert resp.status_code == 200
        data = resp.json()
        assert data["ollama_reachable"] is True
        assert data["desknit_worker_ready"] is True
        assert data["ollama_models"] == [
            "desknit-worker:latest",
            "llama3.2:1b",
            "qwen3:8b",
        ]
        assert "current_ollama_model" in data
