# Project Specification: Tether
**Local Control Center, Micro-LLM Ops Worker & Agent Channel for Ubuntu Desktop**

## 1. Goal & Target Environment
Build **Tether**, a lightweight Ubuntu desktop application that combines:
1. A **Control Cockpit** (Jira-style scrollable grouped sections) to start/stop Docker containers, frontend, backend, tests, previews, and test-data seeders, with live terminal logs and real-time status monitoring.
2. A **Local Micro-LLM Ops Worker** (powered by Ollama, 1.5B–3B model) with a compact chat drawer, pinned memory, strict tool calling, and zero autonomous execution.
3. A **Dual-Protocol Agent Channel** (MCP + REST/WebSocket) allowing both **local agents** (e.g., Antigravity) and **remote/cloud agents** (via opt-in secure tunnel) to trigger safe device tasks, read logs/status, or borrow the local LLM for lightweight completions instead of paid APIs.

### Strict Hardware Constraints
- **OS:** Ubuntu Desktop (Linux)
- **CPU:** Intel Core i7-1065G7
- **RAM:** 8GB DDR4 (CRITICAL bottleneck — app footprint MUST stay under ~120MB RAM excluding the LLM)
- **GPU:** NVIDIA MX330 2GB VRAM
- **Boot policy:** MUST NOT auto-start with Ubuntu. Launches manually via desktop app/command.

---

## 2. Locked Tech Stack
- **Backend & Orchestrator:** Python 3.11+, FastAPI, Uvicorn, Pydantic v2, `psutil`, `docker` (Python SDK) or subprocess CLI wrapper.
- **Desktop Window:** `pywebview` (using native Ubuntu WebKitGTK — NO Electron).
- **Frontend UI:** Lightweight HTML5 + Tailwind CSS (local bundled or single-file build) + Alpine.js (or vanilla ES modules) + xterm.js (optional, or clean ANSI-to-HTML streaming log viewer). Zero heavy SPA bloat.
- **Database / Config:** SQLite (`tether.db`) for sections, actions, chat history, pinned messages, audit logs, and approval queue + YAML import/export (`actions.yaml`) for easy editing.
- **Local LLM Engine:** Ollama HTTP API (`http://127.0.0.1:11434`), using a custom Modelfile (`tether-worker`) based on `qwen2.5-coder:3b` (fallback `qwen2.5:1.5b`) with `num_ctx: 3072`, `temperature: 0.15`, and `keep_alive: "3m"`.
- **Agent Protocols:**
  - Official Python `mcp` SDK (Model Context Protocol server exposed over stdio & Streamable HTTP/SSE).
  - Local REST + WebSocket API bound strictly to `127.0.0.1:7740`.
- **Command Knowledge:** Local offline `tldr-pages` cache (`~/.local/share/tether/tldr` or `tldr` CLI) exposed as a read-only lookup tool.

---

## 3. Core Architecture & Requirements

### 3.1 LLM Lifecycle (Resource-Aware State Machine)
The LLM must support 3 explicit states visible in the top bar:
- **`OFF`**: Ollama model unloaded and Tether refuses LLM requests (returns HTTP `503 LLM_DISABLED`). Neither UI nor external agents can wake it.
- **`IDLE` (Standby)**: Model unloaded from RAM/VRAM (`0 MB` model footprint) via Ollama `keep_alive: "3m"` after inactivity; Tether daemon remains awake (~60-90MB RAM).
- **`ACTIVE`**: Model loaded and ready.

Controls required in UI top bar:
- **Master LLM Toggle (`Start` / `Off`)**
- **Manual `Wake` button** (loads model immediately from `IDLE` -> `ACTIVE`)
- **`Auto-Wake for Agents` toggle (`ON` / `OFF`)**: When `ON` and state is `IDLE`, an incoming message from UI or an Agent automatically wakes the model, completes the task, and lets Ollama unload it again after the idle timeout. When `OFF`, agents get a `503 LLM_SLEEPING` error until the user clicks `Wake`.

