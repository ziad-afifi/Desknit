"""Zero-setup helpers for external tunnel CLIs (cloudflared download & Tailscale status/login)."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx

from backend.config import get_bin_dir

CLOUDFLARED_RELEASES_BASE = "https://github.com/cloudflare/cloudflared/releases/latest/download"
CLOUDFLARED_TOKEN_SECRET_KEY = "cloudflared_tunnel_token"
TAILSCALE_INSTALL_URL = "https://tailscale.com/download"

_CLOUDFLARED_ASSETS: dict[tuple[str, str], str] = {
    ("linux", "amd64"): "cloudflared-linux-amd64",
    ("linux", "arm64"): "cloudflared-linux-arm64",
    ("windows", "amd64"): "cloudflared-windows-amd64.exe",
    ("windows", "arm64"): "cloudflared-windows-arm64.exe",
}
_TAILSCALE_LOGIN_URL_RE = re.compile(r"https://login\.tailscale\.com/\S+")
_TAILSCALE_STATUS_TIMEOUT_SEC = 5.0
_DOWNLOAD_TIMEOUT_SEC = 120.0
_DOWNLOAD_CHUNK_SIZE = 64 * 1024


def cloudflared_asset_name(
    platform_name: str | None = None,
    machine: str | None = None,
) -> str:
    """Map an OS platform and CPU architecture to the official cloudflared release asset name."""
    raw_platform = (platform_name if platform_name is not None else sys.platform).strip().lower()
    raw_machine = (machine if machine is not None else platform.machine()).strip().lower()

    if raw_platform in {"linux", "linux2"}:
        os_key = "linux"
    elif raw_platform in {"win32", "windows"}:
        os_key = "windows"
    else:
        raise ValueError(f"Unsupported platform for cloudflared download: {raw_platform!r}")

    if raw_machine in {"x86_64", "amd64"}:
        arch_key = "amd64"
    elif raw_machine in {"aarch64", "arm64"}:
        arch_key = "arm64"
    else:
        raise ValueError(f"Unsupported architecture for cloudflared download: {raw_machine!r}")

    return _CLOUDFLARED_ASSETS[(os_key, arch_key)]


def _managed_cloudflared_filename() -> str:
    return "cloudflared.exe" if sys.platform == "win32" else "cloudflared"


def find_cloudflared(
    *,
    which_fn: Callable[[str], str | None] = shutil.which,
    bin_dir: Path | None = None,
) -> str | None:
    """Locate cloudflared on PATH first, then inside Desknit's managed bin directory."""
    on_path = which_fn("cloudflared")
    if on_path:
        return on_path

    candidate_dir = Path(bin_dir) if bin_dir is not None else get_bin_dir()
    candidate = candidate_dir / _managed_cloudflared_filename()
    if candidate.is_file():
        return str(candidate)
    return None


async def download_cloudflared(
    *,
    bin_dir: Path | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    expected_sha256: str | None = None,
) -> dict[str, Any]:
    """Download the official cloudflared binary atomically into Desknit's bin directory."""
    asset_name = cloudflared_asset_name()
    url = f"{CLOUDFLARED_RELEASES_BASE}/{asset_name}"

    target_dir = Path(bin_dir) if bin_dir is not None else get_bin_dir()
    target_dir.mkdir(parents=True, exist_ok=True)
    dest = target_dir / _managed_cloudflared_filename()

    # Stage inside target_dir so os.replace stays atomic on the same filesystem.
    fd, tmp_name = tempfile.mkstemp(dir=target_dir, prefix=".cloudflared.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    hasher = hashlib.sha256()
    total_bytes = 0

    try:
        with os.fdopen(fd, "wb") as handle:
            async with httpx.AsyncClient(
                follow_redirects=True,
                timeout=_DOWNLOAD_TIMEOUT_SEC,
                transport=transport,
            ) as client:
                async with client.stream("GET", url) as response:
                    response.raise_for_status()
                    async for chunk in response.aiter_bytes(chunk_size=_DOWNLOAD_CHUNK_SIZE):
                        if not chunk:
                            continue
                        handle.write(chunk)
                        hasher.update(chunk)
                        total_bytes += len(chunk)
            handle.flush()
            os.fsync(handle.fileno())

        digest = hasher.hexdigest()
        if expected_sha256 is not None:
            normalized_expected = expected_sha256.strip().lower()
            if digest.lower() != normalized_expected:
                raise ValueError("SHA-256 checksum mismatch")

        if os.name == "posix":
            os.chmod(tmp_path, 0o755)
        os.replace(tmp_path, dest)
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise

    return {
        "installed": True,
        "path": str(dest),
        "sha256": digest,
        "bytes": total_bytes,
    }


async def _default_status_runner(argv: list[str]) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout_bytes, stderr_bytes = await asyncio.wait_for(
            proc.communicate(),
            timeout=_TAILSCALE_STATUS_TIMEOUT_SEC,
        )
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError, OSError):
            proc.kill()
        with contextlib.suppress(Exception):
            await proc.wait()
        raise
    return (
        proc.returncode if proc.returncode is not None else -1,
        stdout_bytes.decode("utf-8", errors="replace"),
        stderr_bytes.decode("utf-8", errors="replace"),
    )


