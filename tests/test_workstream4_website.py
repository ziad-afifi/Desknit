"""Static and local-HTTP verification tests for Workstream 4 (`website/`)."""

from __future__ import annotations

import functools
import http.client
import http.server
import json
import re
import shutil
import subprocess
import threading
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
WEBSITE_DIR = REPO_ROOT / "website"

REQUIRED_FILES = (
    "index.html",
    "styles.css",
    "app.js",
    "vercel.json",
    "assets/favicon.svg",
    "assets/preview-lite.svg",
    "assets/preview-enhanced.svg",
    "assets/README.md",
)

EXPECTED_RELEASE_URLS = (
    "https://github.com/ziad-afifi/Desknit/releases/latest/download/Desknit-Setup-Windows.exe",
    "https://github.com/ziad-afifi/Desknit/releases/latest/download/desknit-ubuntu-amd64.deb",
    "https://github.com/ziad-afifi/Desknit/releases/latest/download/SHA256SUMS.txt",
    "https://github.com/ziad-afifi/Desknit",
    "https://github.com/ziad-afifi/Desknit/releases/latest",
    "https://github.com/ziad-afifi/Desknit/actions/workflows/release.yml",
)

OPTIONAL_DROPIN_PNGS = {
    "./assets/preview-lite.png": "assets/preview-lite.svg",
    "./assets/preview-enhanced.png": "assets/preview-enhanced.svg",
    "./assets/og-card.png": None,
}

FORBIDDEN_JS_PATTERNS = (
    "innerHTML",
    "outerHTML",
    "insertAdjacentHTML",
    "window.alert",
    "window.confirm",
    "window.prompt",
)


def test_required_website_files_exist() -> None:
    missing = [rel for rel in REQUIRED_FILES if not (WEBSITE_DIR / rel).is_file()]
    assert not missing, f"Missing required website files: {missing}"


def test_vercel_json_security_headers() -> None:
    config = json.loads((WEBSITE_DIR / "vercel.json").read_text(encoding="utf-8"))
    rules = config.get("headers")
    assert isinstance(rules, list) and rules, "vercel.json must define headers"

    header_map: dict[str, str] = {}
    for rule in rules:
        for entry in rule.get("headers", []):
            header_map[entry["key"]] = entry["value"]

    assert header_map.get("X-Content-Type-Options") == "nosniff"
    assert header_map.get("X-Frame-Options") == "DENY"
    assert header_map.get("Referrer-Policy") == "strict-origin-when-cross-origin"
    assert header_map.get("Permissions-Policy") == "camera=(), microphone=(), geolocation=()"


def test_index_html_content_and_no_external_cdns() -> None:
    html = (WEBSITE_DIR / "index.html").read_text(encoding="utf-8")

    # Exact GitHub Release URLs
    for url in EXPECTED_RELEASE_URLS:
        assert url in html, f"Expected URL missing from index.html: {url}"

    # Required metadata & UI elements
    assert "Desknit — Lightweight Local Control Center" in html
    assert 'id="theme-toggle"' in html
    assert 'id="cta-windows"' in html
    assert 'id="cta-linux"' in html
    assert "Lite UI (Low RAM)" in html
    assert "Enhanced UI" in html

    # All 4 Quick Start tabs
    for tab_id in ("panel-windows", "panel-ubuntu", "panel-source", "panel-optional"):
        assert f'id="{tab_id}"' in html

    # Windows SmartScreen & SHA-256 guidance
    assert "More info" in html
    assert "Run anyway" in html
    assert "Get-FileHash .\\Desknit-Setup-Windows.exe -Algorithm SHA256" in html
    assert "sha256sum -c SHA256SUMS.txt --ignore-missing" in html
    assert "X-Desknit-Token" in html

    # Zero external CDN scripts or stylesheets
    assert not re.search(r'<script[^>]+src=["\']https?://', html, re.IGNORECASE)
    assert not re.search(
        r'<link[^>]+rel=["\']stylesheet["\'][^>]+href=["\']https?://',
        html,
        re.IGNORECASE,
    )


def test_app_js_safety_and_syntax() -> None:
    js_path = WEBSITE_DIR / "app.js"
    js = js_path.read_text(encoding="utf-8")

    for forbidden in FORBIDDEN_JS_PATTERNS:
        assert forbidden not in js, f"Forbidden pattern found in app.js: {forbidden}"

    assert "URLSearchParams" in js
    assert '.get("os")' in js
    assert "desknit_site_theme" in js

    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    result = subprocess.run([node, "--check", str(js_path)], capture_output=True, text=True)
    assert result.returncode == 0, f"node --check failed: {result.stderr}"


def test_relative_assets_exist_and_serve_over_http() -> None:
    html = (WEBSITE_DIR / "index.html").read_text(encoding="utf-8")
    refs = sorted(set(re.findall(r'(?:href|src|content)="(\./[^"]+)"', html)))
    assert "./styles.css" in refs
    assert "./app.js" in refs
    assert "./assets/favicon.svg" in refs

    for ref in refs:
        if ref in OPTIONAL_DROPIN_PNGS:
            fallback = OPTIONAL_DROPIN_PNGS[ref]
            if fallback is not None:
                assert (WEBSITE_DIR / fallback).is_file(), f"Missing fallback for {ref}: {fallback}"
            continue
        target = WEBSITE_DIR / ref.removeprefix("./")
        assert target.is_file(), f"Referenced asset does not exist: {ref}"

    # Local static HTTP smoke check
    class QuietHandler(http.server.SimpleHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    handler = functools.partial(QuietHandler, directory=str(WEBSITE_DIR))
    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            for path in (
                "/",
                "/styles.css",
                "/app.js",
                "/assets/favicon.svg",
                "/assets/preview-lite.svg",
                "/assets/preview-enhanced.svg",
            ):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    conn.request("GET", path)
                    resp = conn.getresponse()
                    body = resp.read()
                    assert resp.status == 200, f"Unexpected status {resp.status} for {path}"
                    assert len(body) > 0, f"Empty body for {path}"
                finally:
                    conn.close()
        finally:
            server.shutdown()
