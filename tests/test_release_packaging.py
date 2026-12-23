"""Static and dry-run verification tests for Desknit release packaging artifacts."""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
SPEC_PATH = REPO_ROOT / "packaging" / "pyinstaller" / "desknit.spec"
DEB_SCRIPT_PATH = REPO_ROOT / "packaging" / "ubuntu" / "build_deb.sh"
INNO_SCRIPT_PATH = REPO_ROOT / "packaging" / "windows" / "desknit.iss"
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "release.yml"


def test_release_workflow_structure_and_assets() -> None:
    """Release workflow parses as YAML, gates builds on tests, and publishes exact filenames."""
    assert WORKFLOW_PATH.is_file(), f"Missing workflow file: {WORKFLOW_PATH}"
    raw_text = WORKFLOW_PATH.read_text(encoding="utf-8")
    data = yaml.safe_load(raw_text)

    assert isinstance(data, dict)
    # PyYAML parses the bare `on:` key as boolean True under YAML 1.1 rules.
    triggers = data.get("on", data.get(True))
    assert isinstance(triggers, dict)
    assert "v*" in triggers["push"]["tags"]
    assert "workflow_dispatch" in triggers
    assert data.get("permissions", {}).get("contents") == "write"

    jobs = data["jobs"]
    assert {"test", "build-ubuntu", "build-windows", "release"}.issubset(jobs.keys())

    # Ensure tests and lint run inside the test job before either platform builds.
    test_steps = " ".join(step.get("run", "") for step in jobs["test"]["steps"])
    assert "pytest" in test_steps
    assert "ruff" in test_steps

    assert jobs["build-ubuntu"]["needs"] == "test"
    assert jobs["build-windows"]["needs"] == "test"
    assert set(jobs["release"]["needs"]) == {"build-ubuntu", "build-windows"}
    assert jobs["release"].get("if") == "startsWith(github.ref, 'refs/tags/v')"

    for expected_asset in (
        "desknit-ubuntu-amd64.deb",
        "Desknit-Setup-Windows.exe",
        "SHA256SUMS.txt",
    ):
        assert expected_asset in raw_text

    ubuntu_steps = " ".join(step.get("run", "") for step in jobs["build-ubuntu"]["steps"])
    assert "--system-site-packages" in ubuntu_steps
    assert "dist/desknit/_internal/gi" in ubuntu_steps
    assert all(
        step.get("uses") != "actions/setup-python@v5"
        for step in jobs["build-ubuntu"]["steps"]
    )


def test_pyinstaller_spec_valid_onedir_and_bundles_frontend() -> None:
    """PyInstaller spec compiles cleanly as Python, uses COLLECT (--onedir), and bundles assets."""
    assert SPEC_PATH.is_file(), f"Missing PyInstaller spec: {SPEC_PATH}"
    source = SPEC_PATH.read_text(encoding="utf-8")
    compile(source, str(SPEC_PATH), "exec")

    assert "COLLECT(" in source
    assert "exclude_binaries=True" in source
    assert "frontend" in source
    assert "desknit.svg" in source
    assert "backend" in source and "main.py" in source
    assert "SPECPATH" in source
    assert "webview.platforms.gtk" in source
    assert "gi.repository.WebKit2" in source
    assert "webview.platforms.edgechromium" in source
    assert "libwebkit2gtk" in source


def test_ubuntu_build_deb_script_checks() -> None:
    """Ubuntu .deb builder is executable, valid bash, supports --help, and avoids autostart."""
    assert DEB_SCRIPT_PATH.is_file(), f"Missing deb builder: {DEB_SCRIPT_PATH}"
    mode = os.stat(DEB_SCRIPT_PATH).st_mode
    assert mode & stat.S_IXUSR, "build_deb.sh must be executable"

    syntax = subprocess.run(
        ["bash", "-n", str(DEB_SCRIPT_PATH)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert syntax.returncode == 0, syntax.stderr

    help_run = subprocess.run(
        [str(DEB_SCRIPT_PATH), "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert help_run.returncode == 0, help_run.stderr
    assert "--dist-dir" in help_run.stdout
    assert "--version" in help_run.stdout
    assert "--out" in help_run.stdout

    content = DEB_SCRIPT_PATH.read_text(encoding="utf-8")
    assert "libgirepository-1.0-1" in content
    assert "python3-gi-cairo" in content
    assert "gir1.2-webkit2-4.1 | gir1.2-webkit2-4.0" in content
    assert "desknit-ubuntu-amd64.deb" in content
    assert "dpkg-deb --build --root-owner-group" in content
    # Ensure no non-comment line writes to any autostart directory.
    for line in content.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            continue
        assert "/etc/xdg/autostart" not in stripped
        assert ".config/autostart" not in stripped


def test_windows_inno_setup_script_checks() -> None:
    """Windows Inno Setup script outputs exact filename and never registers startup hooks."""
    assert INNO_SCRIPT_PATH.is_file(), f"Missing Inno Setup script: {INNO_SCRIPT_PATH}"
    content = INNO_SCRIPT_PATH.read_text(encoding="utf-8")

    assert "OutputBaseFilename=Desknit-Setup-Windows" in content
    assert r"..\..\dist\desknit\*" in content
    assert "#ifndef MyAppVersion" in content
    assert "PrivilegesRequired=lowest" in content

    lowered = content.lower()
    assert "userstartup" not in lowered
    assert "commonstartup" not in lowered
    assert r"currentversion\run" not in lowered