def _unpack_runner_result(result: Any) -> tuple[int, str, str]:
    if isinstance(result, tuple) and len(result) == 3:
        rc, out, err = result
        out_str = out.decode("utf-8", errors="replace") if isinstance(out, bytes) else str(out)
        err_str = err.decode("utf-8", errors="replace") if isinstance(err, bytes) else str(err)
        return int(rc), out_str, err_str
    rc = int(getattr(result, "returncode", -1))
    out = getattr(result, "stdout", "") or ""
    err = getattr(result, "stderr", "") or ""
    out_str = out.decode("utf-8", errors="replace") if isinstance(out, bytes) else str(out)
    err_str = err.decode("utf-8", errors="replace") if isinstance(err, bytes) else str(err)
    return rc, out_str, err_str


async def get_tailscale_status(
    *,
    which_fn: Callable[[str], str | None] = shutil.which,
    runner: Callable[[list[str]], Awaitable[Any] | Any] | None = None,
) -> dict[str, Any]:
    """Query `tailscale status --json` safely without failing when Tailscale is absent/offline."""
    binary = which_fn("tailscale")
    if not binary:
        return {
            "installed": False,
            "logged_in": False,
            "backend_state": "not_installed",
            "dns_name": None,
            "install_url": TAILSCALE_INSTALL_URL,
        }

    try:
        if runner is not None:
            raw_res = runner([binary, "status", "--json"])
            if asyncio.iscoroutine(raw_res) or hasattr(raw_res, "__await__"):
                raw_res = await raw_res
            _rc, stdout, _stderr = _unpack_runner_result(raw_res)
        else:
            _rc, stdout, _stderr = await _default_status_runner([binary, "status", "--json"])

        payload = json.loads(stdout)
        if not isinstance(payload, dict):
            raise ValueError("Unexpected tailscale status JSON")
        backend_state = str(payload.get("BackendState") or "unknown")
        self_info = payload.get("Self")
        dns_name: str | None = None
        if isinstance(self_info, dict):
            raw_dns = self_info.get("DNSName")
            if isinstance(raw_dns, str) and raw_dns.strip():
                dns_name = raw_dns.strip()
        return {
            "installed": True,
            "logged_in": backend_state == "Running",
            "backend_state": backend_state,
            "dns_name": dns_name,
            "install_url": TAILSCALE_INSTALL_URL,
        }
    except Exception:
        return {
            "installed": True,
            "logged_in": False,
            "backend_state": "error",
            "dns_name": None,
            "install_url": TAILSCALE_INSTALL_URL,
        }


async def _default_login_process_launcher(argv: list[str]) -> asyncio.subprocess.Process:
    kwargs: dict[str, Any] = {
        "stdout": asyncio.subprocess.PIPE,
        "stderr": asyncio.subprocess.PIPE,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200)
    else:
        kwargs["start_new_session"] = True
    return await asyncio.create_subprocess_exec(*argv, **kwargs)


async def _terminate_subprocess(proc: Any) -> None:
    if getattr(proc, "returncode", None) is not None:
        return
    with contextlib.suppress(ProcessLookupError, OSError, Exception):
        proc.terminate()
    wait_fn = getattr(proc, "wait", None)
    if wait_fn is None:
        return
    try:
        await asyncio.wait_for(wait_fn(), timeout=2.0)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError, OSError, Exception):
            proc.kill()
        with contextlib.suppress(Exception):
            await wait_fn()


async def start_tailscale_login(
    *,
    which_fn: Callable[[str], str | None] = shutil.which,
    process_launcher: Callable[[list[str]], Awaitable[Any]] | None = None,
    wait_timeout: float = 6.0,
) -> dict[str, Any]:
    """Run `tailscale up` briefly to capture a browser login URL without leaking a subprocess."""
    binary = which_fn("tailscale")
    if not binary:
        return {
            "login_url": None,
            "message": f"tailscale is not installed. Install it from {TAILSCALE_INSTALL_URL}",
        }

    launcher = process_launcher or _default_login_process_launcher
    try:
        proc = await launcher([binary, "up"])
    except Exception as exc:
        return {"login_url": None, "message": f"Failed to run tailscale up: {exc}"}

    found_url: str | None = None
    url_event = asyncio.Event()
    lines: list[str] = []

    async def _scan(stream: Any) -> None:
        nonlocal found_url
        if stream is None:
            return
        try:
            while True:
                line_bytes = await stream.readline()
                if not line_bytes:
                    break
                line = line_bytes.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                lines.append(line)
                if found_url is None:
                    match = _TAILSCALE_LOGIN_URL_RE.search(line)
                    if match:
                        found_url = match.group(0)
                        url_event.set()
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

    tasks = [
        asyncio.create_task(_scan(getattr(proc, "stdout", None))),
        asyncio.create_task(_scan(getattr(proc, "stderr", None))),
    ]

    try:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.1, wait_timeout)
        while loop.time() < deadline:
            if url_event.is_set():
                break
            if getattr(proc, "returncode", None) is not None:
                break
            await asyncio.sleep(0.05)
    finally:
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        # Terminate cleanly so waiting for browser auth never leaks an orphaned `tailscale up`.
        await _terminate_subprocess(proc)

    if found_url:
        return {
            "login_url": found_url,
            "message": "Open the login URL in your browser to connect Tailscale.",
        }
    if lines:
        return {"login_url": None, "message": lines[-1]}
    return {
        "login_url": None,
        "message": "Tailscale did not return a login URL. It may already be connected.",
    }