### 3.2 Jira-Style Grouped Quick Actions (Scrollable Dashboard)
- Single scrollable workspace organized into **Collapsible Sections** (analogous to Jira Epics/Features, e.g., *"Docker Stack"*, *"Project Alpha"*, *"Test & Seed Data"*, *"System Utilities"*).
- **Section-level controls:** Collapse/Expand, **Run All**, **Stop All**, Add Action, Edit/Delete Section, Reorder.
- **Action item schema:**
  - `id`, `section_id`, `name`, `category` (`container | frontend | backend | tests | preview | seeder | custom`)
  - `start_cmd`, `stop_cmd` (optional for one-shot tasks like seeders/tests), `cwd` (working directory), `env_vars` (optional)
  - `status_cmd` (optional health check) or tracked PID/Docker container name
  - `is_one_shot` (boolean: e.g., Seed Data or Tests run and exit, rather than staying alive)
- **Live Status States per Action:** `STOPPED`, `STARTING`, `RUNNING`, `SUCCESS` (for one-shot), `ERROR`.
- **Every `Run` has a matching `Off`** (graceful `SIGTERM` to process group, then `SIGKILL` fallback after 5s, or `docker stop`).
- **Dynamic Promotion:** Whenever the LLM runs a new container or command via Chat, render a **`+ Save to Quick Actions`** button directly under that message to save it into any chosen Section with pre-filled `start_cmd` and `stop_cmd`.

### 3.3 Live Logs & System Telemetry
- **Terminal-like Log Pane:** Streams real-time `stdout` and `stderr` via WebSocket for any selected Action, with ANSI color rendering, auto-scroll toggle, search/filter, clear button, and tabs for currently active processes.
- **System Telemetry Strip:** Live CPU %, RAM used/total (highlight warning above 85%), and Laptop Temperature (via `psutil.sensors_temperatures()` / `lm-sensors`).

### 3.4 Compact Chat UI & Pinned Memory (Max 5)
- Collapsible side/bottom chat panel connected to `tether-worker`.
- **Context Window Strategy (Low RAM):**
  - Every LLM call constructs messages in this exact order:
    1. `System Prompt` (strict instructions + tool definitions + "never act autonomously")
    2. `Pinned Messages` (up to **5 max** toggled by the user via a Pin icon on any message; persisted in SQLite per session/globally; UI enforces max 5 limit with counter `Pinned: X/5`)
    3. `Rolling Short Buffer` (last 4–6 unpinned messages only)
- Supports quick natural tasks like: *"Go to Home partition and create folder weekend_plans"*, *"Check laptop temperature right now"*, *"Start container postgres-dev"*, *"Create a quick seed script for user profiles"*.

### 3.5 Hybrid 2-Layer Tooling (No Fine-Tuning Required)
Never allow the 3B model to execute raw shell commands silently. Implement two strict layers:

**Layer 1 — Safe Typed Tools (Auto-executable within allowed workspace paths):**
- `list_dir(path)`, `create_dir(path)`, `read_file(path)`, `write_file(path, content)` (restricted to user-configured allowed root directories, e.g., `$HOME`, never `/etc`, `/usr`, `/boot`).
- `get_system_health()` (CPU, RAM, disk, laptop temperatures).
- `list_sections_and_actions()`, `run_action(action_id)`, `stop_action(action_id)`, `get_action_logs(action_id, tail=50)`.
- `docker_list()`, `docker_start(name)`, `docker_stop(name)`.
- `lookup_tldr(command_name)` (reads local `tldr-pages` markdown to verify Linux/Ubuntu flags accurately).

**Layer 2 — Proposed / Privileged Operations (ALWAYS require UI Approval):**
- `delete_path(path)`
- `propose_shell_command(command, cwd, reason, requires_sudo=False)`
- Any Layer 2 call creates a **Pending Approval Card** in the UI showing the exact command, working directory, risk level, and requester (`User` vs `Local Agent` vs `Remote Agent`). Execution ONLY proceeds if the user clicks **Approve** in the desktop UI.

