# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller --onedir build specification for Desknit (Ubuntu & Windows)."""

from __future__ import annotations

from pathlib import Path

# Resolve repo root from SPECPATH so builds work regardless of the caller's cwd.
REPO_ROOT = Path(SPECPATH).resolve().parents[1]
ENTRYPOINT = str(REPO_ROOT / "backend" / "main.py")

# Bundle static UI assets and the app icon using the same relative layout expected at runtime.
DATAS = [
    (str(REPO_ROOT / "frontend"), "frontend"),
    (str(REPO_ROOT / "packaging" / "desknit.svg"), "packaging"),
]

# Dynamic imports loaded by Uvicorn, MCP, QRCode, PyWebView, YAML, and psutil are not
# always discovered by PyInstaller's static import graph analysis.
HIDDEN_IMPORTS = [
    "uvicorn.logging",
    "uvicorn.loops.auto",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.lifespan.on",
    "mcp.server.mcpserver",
    "qrcode.image.svg",
    "webview",
    "yaml",
    "psutil",
]

a = Analysis(
    [ENTRYPOINT],
    pathex=[str(REPO_ROOT)],
    binaries=[],
    datas=DATAS,
    hiddenimports=HIDDEN_IMPORTS,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
)

pyz = PYZ(a.pure)

# Keep console=False on both platforms so double-clicking on Windows never flashes a CMD
# window; stdout/stderr remain accessible when invoked from a terminal or with --headless.
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,  # Required for --onedir (faster startup, fewer AV false positives).
    name="desknit",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,  # UPX packing increases Windows antivirus false positives.
    console=False,  # Avoid flashing a CMD window on Windows; CLI output still works when launched from terminal.
)

# Assemble the --onedir layout under dist/desknit/ (desknit on Linux, desknit.exe on Windows).
coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=False,
    name="desknit",
)
