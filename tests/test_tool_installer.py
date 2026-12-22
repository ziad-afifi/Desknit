"""Offline unit and API tests for tool_installer, TunnelManager named tokens, and setup routes."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import stat
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend import main
from backend.api import routes_network
from backend.db import Database
from backend.secrets_store import SecretsStore
from backend.tool_installer import (
    CLOUDFLARED_TOKEN_SECRET_KEY,
    cloudflared_asset_name,
    download_cloudflared,
    find_cloudflared,
    get_tailscale_status,
    start_tailscale_login,
)
from backend.tunnel_manager import TunnelManager


class _FakeStream:
    def __init__(self, lines: list[bytes]) -> None:
        self._lines = list(lines)

    async def readline(self) -> bytes:
        if self._lines:
            return self._lines.pop(0)
        await asyncio.sleep(0.2)
        return b""


class _FakeProcess:
    def __init__(
        self,
        *,
        stdout_lines: list[bytes] | None = None,
        stderr_lines: list[bytes] | None = None,
        returncode: int | None = None,
    ) -> None:
        self.stdout = _FakeStream(stdout_lines or [])
        self.stderr = _FakeStream(stderr_lines or [])
        self.returncode = returncode
        self.terminated = False
        self.killed = False

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = -15

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9

    async def wait(self) -> int:
        if self.returncode is None:
            self.returncode = 0
        return self.returncode


class _FakeServer:
    def __init__(self, *_args: Any, **_kwargs: Any) -> None:
        self.started = True
        self.should_exit = False

    async def serve(self) -> None:
        while not self.should_exit:
            await asyncio.sleep(0.02)


class _FakeOSAdapter:
    async def kill_process_tree(self, proc: Any) -> None:
        proc.terminate()
        await proc.wait()


def test_cloudflared_asset_name_mapping_and_errors() -> None:
    assert cloudflared_asset_name("linux", "x86_64") == "cloudflared-linux-amd64"
    assert cloudflared_asset_name("linux", "amd64") == "cloudflared-linux-amd64"
    assert cloudflared_asset_name("linux", "aarch64") == "cloudflared-linux-arm64"
    assert cloudflared_asset_name("linux", "arm64") == "cloudflared-linux-arm64"
    assert cloudflared_asset_name("win32", "AMD64") == "cloudflared-windows-amd64.exe"
    assert cloudflared_asset_name("windows", "x86_64") == "cloudflared-windows-amd64.exe"
    assert cloudflared_asset_name("win32", "arm64") == "cloudflared-windows-arm64.exe"
    assert cloudflared_asset_name("win32", "aarch64") == "cloudflared-windows-arm64.exe"

    with pytest.raises(ValueError, match="Unsupported platform"):
        cloudflared_asset_name("freebsd", "amd64")

    with pytest.raises(ValueError, match="Unsupported architecture"):
        cloudflared_asset_name("linux", "mips")


def test_download_cloudflared_atomic_and_checksum_verification(tmp_path: Path) -> None:
    payload = b"#!/bin/sh\necho fake cloudflared\n"
    good_sha = hashlib.sha256(payload).hexdigest()

    def _handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "github.com"
        return httpx.Response(200, content=payload)

    transport = httpx.MockTransport(_handler)
    bin_dir = tmp_path / "bin"

    result = asyncio.run(
        download_cloudflared(
            bin_dir=bin_dir,
            transport=transport,
            expected_sha256=good_sha,
        )
    )
    assert result["installed"] is True
    assert result["sha256"] == good_sha
    assert result["bytes"] == len(payload)
    dest = Path(result["path"])
    assert dest.read_bytes() == payload
    if os.name == "posix":
        mode = stat.S_IMODE(dest.stat().st_mode)
        assert mode & stat.S_IXUSR

    bad_dir = tmp_path / "bad_bin"
    with pytest.raises(ValueError, match="SHA-256 checksum mismatch"):
        asyncio.run(
            download_cloudflared(
                bin_dir=bad_dir,
                transport=transport,
                expected_sha256="0" * 64,
            )
        )
    assert not list(bad_dir.glob("*"))


def test_find_cloudflared_prefers_path_then_managed_bin_dir(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True)
    binary = bin_dir / ("cloudflared.exe" if os.name == "nt" else "cloudflared")
    binary.write_bytes(b"fake")

    assert find_cloudflared(which_fn=lambda _n: "/usr/bin/cloudflared", bin_dir=bin_dir) == (
        "/usr/bin/cloudflared"
    )
    assert find_cloudflared(which_fn=lambda _n: None, bin_dir=bin_dir) == str(binary)
    assert find_cloudflared(which_fn=lambda _n: None, bin_dir=tmp_path / "empty") is None


def test_tailscale_status_and_login_helpers() -> None:
    missing = asyncio.run(get_tailscale_status(which_fn=lambda _n: None))
    assert missing["installed"] is False
    assert missing["logged_in"] is False
    assert missing["backend_state"] == "not_installed"

    async def _running_runner(_argv: list[str]) -> tuple[int, str, str]:
        return (
            0,
            json.dumps({"BackendState": "Running", "Self": {"DNSName": "box.tailnet.ts.net."}}),
            "",
        )

    running = asyncio.run(
        get_tailscale_status(which_fn=lambda _n: "/usr/bin/tailscale", runner=_running_runner)
    )
    assert running["installed"] is True
    assert running["logged_in"] is True
    assert running["dns_name"] == "box.tailnet.ts.net."

    async def _broken_runner(_argv: list[str]) -> tuple[int, str, str]:
        return (1, "not json", "error")

    broken = asyncio.run(
        get_tailscale_status(which_fn=lambda _n: "/usr/bin/tailscale", runner=_broken_runner)
    )
    assert broken["installed"] is True
    assert broken["logged_in"] is False

    launched_procs: list[_FakeProcess] = []

    async def _launcher(argv: list[str]) -> _FakeProcess:
        assert argv == ["/usr/bin/tailscale", "up"]
        proc = _FakeProcess(
            stderr_lines=[b"To authenticate, visit:\n", b"https://login.tailscale.com/a/deadbeef\n"]
        )
        launched_procs.append(proc)
        return proc

    login = asyncio.run(
        start_tailscale_login(
            which_fn=lambda _n: "/usr/bin/tailscale",
            process_launcher=_launcher,
            wait_timeout=1.0,
        )
    )
    assert login["login_url"] == "https://login.tailscale.com/a/deadbeef"
    assert len(launched_procs) == 1
    assert launched_procs[0].terminated is True


def test_tunnel_manager_managed_binary_and_redacted_named_token(tmp_path: Path) -> None:
    db = Database(tmp_path / "desknit.db")
    db.init_db()
    secrets_store = SecretsStore(tmp_path / "secrets.json")
    secret_token = "cf-super-secret-token-value-123456"
    secrets_store.set_secret(CLOUDFLARED_TOKEN_SECRET_KEY, secret_token)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    binary = bin_dir / ("cloudflared.exe" if os.name == "nt" else "cloudflared")
    binary.write_bytes(b"fake")

    seen_argv: list[list[str]] = []

    async def _launcher(argv: list[str]) -> _FakeProcess:
        seen_argv.append(argv)
        proc = _FakeProcess(
            stderr_lines=[f"failed with token {secret_token}\n".encode()],
            returncode=None,
        )

        # Match real subprocess ordering: stderr is readable before exit code is observed.
        async def _exit_after_read() -> bytes:
            if proc.stderr._lines:
                line = proc.stderr._lines.pop(0)
                proc.returncode = 1
                return line
            return b""

        proc.stderr.readline = _exit_after_read  # type: ignore[method-assign]
        return proc

    app = FastAPI()
    app.state.db = db
    app.state.secrets_store = secrets_store

    tm = TunnelManager(
        app,
        db,
        _FakeOSAdapter(),  # type: ignore[arg-type]
        which_fn=lambda _n: None,
        process_launcher=_launcher,
        server_factory=_FakeServer,
        url_wait_timeout=0.3,
        secrets_store=secrets_store,
        bin_dir=bin_dir,
    )

    status = tm.get_status()
    assert status["cloudflared_installed"] is True
    assert status["cloudflared_path"] == str(binary)
    assert status["has_named_token"] is True
    assert status["named_token_masked"] is not None
    assert secret_token not in json.dumps(status)

    with pytest.raises(RuntimeError) as exc_info:
        asyncio.run(tm.start(provider="cloudflared", use_named_token=True))

    assert seen_argv == [[str(binary), "tunnel", "--no-autoupdate", "run", "--token", secret_token]]
    assert secret_token not in str(exc_info.value)
    assert "[REDACTED]" in str(exc_info.value)
    assert secret_token not in json.dumps(tm.get_status())


def test_network_tool_and_setup_api_routes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = main.create_app(
        db_path=tmp_path / "desknit.db",
        secrets_path=tmp_path / "secrets.json",
    )

    async def _fake_download(**_kwargs: Any) -> dict[str, Any]:
        return {
            "installed": True,
            "path": str(tmp_path / "bin" / "cloudflared"),
            "sha256": "abc123",
            "bytes": 42,
        }

    async def _fake_ts_status(**_kwargs: Any) -> dict[str, Any]:
        return {
            "installed": True,
            "logged_in": False,
            "backend_state": "NeedsLogin",
            "dns_name": None,
            "install_url": "https://tailscale.com/download",
        }

    async def _fake_ts_up(**_kwargs: Any) -> dict[str, Any]:
        return {
            "login_url": "https://login.tailscale.com/a/test123",
            "message": "Open URL",
        }

    monkeypatch.setattr(routes_network, "download_cloudflared", _fake_download)
    monkeypatch.setattr(routes_network, "get_tailscale_status", _fake_ts_status)
    monkeypatch.setattr(routes_network, "start_tailscale_login", _fake_ts_up)

    # Mock Ollama /api/tags probe cleanly without hitting the real network.
    orig_async_client = httpx.AsyncClient

    def _mock_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        def _handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/tags":
                return httpx.Response(200, json={"models": [{"name": "desknit-worker:latest"}]})
            return httpx.Response(404)

        kwargs["transport"] = httpx.MockTransport(_handler)
        return orig_async_client(*args, **kwargs)

    monkeypatch.setattr(routes_network.httpx, "AsyncClient", _mock_client)

    with TestClient(app) as client:
        install_res = client.post("/api/network/tunnel/install-cloudflared")
        assert install_res.status_code == 200
        assert install_res.json()["install"]["installed"] is True

        raw_token = "cf-api-route-secret-token-999999"
        tok_res = client.put("/api/network/tunnel/token", json={"token": raw_token})
        assert tok_res.status_code == 200
        assert tok_res.json()["tunnel"]["has_named_token"] is True
        assert raw_token not in tok_res.text

        clear_res = client.put("/api/network/tunnel/token", json={"clear": True})
        assert clear_res.status_code == 200
        assert clear_res.json()["tunnel"]["has_named_token"] is False

        ts_status = client.get("/api/network/tunnel/tailscale-status")
        assert ts_status.status_code == 200
        assert ts_status.json()["backend_state"] == "NeedsLogin"

        ts_up = client.post("/api/network/tunnel/tailscale-up")
        assert ts_up.status_code == 200
        assert ts_up.json()["login_url"] == "https://login.tailscale.com/a/test123"

        setup_res = client.get("/api/setup/status")
        assert setup_res.status_code == 200
        setup_body = setup_res.json()
        assert setup_body["ollama_reachable"] is True
        assert setup_body["desknit_worker_ready"] is True
        assert setup_body["has_external_api_key"] is False
        assert setup_body["ui"]["onboarding_completed"] is False

        skip_res = client.post("/api/setup/skip-llm")
        assert skip_res.status_code == 200
        assert skip_res.json()["ok"] is True
        assert skip_res.json()["ui"]["onboarding_completed"] is True