### 3.6 3-Tier `sudo` Security Model (Ubuntu)
Never grant `NOPASSWD: ALL` to the LLM or app user.
1. **Tier 1 (Docker without sudo):** Setup script documents/checks adding the user to the `docker` group (`sudo usermod -aG docker $USER`) so container control never needs `sudo`.
2. **Tier 2 (Scoped Root Helper):** Provide a root-owned helper script `/usr/local/bin/tether-root-helper` (chmod `755`, owned by `root:root`) that accepts ONLY a strict allowlist of subcommands (e.g., `read-sensors`, `restart-docker`, `apt-update-check`) with zero shell interpolation (`subprocess.run([...], shell=False)`). Provide an installer snippet for `/etc/sudoers.d/tether` granting `NOPASSWD` *exclusively* to that helper script for the Tether service user.
3. **Tier 3 (Interactive Privilege Escalation):** Any approved command needing ad-hoc `sudo` outside the allowlist invokes `pkexec` (Ubuntu Polkit native password prompt) ONLY after the user clicks Approve in the Tether UI.

### 3.7 Dual-Channel Agent Interface (Local + Remote)
- **Local Channel:**
  - **MCP Server** exposing Tether's tools (`run_action`, `stop_action`, `get_logs`, `get_system_health`, `fs_task`, `propose_shell_command`, `local_llm_complete`) so Antigravity and other MCP-compatible agents can talk directly to Tether.
  - **REST API** (`127.0.0.1:7740`) authenticated via `X-Tether-Token` (auto-generated local secret stored in `~/.config/tether/secrets.json`).
  - **Cheap LLM Proxy Endpoint:** `POST /api/v1/llm/complete` (OpenAI-compatible or simple JSON prompt/response) allowing user's other local projects/agents to offload simple tasks to the local 3B model instead of calling paid APIs (respects `OFF`/`IDLE`/`Auto-Wake` rules).
- **Remote / Cloud Agent Channel (Opt-in Only):**
  - Disabled by default. Exposed via a UI toggle **`Remote Tunnel (OFF/ON)`** that wraps `cloudflared` or `tailscale funnel` (configurable in Settings).
  - Uses a **separate `REMOTE_API_TOKEN`** with stricter RBAC:
    - Allowed: read status/logs, call `/api/v1/llm/complete`, trigger pre-approved Quick Actions, submit Layer 2 proposals into the **Pending Approvals Queue** (cannot auto-execute).
    - Forbidden: arbitrary file deletion, unapproved shell execution, modifying sudo allowlist.
- **Audit Log:** Every agent request (timestamp, caller identity, tool, arguments, status) is logged in SQLite and viewable in an Activity tab.

---

