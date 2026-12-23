# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller --onedir build specification for Desknit (Ubuntu & Windows)."""

from __future__ import annotations

from pathlib import Path
import sys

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
    "webview.platforms",
    "yaml",
    "psutil",
]

# PyWebView loads platform backends dynamically; bundle only the Python bindings on each OS.
if sys.platform.startswith("linux"):
    HIDDEN_IMPORTS += [
        "webview.platforms.gtk",
        "gi",
        "gi._gi",
        "gi._gi_cairo",
        "gi.repository.Gtk",
        "gi.repository.Gdk",
        "gi.repository.GLib",
        "gi.repository.GObject",
        "gi.repository.WebKit2",
        "cairo",
    ]
elif sys.platform == "win32":
    HIDDEN_IMPORTS += [
        "webview.platforms.edgechromium",
        "webview.platforms.winforms",
        "clr",
        "pythonnet",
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

# On Linux, exclude host GTK/WebKit/GLib/X11/Wayland shared libs and GI typelibs from the
# bundle so the installed .deb uses the host OS libraries declared in Depends:. Bundling
# Ubuntu 24.04's copies bloats the .deb by ~150 MB and causes WebKitWebProcess ABI mismatches
# on newer releases such as Ubuntu 26.04. Python extension modules (_gi*.so, _cairo*.so,
# libpython*.so) are preserved because these prefixes only match Linux SONAME libraries.
if sys.platform.startswith("linux"):
    _LINUX_HOST_LIB_PREFIXES = (
        "libgtk-",
        "libgdk-",
        "libgdk_pixbuf",
        "libwebkit2gtk",
        "libjavascriptcoregtk",
        "libglib-",
        "libgobject-",
        "libgio-",
        "libgmodule-",
        "libgthread-",
        "libgirepository-",
        "libcairo",
        "libpango",
        "libharfbuzz",
        "libfontconfig",
        "libfreetype",
        "libpixman",
        "libatk",
        "libepoxy",
        "libwayland",
        "libX11",
        "libXext",
        "libXrender",
        "libxcb",
        "libxkb",
        "libsoup",
        "libnghttp2",
        "libgst",
        "libdrm",
        "libgbm",
        "libEGL",
        "libGL",
        "libstdc++",
        "libgcc_s",
        "libffi",
    )
    _LINUX_HOST_DATA_PREFIXES = (
        "gi_typelibs/",
        "share/glib-2.0/",
        "share/gtk-3.0/",
        "share/icons/",
        "share/themes/",
        "share/mime/",
    )
    a.binaries = [
        entry
        for entry in a.binaries
        if not Path(entry[0]).name.startswith(_LINUX_HOST_LIB_PREFIXES)
    ]
    a.datas = [
        entry
        for entry in a.datas
        if not entry[0].replace("\\", "/").startswith(_LINUX_HOST_DATA_PREFIXES)
    ]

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
