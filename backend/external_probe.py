"""External process, port, and Docker Compose container detection for Cockpit actions.

Provides single-pass OS snapshots and conservative matching heuristics so Desknit
can reconcile services started outside Desknit without risking false positives on
system daemons, shells, IDEs, or Desknit's own host process tree.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import psutil

# Lowercase names (stripped of trailing ".exe") that Desknit must NEVER match or terminate.
PROTECTED_PROCESS_NAMES: frozenset[str] = frozenset(
    {
        "systemd",
        "init",
        "dbus-daemon",
        "dbus-broker",
        "sshd",
        "networkmanager",
        "gnome-shell",
        "xorg",
        "xwayland",
        "kwin_wayland",
        "kwin_x11",
        "dwm",
        "explorer",
        "wininit",
        "csrss",
        "lsass",
        "services",
        "smss",
        "ollama",
        "dockerd",
        "containerd",
        "bash",
        "zsh",
        "sh",
        "dash",
        "fish",
        "pwsh",
        "powershell",
        "cmd",
        "conhost",
        "tmux",
        "screen",
    }
)

_IDE_NAMES: frozenset[str] = frozenset(
    {"code", "cursor", "windsurf", "pycharm", "idea", "zed", "antigravity"}
)

_TERMINAL_NAMES: frozenset[str] = frozenset(
    {
        "tmux",
        "screen",
        "gnome-terminal",
        "konsole",
        "alacritty",
        "kitty",
        "wezterm",
        "wt",
        "windowsterminal",
        "bash",
        "zsh",
        "fish",
        "pwsh",
        "cmd",
    }
)

_GENERIC_WRAPPERS: frozenset[str] = frozenset(
    {
        "python",
        "python3",
        "py",
        "node",
        "npm",
        "pnpm",
        "yarn",
        "bun",
        "npx",
        "uv",
        "uvx",
        "run",
        "exec",
        "env",
        "nohup",
        "sudo",
        "poetry",
        "pipenv",
        "sh",
        "bash",
        "zsh",
        "cmd",
        "/c",
        "-c",
        "-m",
        "-u",
        "-e",
        "--reload",
        "--host",
        "--port",
        "-p",
        "--directory",
        "-d",
        "--app-dir",
        "--env-file",
        "--log-level",
        "--workers",
        "--bind",
        "-b",
        "0.0.0.0",
        "127.0.0.1",
        "localhost",
    }
)

_JS_DEV_RUNNERS: frozenset[str] = frozenset({"npm", "pnpm", "yarn", "bun"})
_JS_DEV_SUBCOMMANDS: frozenset[str] = frozenset({"dev", "start", "preview"})
_JS_RUNTIME_BINARIES: frozenset[str] = frozenset(
    {"node", "vite", "next", "astro", "svelte", "webpack", "nuxt", "bun", "deno"}
)

_FLAGS_WITH_VALUE: frozenset[str] = frozenset(
    {
        "--host",
        "--port",
        "-p",
        "--workers",
        "--log-level",
        "--bind",
        "-b",
        "--env-file",
        "--reload-dir",
    }
)

_MIN_USER_PID = 100
_MIN_PORT = 1
_MAX_PORT = 65535
_DOCKER_PS_TIMEOUT_SEC = 2.0

_HTTP_SERVER_PORT_RE = re.compile(r"\bhttp\.server\s+(\d{1,5})(?:\s|$)")
_RUNSERVER_PORT_RE = re.compile(r"\brunserver\s+(?:[A-Za-z0-9._\[\]-]+:)?(\d{1,5})(?:\s|$)")
_HOST_PORT_RE = re.compile(
    r"(?:^|[\s=])(?:127\.0\.0\.1|localhost|0\.0\.0\.0|\[::\]|::|\*):(\d{2,5})(?=\s|$|/)"
)
_GENERIC_BIND_PORT_RE = re.compile(r"(?:^|\s)(?:--bind|-b)(?:=|\s+)[^:\s]*:(\d{2,5})(?:\s|$)")
_DOCKER_HOST_PORT_RE = re.compile(r":(\d{1,5})->")


@dataclass
class ProcessInfo:
    """Snapshot record for a single OS process."""

    pid: int
    ppid: int | None
    name: str
    cmdline: list[str] = field(default_factory=list)
    cwd: str | None = None
    username: str | None = None
    terminal: str | None = None
    listen_ports: list[int] = field(default_factory=list)


@dataclass
class ContainerInfo:
    """Snapshot record for a single running Docker container."""

    container_id: str
    name: str
    image: str = ""
    labels: dict[str, str] = field(default_factory=dict)
    host_ports: list[int] = field(default_factory=list)


@dataclass
class SystemSnapshot:
    """Point-in-time snapshot of processes, listening TCP ports, and containers."""

    processes: list[ProcessInfo] = field(default_factory=list)
    ports_by_pid: dict[int, list[int]] = field(default_factory=dict)
    containers: list[ContainerInfo] = field(default_factory=list)
    current_username: str | None = None
    excluded_pids: set[int] = field(default_factory=set)


def _normalize_proc_name(name: str | None) -> str:
    """Lowercase a process name and strip trailing .exe for cross-platform matching."""
    if not name:
        return ""
    cleaned = name.strip().lower()
    if cleaned.endswith(".exe"):
        cleaned = cleaned[:-4]
    return cleaned


def _normalize_path(path_str: str | None) -> str:
    """Normalize a directory path string for reliable cross-platform comparison."""
    if not path_str:
        return ""
    try:
        resolved = str(Path(path_str).expanduser().resolve(strict=False))
    except OSError:
        resolved = str(Path(path_str))
    normalized = resolved.rstrip("/\\")
    if os.name == "nt":
        normalized = normalized.lower()
    return normalized


def _safe_tokenize(command: str) -> list[str]:
    """Tokenize a shell command string with shlex, falling back to whitespace split."""
    if not command:
        return []
    try:
        return shlex.split(command, posix=(os.name != "nt"))
    except ValueError:
        return command.split()


def _valid_port(value: str | int | None) -> int | None:
    if value is None:
        return None
    try:
        port = int(value)
    except (TypeError, ValueError):
        return None
    if _MIN_PORT <= port <= _MAX_PORT:
        return port
    return None


def _current_process_username() -> str | None:
    try:
        return psutil.Process(os.getpid()).username()
    except (psutil.Error, OSError):
        return os.environ.get("USER") or os.environ.get("USERNAME")


def _collect_excluded_pids(managed_pids: set[int]) -> set[int]:
    """Build the set of PIDs Desknit must never match or stop.

    Includes Desknit itself, its ancestor chain up to PID 1 (so we never match the
    launching terminal/IDE), and all Desknit-managed PIDs plus their descendants.
    """
    excluded: set[int] = {os.getpid()}

    try:
        current = psutil.Process(os.getpid())
        for parent in current.parents():
            excluded.add(parent.pid)
    except (psutil.Error, OSError):
        pass

    for mpid in managed_pids:
        excluded.add(mpid)
        try:
            proc = psutil.Process(mpid)
            for child in proc.children(recursive=True):
                excluded.add(child.pid)
        except (psutil.Error, OSError):
            continue

    return excluded


def is_protected_pid(
    pid: int,
    name: str | None,
    username: str | None,
    current_username: str | None,
    excluded_pids: set[int],
) -> bool:
    """Return True if a process must never be matched or terminated by Desknit."""
    if pid < _MIN_USER_PID:
        return True
    if pid in excluded_pids:
        return True
    if _normalize_proc_name(name) in PROTECTED_PROCESS_NAMES:
        return True
    if current_username and username and username != current_username:
        return True
    return False


def is_pid_safe_to_stop(pid: int, managed_pids: set[int]) -> bool:
    """Re-verify right before killing that an external PID is not protected or owned by Desknit."""
    if pid < _MIN_USER_PID:
        return False
    excluded = _collect_excluded_pids(managed_pids)
    if pid in excluded:
        return False
    current_username = _current_process_username()
    try:
        proc = psutil.Process(pid)
        name = proc.name()
        try:
            username = proc.username()
        except (psutil.AccessDenied, psutil.NoSuchProcess):
            username = None
    except psutil.NoSuchProcess:
        # Process already exited; safe to treat as stoppable/no-op.
        return True
    except psutil.AccessDenied:
        return False
    return not is_protected_pid(pid, name, username, current_username, excluded)


def extract_configured_port(
    start_cmd: str,
    env_vars: dict[str, str] | None = None,
) -> int | None:
    """Extract an explicit TCP port from an action's start command or env_vars."""
    cmd = (start_cmd or "").strip()
    if cmd:
        tokens = _safe_tokenize(cmd)
        is_docker_cmd = bool(tokens) and _normalize_proc_name(Path(tokens[0]).name) in {
            "docker",
            "docker-compose",
        }

        # 1. Explicit --port / -p flags (skip -p on docker commands unless numeric port).
        for idx, tok in enumerate(tokens):
            if tok in ("--port", "-p") and idx + 1 < len(tokens):
                candidate = tokens[idx + 1]
                if tok == "-p" and is_docker_cmd and not candidate.isdigit():
                    continue
                port = _valid_port(candidate)
                if port is not None:
                    return port
            elif tok.startswith("--port="):
                port = _valid_port(tok.split("=", 1)[1])
                if port is not None:
                    return port
            elif tok.startswith("-p="):
                candidate = tok.split("=", 1)[1]
                if is_docker_cmd and not candidate.isdigit():
                    continue
                port = _valid_port(candidate)
                if port is not None:
                    return port

        # 2. python -m http.server <N>
        match = _HTTP_SERVER_PORT_RE.search(cmd)
        if match:
            port = _valid_port(match.group(1))
            if port is not None:
                return port

        # 3. manage.py runserver [host:]<N>
        match = _RUNSERVER_PORT_RE.search(cmd)
        if match:
            port = _valid_port(match.group(1))
            if port is not None:
                return port

        # 4. <host>:<N> or --bind <addr>:<N> (avoids matching "backend.main:app").
        for pattern in (_GENERIC_BIND_PORT_RE, _HOST_PORT_RE):
            match = pattern.search(cmd)
            if match:
                port = _valid_port(match.group(1))
                if port is not None:
                    return port

        # Also handle module/host:port tokens with 2-5 digit rhs (e.g. backend:7070).
        for tok in tokens:
            if ":" in tok and "://" not in tok:
                _lhs, rhs = tok.rsplit(":", 1)
                if rhs.isdigit() and 2 <= len(rhs) <= 5:
                    port = _valid_port(rhs)
                    if port is not None:
                        return port

    # 5. Fallback to env_vars["PORT"]
    if env_vars and isinstance(env_vars, dict):
        raw_env_port = env_vars.get("PORT")
        if raw_env_port is not None and str(raw_env_port).strip().isdigit():
            return _valid_port(str(raw_env_port).strip())

    return None


