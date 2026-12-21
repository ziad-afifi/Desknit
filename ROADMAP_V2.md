# Desknit V2 Roadmap, Technical Investigation & Architecture Plan
**Status:** Planned (Post-V1 Public Release)  
**Focus:** Zero-Bloat System Visibility — *Orphan & Port Sweep* + *Live Agent Radar*

---

## 1. Vision & Core Value Proposition
Modern developers run multiple local servers, containers, and concurrent AI coding/browser agents (Claude Code, OpenCode, Codex, Antigravity, Playwright MCP, etc.). On resource-constrained laptops (e.g., 8GB RAM), forgotten dev servers, orphaned background commands, and headless browsers silently eat gigabytes of RAM.

**Desknit V2** adds two high-leverage, zero-bloat capabilities on top of V1's Cockpit:
1. **Orphan & Port Sweep:** On-demand machine scan to uncover forgotten dev servers, open listening ports, orphaned background trees, headless browsers, and untracked Docker containers — with one-click **Kill**, **Adopt into Desknit**, or **Ignore**.
2. **Agent Radar (Swappable Dashboard View):** A dedicated real-time dashboard view showing every AI Agent currently running on the machine, which repo/git worktree it is operating in, what child tasks/browsers it spawned, total RAM/CPU tree footprint, and live MCP/REST tool activity — with **Freeze / Resume** and **Kill Tree** controls.

---

## 2. Non-Negotiable Performance Contract (8GB RAM Discipline)
V2 MUST NOT make Desknit heavier during normal V1 Cockpit usage:
- **Zero idle overhead for Sweep:** `Orphan & Port Sweep` runs strictly **on-demand** when the user clicks *Scan*. No background polling thread. Target scan time: `< 150ms`.
- **Lazy polling for Agent Radar:** The Radar collector starts **only** while at least one UI client is actively on the `Agent Radar` tab (`/ws/radar` connected), polling every `2.5s`. The instant the user switches back to `Cockpit`, polling halts (`0% CPU`).
- **Single-pass OS queries:** Call `psutil.net_connections(kind="inet")` once per scan/tick and index by `pid` rather than querying sockets per process.
- **Same lightweight UI:** View switching (`Cockpit` | `Sweep` | `Agent Radar`) happens inside the existing Alpine.js/Vanilla frontend with zero heavy charting frameworks.

---

## 3. Feature 1: Orphan & Port Sweep (`backend/sweep_scanner.py`)

### 3.1 What Gets Detected (High-Signal Only — No OS Noise)
Instead of showing 300 system processes like `htop`, the scanner surfaces only **developer & agent artifacts** grouped into 4 clear buckets:

| Bucket | Detection Heuristics | Key Metadata Shown |
|---|---|---|
| **Listening Dev Ports** | User-owned TCP `LISTEN` sockets bound to `localhost`/`0.0.0.0` from dev runtimes (`python`, `uvicorn`, `node`, `vite`, `next`, `bun`, `deno`, `go`, `cargo`, `java`, `ruby`, `php`, `postgres`, `redis-server`, etc.) | Port(s), PID, Command, `cwd` (Project folder), RAM, Uptime (`2d 4h`) |
| **Headless Browsers** | `chrome`, `chromium`, `msedge`, `firefox`, `webkit` whose `cmdline` contains `--headless`, `--remote-debugging-port`, `playwright`, `puppeteer`, or temp profile flags | PID, Parent Agent (if known), Tree RAM, Uptime |
| **Orphaned Dev Processes** | Processes matching dev runtimes/shells that are detached from an active terminal/parent AND running longer than configurable threshold (default `30m`) | PID, `cwd`, Cmdline, RAM, Uptime, Orphan Reason |
| **Untracked Docker Containers** | Running containers returned by Docker CLI/SDK that are **not** managed by any existing Desknit Action | Container Name, Image, Exposed Ports, Uptime |

