"""Verification tests for Phase 5 packaging, manual launchers, and documentation."""

from __future__ import annotations

import configparser
import importlib
import os
import re
import stat
import subprocess
import tomllib
import xml.etree.ElementTree as ET
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_pyproject_version_and_entrypoints() -> None:
    pyproject_path = REPO_ROOT / "pyproject.toml"
    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))

    assert data["project"]["name"] == "desknit"
    assert data["project"]["version"] == "1.0.0"
    scripts = data["project"]["scripts"]
    assert scripts["desknit"] == "backend.main:main"
    assert scripts["desknit-mcp"] == "backend.mcp_server:main"

    for target in scripts.values():
        module_name, attr_name = target.split(":", 1)
        module = importlib.import_module(module_name)
        assert callable(getattr(module, attr_name))


def test_packaging_svg_is_valid() -> None:
    svg_path = REPO_ROOT / "packaging" / "desknit.svg"
    assert svg_path.is_file()
    tree = ET.parse(svg_path)
    root = tree.getroot()
    assert root.tag.endswith("svg")
    assert root.attrib.get("width") == "64"
    assert root.attrib.get("height") == "64"


def test_packaging_desktop_template_is_manual_only() -> None:
    desktop_path = REPO_ROOT / "packaging" / "desknit.desktop"
    assert desktop_path.is_file()
    content = desktop_path.read_text(encoding="utf-8")

    parser = configparser.ConfigParser(interpolation=None)
    parser.read_string(content)
    assert parser.has_section("Desktop Entry")

    entry = parser["Desktop Entry"]
    assert entry["Type"] == "Application"
    assert entry["Name"] == "Desknit"
    assert entry["X-GNOME-Autostart-enabled"] == "false"
    assert "__DESKNIT_EXEC__" in entry["Exec"]
    assert "__DESKNIT_DIR__" in entry["Path"]
    assert "__DESKNIT_ICON__" in entry["Icon"]

    assert "/.config/autostart" not in content
    assert "/etc/xdg/autostart" not in content


def test_install_ubuntu_sh_safety_and_flags(tmp_path: Path) -> None:
    script_path = REPO_ROOT / "scripts" / "install_ubuntu.sh"
    assert script_path.is_file()

    mode = script_path.stat().st_mode
    assert mode & stat.S_IXUSR, "scripts/install_ubuntu.sh must be executable"

    syntax = subprocess.run(
        ["bash", "-n", str(script_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert syntax.returncode == 0, syntax.stderr

    help_res = subprocess.run(
        [str(script_path), "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert help_res.returncode == 0
    assert "Usage:" in help_res.stdout

    fake_home = tmp_path / "home"
    fake_home.mkdir()
    env = os.environ.copy()
    env["HOME"] = str(fake_home)
    check_res = subprocess.run(
        [str(script_path), "--check"],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert check_res.returncode == 0, check_res.stderr
    assert not (fake_home / ".local" / "share" / "applications").exists()
    assert not (fake_home / ".config" / "autostart").exists()

    script_text = script_path.read_text(encoding="utf-8")
    assert ".config/autostart" not in script_text
    assert "/etc/xdg/autostart" not in script_text

    # Ensure sudo only ever appears in printed guidance text/heredoc, never as an executed command.
    in_heredoc = False
    for line in script_text.splitlines():
        stripped = line.strip()
        if "cat <<'EOF'" in stripped:
            in_heredoc = True
            continue
        if in_heredoc:
            if stripped == "EOF":
                in_heredoc = False
            continue
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("echo "):
            continue
        assert re.search(r"\bsudo\b", stripped) is None, f"Unexpected sudo usage: {line}"


def test_install_windows_ps1_no_autostart() -> None:
    script_path = REPO_ROOT / "scripts" / "install_windows.ps1"
    assert script_path.is_file()
    content = script_path.read_text(encoding="utf-8")

    code_only = re.sub(r"<#.*?#>", "", content, flags=re.DOTALL)
    code_only = "\n".join(
        line for line in code_only.splitlines() if not line.lstrip().startswith("#")
    )
    assert "Startup" not in code_only
    assert r"CurrentVersion\Run" not in code_only
    assert "-Check" in content or "[switch]$Check" in content
    assert "[switch]$CreateShortcut" in content


def test_docs_exist_and_cover_key_sections() -> None:
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    contributing = (REPO_ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
    roadmap = REPO_ROOT / "ROADMAP_V2.md"

    assert roadmap.is_file()
    assert "Desknit V2" in roadmap.read_text(encoding="utf-8")

    for needle in ("install_ubuntu.sh", "install_windows.ps1", "actions.yaml", "cloudflared",
                   "mcp_server", "ROADMAP_V2.md", "desknit-root-helper"):
        assert needle in readme, f"README.md missing reference to {needle}"

    for needle in ("pytest", "ruff", "node --check", "pathlib.Path", "innerHTML"):
        assert needle in contributing, f"CONTRIBUTING.md missing reference to {needle}"
