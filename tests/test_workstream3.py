"""Workstream 3 verification tests for beginner docs and onboarding tour guardrails."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOUR_JS = ROOT / "frontend" / "js" / "tour.js"
TOUR_CSS = ROOT / "frontend" / "css" / "tour.css"
INDEX_HTML = ROOT / "frontend" / "index.html"
README_MD = ROOT / "README.md"
INSTALL_MD = ROOT / "docs" / "INSTALL.md"
TUNNELS_MD = ROOT / "docs" / "TUNNELS_AND_AGENTS.md"

_REQUIRED_TOUR_ATTRS = (
    'data-tour="sections"',
    'data-tour="import-repo"',
    'data-tour="logs"',
    'data-tour="llm-controls"',
    'data-tour="settings"',
)
_FORBIDDEN_TOUR_JS_PATTERNS = (
    "innerHTML",
    "outerHTML",
    "insertAdjacentHTML",
    "window.alert",
    "window.confirm",
    "window.prompt",
)
_EXTERNAL_URL_RE = re.compile(r"https?://", re.IGNORECASE)
_TOUR_BUDGET_BYTES = 6144


def test_tour_assets_exist_and_stay_under_budget() -> None:
    """Tour JS and CSS must exist and remain strictly under 6 KiB combined."""
    assert TOUR_JS.is_file(), f"Missing {TOUR_JS}"
    assert TOUR_CSS.is_file(), f"Missing {TOUR_CSS}"
    combined_size = TOUR_JS.stat().st_size + TOUR_CSS.stat().st_size
    assert combined_size < _TOUR_BUDGET_BYTES, (
        f"tour.js + tour.css size {combined_size} exceeds budget {_TOUR_BUDGET_BYTES}"
    )


def test_index_html_has_required_tour_hooks() -> None:
    """index.html must expose all 5 data-tour hooks and the replay button."""
    html = INDEX_HTML.read_text(encoding="utf-8")
    for attr in _REQUIRED_TOUR_ATTRS:
        assert attr in html, f"Missing required tour hook {attr} in frontend/index.html"
    assert 'id="btn-replay-tour"' in html or "btn-replay-tour" in html


def test_tour_js_is_safe_and_offline() -> None:
    """tour.js must avoid unsafe DOM APIs, native dialogs, and external URLs."""
    source = TOUR_JS.read_text(encoding="utf-8")
    for forbidden in _FORBIDDEN_TOUR_JS_PATTERNS:
        assert forbidden not in source, f"Forbidden pattern {forbidden!r} found in tour.js"
    assert not _EXTERNAL_URL_RE.search(source), "tour.js must not reference http(s) URLs"


def test_workstream3_docs_exist_with_required_links_and_guides() -> None:
    """README, INSTALL, and TUNNELS_AND_AGENTS docs must cover key assets and guides."""
    for doc_path in (README_MD, INSTALL_MD, TUNNELS_MD):
        assert doc_path.is_file(), f"Missing documentation file {doc_path}"

    readme = README_MD.read_text(encoding="utf-8")
    install = INSTALL_MD.read_text(encoding="utf-8")
    tunnels = TUNNELS_MD.read_text(encoding="utf-8")
    combined = "\n".join((readme, install, tunnels))

    for token in (
        "Desknit-Setup-Windows.exe",
        "desknit-ubuntu-amd64.deb",
        "SHA256SUMS.txt",
        "SmartScreen",
        "Get-FileHash",
        "X-Desknit-Token",
        "cloudflared",
        "tailscale",
        "ROADMAP_V2.md",
    ):
        assert token in combined, f"Expected {token!r} in Workstream 3 documentation"

    assert "docs/INSTALL.md" in readme
    assert "docs/TUNNELS_AND_AGENTS.md" in readme
    assert "SmartScreen" in install
    assert "Get-FileHash" in install
    assert "X-Desknit-Token" in tunnels
    assert "cloudflared" in tunnels
    assert "tailscale" in tunnels
