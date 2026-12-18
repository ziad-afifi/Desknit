# Tether

Tether is a lightweight local control center and ops worker for **Ubuntu** and **Windows** desktops.

## Phase 1: Foundation & Cockpit Core

This repository currently implements **Phase 1**:
- Jira-style grouped sections and quick actions backed by SQLite (WAL mode)
- Async process lifecycle management (`Run` / `Off` / one-shot tasks) with live log streaming
- Cross-platform OS adapter layer (`backend/os_adapters/`) for Linux and Windows
- Low-RAM architecture using native webviews via `pywebview` (WebKitGTK on Ubuntu, WebView2 on Windows) — no Electron, no heavy SPA build step

## Ubuntu Setup

```bash
sudo apt install python3-gi gir1.2-webkit2-4.1
uv venv --python /usr/bin/python3 --system-site-packages .venv
uv pip install -e ".[dev]"
```

> **Troubleshooting (Wayland / NVIDIA):** Tether automatically sets `WEBKIT_DISABLE_DMABUF_RENDERER=1` on Linux to prevent blank WebKitGTK windows. If your driver still renders a blank window, launch with:
>
> ```bash
> WEBKIT_DISABLE_COMPOSITING_MODE=1 .venv/bin/python -m backend.main
> ```

## Windows Setup

```powershell
uv venv .venv
uv pip install -e ".[dev]"
```

## Launch

```bash
.venv/bin/python -m backend.main
```

## Tests & Lint

```bash
.venv/bin/pytest -q
.venv/bin/ruff check .
```

## License

MIT — see [LICENSE](LICENSE).