### 3.2 Cross-Platform Orphan Detection (Technical Investigation)
- **Ubuntu / Linux (`os_adapters/linux.py`):**
  - Do **NOT** check `ppid == 1` alone. Modern Ubuntu Desktop runs `systemd --user` with `PR_SET_CHILD_SUBREAPER`, so orphaned user processes get reparented to the user's `systemd --user` PID.
  - Detect the current user's `systemd --user` PID once, then flag dev processes whose `ppid in {1, systemd_user_pid}` AND `terminal() is None` (no active TTY) AND not spawned by Desknit itself.
- **Windows (`os_adapters/windows.py`):**
  - Windows does not reparent orphans to PID 1; dead parent PIDs remain stored (or get recycled).
  - Flag a dev process as orphaned when `not psutil.pid_exists(ppid)` OR `parent.create_time() > child.create_time()` (PID reuse), combined with no visible console window / long uptime.

### 3.3 Actions & Safety Guardrails
- **Hard Protected Denylist (Never Killable via Sweep):**
  - Any PID `< 100`, any process owned by `root` / `SYSTEM` (unless explicitly elevated via Layer-2 approval), Desknit's own PID tree, `ollama`, display servers (`gnome-shell`, `Xorg`, `Xwayland`, `dwm.exe`, `explorer.exe`), `systemd`, `dbus`, `sshd`, `NetworkManager`.
- **Per-Item User Actions:**
  - **Kill Tree:** Graceful `SIGTERM` -> `SIGKILL` (Linux) / `taskkill /F /T` (Windows) on the process and its children.
  - **Adopt into Desknit:** Pre-fills a new Quick Action (`cwd`, `start_cmd`, container name) in a chosen Cockpit Section so a useful forgotten service becomes managed.
  - **Ignore / Allowlist:** Saves signature (`name + cwd` or container name) to SQLite `sweep_ignores` so permanent background tools (e.g., personal database or IDE daemon) stop showing up as noise.

---

## 4. Feature 2: Agent Radar (`backend/agent_radar.py`)

### 4.1 Two-Tier Visibility Architecture
Knowing *which* agents are running is solved passively by the OS; knowing *what* they are doing combines OS tree inspection with Desknit's own Agent Channel:

1. **Tier 1 — Passive OS Detection (Works with ANY Agent, zero setup):**
   - **Community Signature Registry (`config/agent_signatures.yaml`):** Declarative rules matching `name` and `cmdline` regexes for popular agents:
     - CLI Agents: `claude` (Claude Code), `opencode`, `codex`, `gemini` (Gemini CLI), `aider`, `goose`, `openhands`
     - IDE / Host Agents: `antigravity`, `cursor`, `windsurf`, `cline`
     - Automation & MCP Servers: `mcp-server-*`, `playwright-mcp`, custom local MCP workers
   - **Process Tree Aggregation:** Walk children recursively from each matched root Agent PID. Collapse the entire tree into **1 Agent Card** displaying:
     - Agent identity & icon/badge + Root PID + Uptime
     - **Active Workspace:** `cwd` + automatic Git branch/worktree detection (by reading `.git/HEAD` or `.git` worktree pointer file — zero `git` subprocess spawning!)
     - **Aggregated Footprint:** Total Tree RAM (MB) + Total Tree CPU (%)
     - **Live Activity Inference ("What is it doing?"):**
       - Active child tools currently spawned (e.g., `pytest`, `npm test`, `git`, `docker`, `curl`, `chromium --headless`)
       - State badge: `WORKING` (CPU > 2% or active child command), `IDLE / WAITING` (low CPU, waiting on LLM API or user prompt), `FROZEN` (suspended by user)
2. **Tier 2 — Active Telemetry via Desknit Channel (Deep Context):**
   - Cross-reference Phase 4's `audit_logs` by `caller_id` (and optional `caller_pid` / `cwd`) to enrich Agent Cards with:
     - *Last Desknit tool called* (e.g., `run_action("backend") — 12s ago`)
     - *Pending Approvals count* waiting from this agent
   - Optional lightweight MCP tool `report_agent_status(agent_name, task_summary, step)` allowing cooperating agents (or custom multi-agent orchestrators) to publish a 1-line status directly onto their Radar Card.