def extract_command_signature(start_cmd: str) -> dict[str, Any]:
    """Derive a matching signature from an action's start command."""
    tokens = _safe_tokenize((start_cmd or "").strip())
    if not tokens:
        return {"kind": "tokens", "tokens": []}

    first_name = _normalize_proc_name(Path(tokens[0]).name)

    # Match "docker compose ... up [service...]" or "docker-compose ... up [service...]".
    compose_up_idx: int | None = None
    if first_name == "docker" and len(tokens) >= 3 and tokens[1] == "compose":
        for idx in range(2, len(tokens)):
            if tokens[idx] == "up":
                compose_up_idx = idx
                break
    elif first_name == "docker-compose":
        for idx in range(1, len(tokens)):
            if tokens[idx] == "up":
                compose_up_idx = idx
                break

    if compose_up_idx is not None:
        services = [
            tok
            for tok in tokens[compose_up_idx + 1 :]
            if not tok.startswith("-") and tok not in {"build", "force-recreate"}
        ]
        return {"kind": "docker_compose", "services": services}

    # JS dev server runner detection: "npm run dev", "pnpm dev", "yarn start", "bun run dev"
    if first_name in _JS_DEV_RUNNERS:
        script_name: str | None = None
        if len(tokens) >= 3 and tokens[1] == "run":
            script_name = tokens[2]
        elif len(tokens) >= 2 and tokens[1] in _JS_DEV_SUBCOMMANDS:
            script_name = tokens[1]
        if script_name in _JS_DEV_SUBCOMMANDS:
            return {"kind": "js_dev", "script": script_name, "tokens": [script_name]}

    # Extract distinctive tokens, skipping generic wrappers and values of skipped flags.
    distinctive: list[str] = []
    skip_next = False
    for idx, tok in enumerate(tokens):
        if skip_next:
            skip_next = False
            continue
        if tok in _FLAGS_WITH_VALUE:
            skip_next = True
            continue
        if tok.startswith(("--port=", "--host=", "--bind=", "--workers=", "--log-level=")):
            continue
        base_name = _normalize_proc_name(Path(tok).name)
        # Skip path-qualified interpreter wrappers like .venv/bin/python or /usr/bin/node.
        if base_name in _GENERIC_WRAPPERS:
            continue
        if tok.startswith("-"):
            continue
        # Keep short basenames for executables (e.g. .venv/bin/desknit -> desknit) while
        # preserving dotted module specs like backend.main:app and http.server.
        if ("/" in tok or "\\" in tok) and idx == 0:
            distinctive.append(base_name)
        elif "/" in tok or "\\" in tok:
            distinctive.append(Path(tok).name.lower())
        else:
            distinctive.append(tok.lower())

    return {"kind": "tokens", "tokens": distinctive}


