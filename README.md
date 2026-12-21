# Desknit

**Desknit** is a lightweight local control center, micro-LLM ops worker, and dual-protocol agent channel for **Ubuntu** and **Windows** desktops.

Designed for **8 GB RAM** laptops and modest workstations:
- **No Electron** — uses native OS webviews via `pywebview` (WebKitGTK on Ubuntu, Edge WebView2 on Windows)
- **No heavy SPA build step** — plain HTML5, CSS, and Vanilla ES modules with zero external CDN or npm dependencies
- **Manual launch only** — Desknit never installs boot autostart entries on Ubuntu or Windows

---

## Features (v1.0)

### 1. Cockpit & Quick Actions
- **Jira-style grouped sections** backed by SQLite (WAL mode) with schema migrations
- **Hybrid Sequential Chains** to run multi-step commands and nested actions in order
- **Live ANSI log pane** with per-action tabs, filtering, auto-scroll, and streaming stdout/stderr
- **Repo auto-detector** to scan a local project directory and propose ready-to-run actions
- **`actions.yaml` import/export** for portable, shareable action definitions across machines

### 2. Provider-Agnostic Ops Worker
- **Mode A — Local Ollama (`desknit-worker`)** with explicit `OFF` / `IDLE` / `ACTIVE` lifecycle states and optional `Auto-Wake`
- **Mode B — External OpenAI-compatible API** for offloading inference to a remote or hosted provider
- **5-pin persistent memory** for keeping concise ops context attached to your local chat worker

### 3. 2-Layer Tool Safety & 3-Tier `sudo` Model
- **Layer 1 (direct safe tools)** and **Layer 2 (Pending Approvals Queue)** — `delete_path` and `propose_shell_command` never execute directly; every proposed command waits for explicit UI approval
- **Tier 1:** Docker management without `sudo` (user in `docker` group)
- **Tier 2:** Scoped `scripts/desknit-root-helper` with a strict 4-action allowlist (`read-sensors`, `docker-status`, `apt-check-updates`, `restart-docker`) and `shell=False`
- **Tier 3:** Interactive OS elevation (`pkexec` on Ubuntu, PowerShell `Start-Process -Verb RunAs` on Windows) only after explicit UI approval
- **`+ Save to Quick Actions`** promotes executed commands directly from chat into your cockpit

### 4. Dual-Protocol Agent Channel & Optional Remote Access
- **MCP Server (`backend/mcp_server.py`)** supporting both:
  - Standalone **`stdio`** transport (`desknit-mcp`)
  - Embedded **Streamable HTTP** endpoint at `/mcp` (loopback-only)
- **REST API** under `/api/v1/agent/*` and `/api/v1/llm/complete`
- **Activity Audit Log** recording tool calls, callers, scopes, and outcomes
- **Opt-in LAN Access** with PBKDF2-verified pairing PIN and **offline QR code**
- **Opt-in Isolated Remote Tunnel** via `cloudflared` (default) or `tailscale` (optional) on isolated port **`7741`**

---

## Quick Start

### Ubuntu

```bash
./scripts/install_ubuntu.sh
.venv/bin/desknit
```

To inspect prerequisites without modifying any files:

```bash
./scripts/install_ubuntu.sh --check
```

The installer checks Python 3.11+ and `python3-gi` / `WebKit2` 4.1, creates `.venv` with `--system-site-packages`, installs Desknit in editable mode, and adds a **manual-launch-only** entry to `~/.local/share/applications/desknit.desktop`. It never runs `sudo` and never writes to autostart directories.

### Windows

```powershell
.\scripts\install_windows.ps1
.venv\Scripts\desknit.exe
```

To inspect prerequisites without modifying any files:

```powershell
.\scripts\install_windows.ps1 -Check
```

Pass `-CreateShortcut` to add a manual shortcut on your Desktop (`Desktop\Desknit.lnk`). Desknit never modifies the Windows Startup folder or registry Run keys.

---

## MCP Client Configuration

### Standalone `stdio` (e.g. Antigravity / MCP clients)

```json
{
  "mcpServers": {
    "desknit": {
      "command": "/path/to/Desknit/.venv/bin/desknit-mcp",
      "env": {
        "DESKNIT_URL": "http://127.0.0.1:7740"
      }
    }
  }
}
```

### Streamable HTTP (`/mcp`, local loopback only)

Point your MCP client at `http://127.0.0.1:7740/mcp` with the local token from Desknit's **Agent & Net** dialog:

```http
X-Desknit-Token: <local-api-token>
```

---

## Security & Privacy Guarantees

- **Loopback default:** Main backend binds strictly to `127.0.0.1`
- **Secret storage:** Tokens and keys live in `~/.config/desknit/secrets.json` (with automatic one-time migration from legacy `~/.config/tether/`) using restrictive `0o600` file permissions
- **LAN auth:** Opt-in LAN access uses PBKDF2-derived authentication and never exposes `/mcp`
- **Isolated remote tunnel:** Optional `cloudflared` / `tailscale` tunnel binds to isolated port `7741` with restricted `remote` scope (no `fs_task`)
- **Atomic approvals:** Pending commands transition atomically `PENDING -> APPROVED -> EXECUTED|FAILED` to prevent double execution
- **Zero autostart:** No boot services, cron jobs, autostart desktop files, Startup shortcuts, or registry Run entries

---

## Troubleshooting

- **Blank WebKitGTK window (Wayland / NVIDIA):** Desknit sets `WEBKIT_DISABLE_DMABUF_RENDERER=1` on Linux by default. If your driver still renders a blank window, launch with:
  ```bash
  WEBKIT_DISABLE_COMPOSITING_MODE=1 .venv/bin/desknit
  ```
- **Ollama not responding (Mode A):** Confirm the Ollama service is running and create the worker model:
  ```bash
  ollama create desknit-worker -f ollama/Modelfile.desknit-worker
  ```
- **Headless mode (API + MCP only):**
  ```bash
  .venv/bin/desknit --headless
  ```

---

## Tests & Lint

```bash
.venv/bin/pytest -q
.venv/bin/ruff check .
node --check frontend/js/*.js
bash -n scripts/install_ubuntu.sh
```

## Roadmap

See [ROADMAP_V2.md](ROADMAP_V2.md) for post-V1 plans.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md).

## License

MIT — see [LICENSE](LICENSE).
