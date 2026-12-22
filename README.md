# Desknit

**Desknit** is a lightweight local control center, resource-safe micro-LLM ops worker, and dual-protocol agent channel for **Ubuntu** and **Windows** — engineered for 8 GB RAM laptops with zero Electron bloat and zero boot autostart.

---

## Direct Download

Download the latest stable release directly from GitHub:

| Platform | Asset | Link |
|---|---|---|
| **Windows (64-bit)** | Installer (`.exe`) | [Desknit-Setup-Windows.exe](https://github.com/ziad-afifi/Desknit/releases/latest/download/Desknit-Setup-Windows.exe) |
| **Ubuntu (amd64)** | Package (`.deb`) | [desknit-ubuntu-amd64.deb](https://github.com/ziad-afifi/Desknit/releases/latest/download/desknit-ubuntu-amd64.deb) |
| **Verification** | SHA-256 Checksums | [SHA256SUMS.txt](https://github.com/ziad-afifi/Desknit/releases/latest/download/SHA256SUMS.txt) |
| **All Releases** | Release notes & assets | [GitHub Releases](https://github.com/ziad-afifi/Desknit/releases/latest) |

> **Web landing page:** Prefer a browser overview? Visit the project homepage or follow [docs/INSTALL.md](docs/INSTALL.md) for step-by-step verification (including Windows SmartScreen guidance).

---

## What Desknit Gives You

- **Cockpit & Quick Actions** — Jira-style grouped sections, **Hybrid Sequential Chains**, live ANSI log tabs, **Repo Auto-Detector** (scans a project folder and proposes ready-to-run actions), and portable **`actions.yaml`** import/export.
- **Provider-Agnostic Micro-LLM Ops Worker** — **Mode A** local Ollama (`desknit-worker`) with explicit `OFF` / `IDLE` / `ACTIVE` lifecycle and `Auto-Wake` so idle RAM stays free, plus **Mode B** external OpenAI-compatible API support and **5-pin persistent memory**.
- **2-Layer Tool Safety & 3-Tier Safe `sudo`** — Layer-1 safe read/control tools run directly; Layer-2 `delete_path` and `propose_shell_command` wait in the **Approval Queue** (atomic `PENDING -> APPROVED -> EXECUTED|FAILED`). Tier-1 runs Docker without `sudo`, Tier-2 uses the 4-action allowlisted `desknit-root-helper` (`shell=False`), and Tier-3 invokes `pkexec` / Windows UAC only after explicit UI approval.
- **Dual-Protocol Agent Channel** — Embedded **MCP** (`stdio` via `python -m backend.mcp_server` & Streamable HTTP `/mcp`), REST API (`/api/v1/*` + `/api/v1/llm/complete`), **LAN access with offline QR pairing**, and opt-in **zero-setup Cloudflare Quick Tunnel** or **Tailscale Funnel** on isolated port `7741`.

---

## 2-Minute Quick Start

### Option A: Standalone Installer (Recommended)

**Ubuntu:**
```bash
curl -LO https://github.com/ziad-afifi/Desknit/releases/latest/download/desknit-ubuntu-amd64.deb
sudo apt install ./desknit-ubuntu-amd64.deb
desknit
```

**Windows:**
Download and run [Desknit-Setup-Windows.exe](https://github.com/ziad-afifi/Desknit/releases/latest/download/Desknit-Setup-Windows.exe) — if Windows SmartScreen appears, click **More info** → **Run anyway**.

See [docs/INSTALL.md](docs/INSTALL.md) for SHA-256 verification, SmartScreen details, optional Docker/`sudo` setup, and Wayland/NVIDIA troubleshooting.

### Option B: Run From Source

**Ubuntu:**
```bash
./scripts/install_ubuntu.sh
.venv/bin/desknit
```

**Windows:**
```powershell
.\scripts\install_windows.ps1
.venv\Scripts\desknit.exe
```

Both scripts are non-destructive and never install boot autostart entries. Pass `--check` (Ubuntu) or `-Check` (Windows) to inspect prerequisites without modifying files.

---

## Security Model Summary

- **Loopback-only default:** Main server binds strictly to `127.0.0.1` (`7740`).
- **Restricted secret storage:** Tokens and API keys live in `~/.config/desknit/secrets.json` (`0o600` permissions on Linux) with automatic one-time migration from legacy `~/.config/tether/`.
- **PBKDF2 LAN auth:** Opt-in LAN access pairs phones/tablets using a single-use 5-minute QR code, PBKDF2-derived credentials, and a 5-attempts/minute rate limit. `/mcp` is never exposed on LAN.
- **Isolated remote tunnel (port `7741`):** Optional `cloudflared` / `tailscale` tunnels expose only `/api/health` and remote-token-gated `/api/v1/*` routes — Desktop UI, approvals, settings, and filesystem tools are physically unreachable.
- **Zero boot autostart:** Desknit never creates systemd user services, cron jobs, `~/.config/autostart/` entries, Windows Startup shortcuts, or registry Run keys.

---

## Documentation & Roadmap

- [docs/INSTALL.md](docs/INSTALL.md) — Step-by-step installation, SmartScreen guide, SHA-256 verification, and troubleshooting
- [docs/TUNNELS_AND_AGENTS.md](docs/TUNNELS_AND_AGENTS.md) — REST API, MCP setup (`stdio` & HTTP), LAN QR pairing, and Cloudflare/Tailscale tunnels
- [CONTRIBUTING.md](CONTRIBUTING.md) — Development setup, safety rules, and verification gates
- [ROADMAP_V2.md](ROADMAP_V2.md) — Planned V2 features (*Orphan & Port Sweep* and *Live Agent Radar*)

## License

MIT — see [LICENSE](LICENSE).