def _parse_docker_labels(raw_labels: str) -> dict[str, str]:
    labels: dict[str, str] = {}
    if not raw_labels:
        return labels
    for entry in raw_labels.split(","):
        if "=" in entry:
            key, val = entry.split("=", 1)
            labels[key.strip()] = val.strip()
    return labels


def _parse_docker_host_ports(raw_ports: str) -> list[int]:
    ports: set[int] = set()
    if not raw_ports:
        return []
    for match in _DOCKER_HOST_PORT_RE.finditer(raw_ports):
        port = _valid_port(match.group(1))
        if port is not None:
            ports.add(port)
    return sorted(ports)


def _query_docker_containers(timeout: float = _DOCKER_PS_TIMEOUT_SEC) -> list[ContainerInfo]:
    if shutil.which("docker") is None:
        return []
    try:
        completed = subprocess.run(
            ["docker", "ps", "--no-trunc", "--format", "{{json .}}"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (subprocess.SubprocessError, OSError):
        return []
    if completed.returncode != 0 or not completed.stdout:
        return []

    containers: list[ContainerInfo] = []
    for line in completed.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        container_id = str(item.get("ID") or "").strip()
        name = str(item.get("Names") or "").strip()
        if not container_id and not name:
            continue
        containers.append(
            ContainerInfo(
                container_id=container_id,
                name=name or container_id[:12],
                image=str(item.get("Image") or ""),
                labels=_parse_docker_labels(str(item.get("Labels") or "")),
                host_ports=_parse_docker_host_ports(str(item.get("Ports") or "")),
            )
        )
    return containers


def take_system_snapshot(
    managed_pids: set[int] | None = None,
    *,
    include_docker: bool = False,
) -> SystemSnapshot:
    """Capture a single-pass snapshot of processes, listening TCP ports, and optional containers."""
    managed = set(managed_pids or ())
    current_username = _current_process_username()
    excluded_pids = _collect_excluded_pids(managed)

    ports_by_pid: dict[int, list[int]] = {}
    try:
        for conn in psutil.net_connections(kind="inet"):
            if conn.status != psutil.CONN_LISTEN or conn.pid is None or not conn.laddr:
                continue
            port = _valid_port(conn.laddr.port)
            if port is None:
                continue
            ports_by_pid.setdefault(conn.pid, []).append(port)
        for pid, plist in ports_by_pid.items():
            ports_by_pid[pid] = sorted(set(plist))
    except (psutil.Error, OSError):
        ports_by_pid = {}

    processes: list[ProcessInfo] = []
    attrs = ["pid", "ppid", "name", "cmdline", "cwd", "username", "terminal"]
    for proc in psutil.process_iter(attrs):
        try:
            info = proc.info
            pid = int(info["pid"])
        except (psutil.NoSuchProcess, psutil.AccessDenied, KeyError, TypeError, ValueError):
            continue
        processes.append(
            ProcessInfo(
                pid=pid,
                ppid=info.get("ppid"),
                name=str(info.get("name") or ""),
                cmdline=list(info.get("cmdline") or []),
                cwd=info.get("cwd"),
                username=info.get("username"),
                terminal=info.get("terminal"),
                listen_ports=ports_by_pid.get(pid, []),
            )
        )

    containers = _query_docker_containers() if include_docker else []
    return SystemSnapshot(
        processes=processes,
        ports_by_pid=ports_by_pid,
        containers=containers,
        current_username=current_username,
        excluded_pids=excluded_pids,
    )


def _collapse_to_topmost(matched: list[ProcessInfo]) -> ProcessInfo:
    """When reloader parent and worker child both match, return the topmost matched parent."""
    matched_pids = {proc.pid for proc in matched}
    roots = [proc for proc in matched if proc.ppid not in matched_pids]
    if roots:
        return min(roots, key=lambda p: p.pid)
    return min(matched, key=lambda p: p.pid)


def _infer_provider(
    proc: ProcessInfo,
    proc_by_pid: dict[int, ProcessInfo],
) -> tuple[str, str]:
    """Infer a human-friendly provider label for an externally started process."""
    if proc.terminal:
        return ("terminal", f"Another terminal ({proc.terminal})")

    parent = proc_by_pid.get(proc.ppid) if proc.ppid is not None else None
    if parent is not None:
        parent_name = _normalize_proc_name(parent.name)
        if parent_name in _IDE_NAMES:
            return ("ide", f"IDE / Editor ({parent.name})")
        if parent_name in _TERMINAL_NAMES:
            return ("terminal", f"Another terminal ({parent.name})")
        if parent_name in {"systemd", "init"}:
            return ("background", "Background service")

    return ("external", "External process")


def _build_process_match(
    matched: list[ProcessInfo],
    proc_by_pid: dict[int, ProcessInfo],
    match_reason: str,
    fallback_port: int | None = None,
) -> dict[str, Any]:
    primary = _collapse_to_topmost(matched)
    all_ports = sorted({p for proc in matched for p in proc.listen_ports})
    primary_port = (
        fallback_port if fallback_port is not None else (all_ports[0] if all_ports else None)
    )
    provider, provider_label = _infer_provider(primary, proc_by_pid)
    return {
        "pid": primary.pid,
        "pids": sorted({proc.pid for proc in matched}),
        "port": primary_port,
        "ports": all_ports,
        "command": " ".join(primary.cmdline) if primary.cmdline else primary.name,
        "cwd": primary.cwd,
        "provider": provider,
        "provider_label": provider_label,
        "container_names": [],
        "match_reason": match_reason,
    }


def _cmdline_matches_signature(proc: ProcessInfo, signature: dict[str, Any]) -> bool:
    kind = signature.get("kind")
    cmdline_lower = " ".join(proc.cmdline).lower()
    proc_name_norm = _normalize_proc_name(proc.name)

    if kind == "js_dev":
        script_name = str(signature.get("script") or "").lower()
        is_js_runtime = proc_name_norm in _JS_RUNTIME_BINARIES
        if not is_js_runtime:
            return False
        # Match JS runtime in the same cwd that is either listening or executing that script name.
        return bool(proc.listen_ports) or (script_name and script_name in cmdline_lower)

    tokens = signature.get("tokens") or []
    if not tokens:
        return False

    # Require every distinctive token to appear in the process cmdline or normalized binary name.
    searchable = f"{proc_name_norm} {cmdline_lower}"
    for tok in tokens:
        if tok not in searchable:
            return False
    return True


def match_external_actions(
    actions: list[dict[str, Any]],
    snapshot: SystemSnapshot,
    active_managed_action_ids: set[int] | None = None,
) -> dict[int, dict[str, Any]]:
    """Match configured long-running Cockpit actions against a SystemSnapshot."""
    active_ids = set(active_managed_action_ids or ())
    proc_by_pid = {proc.pid: proc for proc in snapshot.processes}

    safe_processes = [
        proc
        for proc in snapshot.processes
        if not is_protected_pid(
            proc.pid,
            proc.name,
            proc.username,
            snapshot.current_username,
            snapshot.excluded_pids,
        )
    ]

    detected: dict[int, dict[str, Any]] = {}
    for action in actions:
        action_id = int(action["id"])
        if action_id in active_ids:
            continue
        if action.get("is_one_shot"):
            continue
        # Hybrid sequential chains are one-shot orchestrators, not persistent daemons.
        if action.get("steps"):
            continue

        start_cmd = str(action.get("start_cmd") or "").strip()
        if not start_cmd:
            continue

        action_cwd_norm = _normalize_path(action.get("cwd"))
        signature = extract_command_signature(start_cmd)

        # 1. Docker Compose match
        if signature.get("kind") == "docker_compose" and action_cwd_norm:
            wanted_services = {str(s) for s in signature.get("services") or ()}
            matched_containers: list[ContainerInfo] = []
            for container in snapshot.containers:
                working_dir = _normalize_path(
                    container.labels.get("com.docker.compose.project.working_dir")
                )
                if working_dir != action_cwd_norm:
                    continue
                if wanted_services:
                    service_name = container.labels.get("com.docker.compose.service", "")
                    if service_name not in wanted_services:
                        continue
                matched_containers.append(container)

            if matched_containers:
                container_names = sorted(c.name for c in matched_containers)
                host_ports = sorted({p for c in matched_containers for p in c.host_ports})
                detected[action_id] = {
                    "pid": None,
                    "pids": [],
                    "port": host_ports[0] if host_ports else None,
                    "ports": host_ports,
                    "command": start_cmd,
                    "cwd": action.get("cwd"),
                    "provider": "docker",
                    "provider_label": f"Docker ({', '.join(container_names)})",
                    "container_names": container_names,
                    "match_reason": "docker_compose",
                }
                continue

        # 2. Explicit TCP port match
        configured_port = extract_configured_port(start_cmd, action.get("env_vars"))
        if configured_port is not None:
            port_matches = [
                proc for proc in safe_processes if configured_port in proc.listen_ports
            ]
            if port_matches:
                detected[action_id] = _build_process_match(
                    port_matches,
                    proc_by_pid,
                    match_reason="port",
                    fallback_port=configured_port,
                )
                continue

        # 3. Command signature + exact cwd match
        if action_cwd_norm and signature.get("kind") != "docker_compose":
            cmd_matches = [
                proc
                for proc in safe_processes
                if _normalize_path(proc.cwd) == action_cwd_norm
                and _cmdline_matches_signature(proc, signature)
            ]
            if cmd_matches:
                detected[action_id] = _build_process_match(
                    cmd_matches,
                    proc_by_pid,
                    match_reason="command_cwd",
                )

    return detected


def detect_external_actions(
    actions: list[dict[str, Any]],
    managed_pids: set[int],
    active_managed_action_ids: set[int] | None = None,
) -> dict[int, dict[str, Any]]:
    """Take a single system snapshot and return externally running Cockpit actions."""
    if not actions:
        return {}
    include_docker = any(
        not a.get("is_one_shot")
        and not a.get("steps")
        and extract_command_signature(str(a.get("start_cmd") or "")).get("kind") == "docker_compose"
        for a in actions
    )
    snapshot = take_system_snapshot(managed_pids, include_docker=include_docker)
    return match_external_actions(
        actions,
        snapshot,
        active_managed_action_ids=active_managed_action_ids,
    )