### 4.2 Controls on Each Agent Card
- **Inspect Tree:** Expand to see child processes, open ports, and RAM per child (e.g., kill *just* the runaway headless browser without killing the Agent).
- **Freeze / Resume (`Pause`):** Uses `psutil.Process.suspend()` / `resume()` recursively across the agent's process tree (works natively on both Ubuntu and Windows).
  - *UI Note:* Show a brief tooltip warning that long freezes may cause active LLM HTTP requests to time out.
- **Kill Agent Tree:** Confirmation modal -> cleanly terminates root agent + all spawned sub-processes/browsers.
- **Open Logs / Audit Trail:** Filters Desknit's Activity/Audit panel to show everything this specific agent requested.

### 4.3 Dashboard Navigation (View Switcher)
Add a clean segmented toggle in the existing Topbar:
```text
[ Cockpit ]   [ Sweep (badge if issues) ]   [ Agent Radar (live count) ]

- Switching views swaps the main content area cleanly without closing active WebSocket log streams or losing unsent chat input.

### 5. Architecture & File Additions (V2)

desknit/
├── config/
│   └── agent_signatures.yaml       # Extensible YAML rules for open-source contributors
├── backend/
│   ├── sweep_scanner.py            # On-demand Orphan/Port/Browser/Docker scanner
│   ├── agent_radar.py              # Lazy tree aggregator + git worktree reader + audit joiner
│   ├── api/
│   │   ├── routes_sweep.py         # POST /api/v2/sweep/scan, kill, adopt, ignore
│   │   └── routes_radar.py         # WS /ws/radar, POST freeze/resume/kill-tree
│   └── os_adapters/
│       ├── base.py                 # + is_orphaned_process(), suspend_tree(), resume_tree()
│       ├── linux.py                # systemd --user subreaper check + SIGSTOP/SIGCONT
│       └── windows.py              # dead/reused PPID check + NtSuspendProcess/NtResumeProcess
├── frontend/
│   └── js/
│       ├── sweep.js                # Sweep results table, bucket filters, Kill/Adopt/Ignore
│       └── radar.js                # Agent Cards, expandable child trees, Freeze/Resume controls
└── tests/
    ├── test_sweep_scanner.py       # Protected denylist, orphan heuristics, ignore persistence
    └── test_agent_radar.py         # Signature matching, tree aggregation, freeze/resume safety
    

---

### 6. Tiny V1 (Phase 4) Prep Hooks — Do These Now to Make V2 Painless

Adding these 3 tiny items during V1 Phase 4 takes ~10 minutes and prevents any breaking DB migrations when V2 starts:

    audit_logs columns: Ensure the Phase 4 audit_logs table includes nullable columns caller_id TEXT, caller_pid INTEGER, and caller_cwd TEXT.

    Topbar Layout Slot: Leave a clean center/left slot in the Topbar markup for a future view switcher (Cockpit as default view).

    Track Desknit's Own PIDs: Keep process_manager.py's active PID set cleanly queryable via get_managed_pids() so V2's Sweep Scanner can instantly exclude Desknit-managed actions.
    
---

### 7. Phased V2 Build Plan (Post-V1 Launch)


    V2.1 — OS Adapter Extensions & Orphan/Port Sweep: Implement is_orphaned_process, suspend_tree/resume_tree, protected denylist, sweep_scanner.py, Sweep UI view, and unit tests.

    V2.2 — Passive Agent Radar: Build agent_signatures.yaml, process tree aggregator, .git worktree detector, lazy /ws/radar stream, Agent Radar cards, and Freeze/Resume controls.

    V2.3 — Active Channel Integration & Polish: Join Radar cards with Phase 4 audit_logs, add optional report_agent_status MCP tool, add "Adopt into Desknit" bridge from Sweep to Cockpit, and document how contributors can add new agents to agent_signatures.yaml.