## 4. Proposed Repository Structure
```text
tether/
├── pyproject.toml
├── README.md
├── scripts/
│   ├── install_ubuntu.sh          # Checks Ollama, docker group, tldr cache, optional helper
│   ├── tether-root-helper         # Tier-2 strictly whitelisted root script
│   └── tether.sudoers.example     # Scoped sudoers rule for helper only
├── ollama/
│   └── Modelfile.tether-worker    # Custom system prompt + params on qwen2.5-coder:3b
├── backend/
│   ├── main.py                    # FastAPI app + PyWebView desktop launcher
│   ├── config.py                  # Paths, allowed roots, tokens, idle timeout
│   ├── db.py                      # SQLite schema & CRUD (sections, actions, chat, pins, audit)
│   ├── process_manager.py         # Async subprocess/docker runner + live log ring buffer + WS broadcast
│   ├── llm_manager.py             # Ollama client, state machine (OFF/IDLE/ACTIVE), Auto-Wake logic
│   ├── tools/
│   │   ├── registry.py            # JSON tool schemas & dispatcher
│   │   ├── safe_tools.py          # Layer 1 tools (FS, health, actions, docker, tldr)
│   │   └── approval_queue.py      # Layer 2 pending approvals + pkexec execution
│   ├── api/
│   │   ├── routes_actions.py      # Sections, Actions, Run/Stop, Seeders, WS logs
│   │   ├── routes_chat.py         # Chat, Pin/Unpin (max 5), Promote to Quick Action
│   │   ├── routes_agent.py        # External agent endpoints + /v1/llm/complete + Remote RBAC
│   │   └── auth.py                # Local vs Remote token scopes
│   ├── mcp_server.py              # MCP server exposing Tether tools to Antigravity
│   └── tunnel_manager.py          # Optional Tailscale / Cloudflared process wrapper
├── frontend/
│   ├── index.html                 # Clean dark-mode Cockpit UI (Topbar, Jira Sections, Logs, Chat, Approvals)
│   ├── css/app.css
│   └── js/
│       ├── app.js                 # Alpine.js / Vanilla state + REST/WS bindings
│       ├── logs.js                # Live streaming terminal log viewer
│       └── chat.js                # Chat UI, 5-pin manager, "+ Save to Quick Actions" modal
└── tests/
    ├── test_security.py           # Path traversal, remote RBAC, Layer-2 approval enforcement
    ├── test_process_manager.py    # Start/Stop/One-shot/Log streaming
    └── test_llm_lifecycle.py      # OFF / IDLE / ACTIVE & Auto-Wake behavior

---

5. Phased Build Plan (Implement & Verify in Order)
​Do NOT generate the entire app untested in one shot. Build and verify phase by phase:
​Phase 1 — Foundation & Cockpit Core: SQLite schema, FastAPI server, process_manager.py (Run/Off/One-shot + live WebSocket logs), pywebview window launcher, and the Jira-style scrollable Sections UI with seed sample actions.
​Phase 2 — Ollama Worker & Chat with Pinned Memory: Modelfile.tether-worker, llm_manager.py (OFF/IDLE/ACTIVE + Auto-Wake toggle), Chat UI with max-5 Pin toggle, Layer 1 Safe Tools + lookup_tldr, and system telemetry bar (CPU/RAM/Temp).
​Phase 3 — Security & Approval Gate: Layer 2 propose_shell_command & delete_path approval cards, "+ Save to Quick Actions" flow, tether-root-helper + pkexec integration, and path-sandboxing tests.
​Phase 4 — Agent Channel (Local + Remote): MCP server (mcp_server.py) configured for Antigravity, /api/v1/llm/complete proxy endpoint, Audit Log view, and opt-in Remote Tunnel toggle with strict Remote RBAC.
​Phase 5 — Ubuntu Packaging & Polish: install_ubuntu.sh, .desktop launcher entry (manual launch only, no autostart), actions.yaml import/export, and full test suite pass.

---

---

## 6. V2 Addendum (Mandatory Overrides — Read Before Starting Phase 1)

### 6.1 Provider-Agnostic LLM Layer (Local Ollama OR External API Key)
Refactor `llm_manager.py` behind a clean `BaseLLMProvider` interface supporting seamless switching from the UI Settings panel:
- **Mode A — Local Ollama (Default):** Uses `tether-worker` on `127.0.0.1:11434` with the 3-state RAM lifecycle (`OFF` / `IDLE` / `ACTIVE` + `Auto-Wake`).
- **Mode B — External OpenAI-Compatible API:** User provides `provider_label`, `base_url` (e.g., OpenAI, OpenRouter, NVIDIA Build, Groq, DeepSeek, Kimi), `api_key`, and `model_name`.
  - Uses standard `openai` Python SDK (or `httpx`) with tool calling.
  - When Mode B is active, bypass Ollama `IDLE/ACTIVE` unloading (show badge `API: READY`), while enforcing the EXACT same Layer-1/Layer-2 tools, 5-pin memory, and Approval Gate.
  - **Secret Storage:** Store API keys ONLY in `~/.config/tether/secrets.json` (Windows: `%APPDATA%\tether\secrets.json`) with owner-only file permissions; NEVER save API keys in `actions.yaml` or git-tracked files.

### 6.2 Repo Browser & Deterministic Auto-Detector (`backend/repo_scanner.py`)
Add an **"Import Repo / Auto-Detect"** button in the Dashboard header:
- Uses `pywebview`'s native OS folder picker (`window.create_file_dialog(webview.FOLDER_DIALOG)`) OR manual path input.
- Runs a fast, deterministic, zero-LLM scanner (no hallucinations) inspecting the chosen directory:
  - `docker-compose.yml` / `compose.yaml` -> creates individual container actions + section-level Compose Up/Down.
  - `package.json` -> extracts `scripts` (`dev`, `start`, `build`, `test`, `preview`, `lint`) and auto-detects package manager (`pnpm`/`yarn`/`bun`/`npm` via lockfile).
  - `pyproject.toml` / `requirements.txt` -> detects `fastapi`/`uvicorn`, `django` (`manage.py runserver`), `flask`, `pytest`, and local venv (`.venv`/`venv`).
  - `Makefile` -> extracts documented targets.
  - Seed / Demo Data -> scans `scripts/`, `seeds/`, or files matching `*seed*.{py,js,ts,sh}` and tags them with `is_one_shot: true`.
- **Preview Modal:** Displays detected commands as a checklist so the user can edit, uncheck, rename the new Section, and click **"Add Section"** to populate the Jira-style board instantly.

### 6.3 LAN Access Mode + QR Code / Auto-Generated Auth
Keep binding strictly to `127.0.0.1:7740` by default, and add a **`LAN Access (OFF/ON)`** toggle in Topbar/Settings:
- When `ON`: Server listens on `0.0.0.0:7740` and displays the machine's local Wi-Fi IP (`http://192.168.x.x:7740`).
- **Zero-Config Privacy & Security:**
  - On first enable (and via a **"Regenerate"** button), auto-generate a random username (e.g., `tether-admin`) and a high-entropy password/PIN stored hashed (PBKDF2/Argon2) in `secrets.json`.
  - Generate an offline **QR Code** (using Python `qrcode` -> inline SVG) encoding a **short-lived one-time pairing URL** (`http://<LAN_IP>:7740/pair?code=<5min_otp>`).
  - Scanning the QR (from phone/tablet) or logging in via generated `user/pass` issues an `HttpOnly`, `SameSite=Strict` session cookie.
  - Include **rate limiting** (max 5 failed logins/minute per IP) and an **"Active LAN Sessions / Revoke All"** control in UI.
  - LAN clients follow the same Approval Gate rules (cannot bypass `sudo`/Layer-2 prompts silently).

