# Tunnels, LAN Pairing & AI Agents

Desknit exposes a local, token-authenticated control surface so AI coding agents, phones on your Wi-Fi, and opt-in remote agents can interact with your machine safely without exposing full desktop privileges.

---

## 1. Local REST API & Cheap LLM Proxy

All `/api/v1/*` requests require a token in the `X-Desknit-Token` header (copy your **local** or **remote** token from **Agent & Net** in the Desknit UI):

```http
X-Desknit-Token: <your-token>
```

> **Backward compatibility:** The legacy `X-Tether-Token` header alias is still accepted for older scripts, but new integrations should always use `X-Desknit-Token`.

### Quick Health Check
```bash
curl -sS -H "X-Desknit-Token: $DESKNIT_TOKEN" \
  http://127.0.0.1:7740/api/v1/agent/health
```

### Cheap Local LLM Proxy (`POST /api/v1/llm/complete`)
Delegate summaries, log triage, or commit drafts to your configured Desknit worker (**Mode A** local Ollama or **Mode B** external OpenAI-compatible API). Requests respect the worker's `OFF` / `IDLE` / `Auto-Wake` policy so idle RAM is not wasted:

```bash
curl -sS -X POST http://127.0.0.1:7740/api/v1/llm/complete \
  -H "Content-Type: application/json" \
  -H "X-Desknit-Token: $DESKNIT_TOKEN" \
  -d '{"prompt": "Summarize why pytest exited with code 2 in 3 bullets."}'
```

### Remote RBAC Boundary

| Capability | Local Token (`dsk_loc_*`) | Remote Token (`dsk_rem_*`) |
|---|---|---|
| `GET /api/v1/agent/health` | Allowed | Allowed |
| List, run, stop quick actions & read logs | Allowed | Allowed |
| `POST /api/v1/llm/complete` | Allowed | Allowed |
| Queue `propose_shell_command` & poll approval | Allowed | Allowed |
| Filesystem tools (`fs_read`, `fs_write`, `fs_list`, `fs_create`) | Allowed (sandboxed) | **Denied** |
| `delete_path` & `run_root_helper` | Allowed (queued / scoped) | **Denied** |
| Approve / reject pending commands | Desktop UI only | **Denied** |
| Settings, token rotation, network & action CRUD | Desktop UI only | **Denied** |

---

## 2. MCP Server (Antigravity, Claude Code, Cursor, etc.)

Desknit ships a built-in MCP server supporting both **`stdio`** and **Streamable HTTP**.

### Option A: `stdio` Transport (Recommended for Local IDEs & CLI Agents)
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

Alternatively, launch the module directly with Python:

```json
{
  "mcpServers": {
    "desknit": {
      "command": "/path/to/Desknit/.venv/bin/python",
      "args": ["-m", "backend.mcp_server"],
      "env": {
        "DESKNIT_URL": "http://127.0.0.1:7740"
      }
    }
  }
}
```

### Option B: Streamable HTTP (`/mcp`, Loopback Only)
```json
{
  "mcpServers": {
    "desknit": {
      "url": "http://127.0.0.1:7740/mcp",
      "headers": {
        "X-Desknit-Token": "<local-api-token>"
      }
    }
  }
}
```

### Available MCP Tools (8)

| Tool | Purpose |
|---|---|
| `list_sections_and_actions` | List configured sections, quick actions, and live statuses |
| `run_action` | Start a configured quick action by numeric ID |
| `stop_action` | Stop a running quick action by numeric ID |
| `get_action_logs` | Fetch recent stdout/stderr lines for a quick action |
| `get_system_health` | Return CPU, memory, disk, and temperature metrics |
| `fs_task` | Sandboxed filesystem task (`list_dir`, `create_dir`, `read_file`, `write_file`) — **local token only** |
| `propose_shell_command` | Queue a Layer-2 approval request — **never executes directly** |
| `local_llm_complete` | Call the configured LLM worker respecting `OFF` / `IDLE` / `Auto-Wake` |

---

## 3. LAN Access & Offline QR Pairing

Use LAN mode to monitor logs, trigger actions, and approve queued commands from a phone or tablet on the same Wi-Fi network:

1. Open **Agent & Net → LAN Access** in Desknit and enable LAN access.
2. Scan the generated **offline QR code** from your phone/tablet (single-use code, expires in **5 minutes**).
3. Authentication uses PBKDF2-derived credentials with a **5 attempts/minute** login rate limit.
4. To revoke access immediately, remove active sessions from **Agent & Net → LAN Access** (or disable LAN mode).

The `/mcp` endpoint is never served over LAN listeners.

---

## 4. Opt-in Remote Tunnel (Isolated Port `7741`)

Remote tunnels let cloud or off-network agents reach your `/api/v1/*` endpoints without exposing your desktop UI.

### Cloudflare Quick Tunnel (Default — Zero Account Required)
- Click **Start Tunnel** in **Agent & Net → Remote Tunnel**.
- If `cloudflared` is not already on your `PATH`, Desknit offers a **1-click automatic download** of the official binary (~35 MB) into:
  - **Linux:** `~/.local/share/desknit/bin/cloudflared`
  - **Windows:** `%LOCALAPPDATA%\desknit\bin\cloudflared.exe`
- **Optional Named Persistent Tunnel:** If you want a stable custom hostname, paste a Cloudflare Named Tunnel Token in **Agent & Net**. Desknit stores it exclusively in `secrets.json` (never in SQLite or logs) and redacts it from process output.

### Tailscale Funnel (Optional)
- Desknit detects installed `tailscale` binaries and displays status + a one-click `tailscale up` login URL helper when signed out.
- On Ubuntu, you can grant your user non-root control once:
  ```bash
  sudo tailscale set --operator=$USER
  ```
- Desknit then runs `tailscale funnel 7741` pointing strictly at the isolated listener.

### Physical Security Isolation
Every remote tunnel (`cloudflared` or `tailscale`) forwards traffic **only** to `127.0.0.1:7741`. That minimal listener mounts only:
- `GET /api/health`
- Remote-token-gated `/api/v1/*` agent routes

Your **Desktop UI**, **Approve / Reject endpoints**, **Settings**, **Token management**, **`/mcp`**, and **Filesystem tools (`fs_task`)** are **physically unreachable** from port `7741`.