### 6.4 Cross-Platform OS Adapter (Ubuntu + Windows) & Open-Source Packaging
Design for clean open-source adoption by beginners on both **Ubuntu** and **Windows** from Phase 1:
- **OS Adapter Pattern (`backend/os_adapters/`):**
  - `base.py`: Abstract interface for `spawn_process`, `kill_process_tree`, `get_temperatures`, `elevate_command`, `default_shell`, and `config_dir`.
  - `linux.py`: Full Ubuntu implementation (`WebKitGTK` via `pywebview`, `SIGTERM`->`SIGKILL` process groups, `psutil`/`lm-sensors`, `tether-root-helper` + `pkexec`).
  - `windows.py`: Native Windows implementation (`Edge WebView2` via `pywebview`, `CREATE_NEW_PROCESS_GROUP` + `taskkill /F /T /PID` for clean process-tree stop, PowerShell/CMD runner, Docker Desktop without sudo, and native Windows **UAC** via `ShellExecuteW(..., "runas", ...)` as Tier-3 elevation; gracefully marks temperature as `N/A` if WMI/OpenHardwareMonitor isn't available without crashing).
- **Cross-Platform Discipline:** Use `pathlib.Path` everywhere; zero hardcoded `/` paths or bash-only commands in core backend code.
- **Open-Source Repo Hygiene:** Include `LICENSE` (MIT), `CONTRIBUTING.md`, `.gitignore` (strictly ignoring `tether.db`, `secrets.json`, `.env`), `scripts/install_ubuntu.sh`, and `scripts/install_windows.ps1` so beginners can run Tether in 2 commands.
-
