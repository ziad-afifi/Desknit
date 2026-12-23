"""Unit and integration tests for external process/port/container detection and safe stop."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import psutil
import pytest
from fastapi.testclient import TestClient

from backend.external_probe import (
    ContainerInfo,
    ProcessInfo,
    SystemSnapshot,
    extract_command_signature,
    extract_configured_port,
    is_protected_pid,
    match_external_actions,
)
from backend.main import create_app


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_for_port(port: int, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.2)
            if sock.connect_ex(("127.0.0.1", port)) == 0:
                return
        time.sleep(0.05)
    raise TimeoutError(f"TCP listener did not bind to port {port} within {timeout}s")


@pytest.mark.parametrize(
    ("cmd", "env", "expected"),
    [
        ("uvicorn backend.main:app --port 7070", None, 7070),
        ("uvicorn backend.main:app --port=8080", None, 8080),
        ("vite -p 3000", None, 3000),
        ("python -m http.server 8080 --directory website", None, 8080),
        ("python manage.py runserver 0.0.0.0:8000", None, 8000),
        ("uvicorn backend:7070", None, 7070),
        ("node server.js", {"PORT": "9000"}, 9000),
        ("uvicorn backend.main:app --reload", None, None),
        ("docker compose -p myproj up -d", None, None),
    ],
)
def test_extract_configured_port(
    cmd: str, env: dict[str, str] | None, expected: int | None
) -> None:
    assert extract_configured_port(cmd, env) == expected


def test_extract_command_signature_kinds() -> None:
    compose_sig = extract_command_signature("docker compose up -d web worker")
    assert compose_sig == {"kind": "docker_compose", "services": ["web", "worker"]}

    uvicorn_sig = extract_command_signature(
        ".venv/bin/python -m uvicorn backend.main:app --reload --port 7070"
    )
    assert uvicorn_sig["kind"] == "tokens"
    assert "uvicorn" in uvicorn_sig["tokens"]
    assert "backend.main:app" in uvicorn_sig["tokens"]

    http_sig = extract_command_signature(".venv/bin/python -m http.server 8080 --directory website")
    assert http_sig["kind"] == "tokens"
    assert "http.server" in http_sig["tokens"]
    assert "website" in http_sig["tokens"]

    js_sig = extract_command_signature("npm run dev")
    assert js_sig["kind"] == "js_dev"
    assert js_sig["script"] == "dev"


def test_protected_denylist_rules() -> None:
    current_pid = os.getpid()
    excluded = {current_pid, 5000}

    assert is_protected_pid(1, "systemd", "alice", "alice", excluded) is True
    assert is_protected_pid(50, "python3", "alice", "alice", excluded) is True
    assert is_protected_pid(current_pid, "python3", "alice", "alice", excluded) is True
    assert is_protected_pid(5000, "uvicorn", "alice", "alice", excluded) is True
    assert is_protected_pid(2000, "systemd", "alice", "alice", excluded) is True
    assert is_protected_pid(2001, "bash", "alice", "alice", excluded) is True
    assert is_protected_pid(2002, "ollama", "alice", "alice", excluded) is True
    assert is_protected_pid(2003, "uvicorn", "root", "alice", excluded) is True
    assert is_protected_pid(2004, "uvicorn", "bob", "alice", excluded) is True
    assert is_protected_pid(2005, "powershell.exe", "alice", "alice", excluded) is True

    assert is_protected_pid(2500, "uvicorn", "alice", "alice", excluded) is False


def test_match_external_actions_heuristics(tmp_path: Path) -> None:
    proj_a = tmp_path / "proj_a"
    proj_b = tmp_path / "proj_b"
    proj_a.mkdir()
    proj_b.mkdir()

    snapshot = SystemSnapshot(
        current_username="alice",
        excluded_pids={9999},
        processes=[
            # Protected parent (terminal)
            ProcessInfo(pid=150, ppid=1, name="bash", username="alice"),
            # Explicit port listener
            ProcessInfo(
                pid=1100,
                ppid=150,
                name="python3",
                cmdline=["python3", "-m", "uvicorn", "backend.main:app", "--port", "7070"],
                cwd=str(proj_a),
                username="alice",
                terminal="/dev/pts/1",
                listen_ports=[7070],
            ),
            # Reloader parent + worker child matching command + cwd (no explicit port)
            ProcessInfo(
                pid=2100,
                ppid=150,
                name="python3",
                cmdline=["python3", "-m", "uvicorn", "api.app:app", "--reload"],
                cwd=str(proj_a),
                username="alice",
            ),
            ProcessInfo(
                pid=2101,
                ppid=2100,
                name="python3",
                cmdline=["python3", "-m", "uvicorn", "api.app:app", "--reload"],
                cwd=str(proj_a),
                username="alice",
            ),
            # Protected ollama must never be matched even on a matching port
            ProcessInfo(
                pid=3000,
                ppid=1,
                name="ollama",
                cmdline=["ollama", "serve"],
                cwd=str(proj_a),
                username="alice",
                listen_ports=[11434],
            ),
        ],
        containers=[
            ContainerInfo(
                container_id="abc123def456",
                name="myapp-web-1",
                image="nginx:alpine",
                labels={
                    "com.docker.compose.project.working_dir": str(proj_a),
                    "com.docker.compose.service": "web",
                },
                host_ports=[8081],
            ),
        ],
    )

    actions = [
        # 1. Explicit port match
        {
            "id": 1,
            "name": "API Port",
            "start_cmd": "uvicorn backend.main:app --port 7070",
            "cwd": str(proj_a),
            "is_one_shot": False,
        },
        # 2. Command + cwd match (collapsed to parent PID 2100)
        {
            "id": 2,
            "name": "Reloader API",
            "start_cmd": ".venv/bin/python -m uvicorn api.app:app --reload",
            "cwd": str(proj_a),
            "is_one_shot": False,
        },
        # 3. Same command, DIFFERENT cwd -> must NOT match
        {
            "id": 3,
            "name": "Other CWD API",
            "start_cmd": ".venv/bin/python -m uvicorn api.app:app --reload",
            "cwd": str(proj_b),
            "is_one_shot": False,
        },
        # 4. Docker Compose match
        {
            "id": 4,
            "name": "Compose Web",
            "start_cmd": "docker compose up -d web",
            "cwd": str(proj_a),
            "is_one_shot": False,
        },
        # 5. One-shot action -> skipped
        {
            "id": 5,
            "name": "One Shot",
            "start_cmd": "uvicorn backend.main:app --port 7070",
            "cwd": str(proj_a),
            "is_one_shot": True,
        },
        # 6. Hybrid chain -> skipped
        {
            "id": 6,
            "name": "Chain",
            "start_cmd": "uvicorn backend.main:app --port 7070",
            "cwd": str(proj_a),
            "is_one_shot": False,
            "steps": [{"type": "command", "command": "echo hi"}],
        },
        # 7. Protected ollama port -> must NOT match
        {
            "id": 7,
            "name": "Fake Ollama",
            "start_cmd": "python server.py --port 11434",
            "cwd": str(proj_a),
            "is_one_shot": False,
        },
    ]

    detected = match_external_actions(actions, snapshot, active_managed_action_ids=set())

    assert 1 in detected
    assert detected[1]["pid"] == 1100
    assert detected[1]["port"] == 7070
    assert detected[1]["provider"] == "terminal"
    assert detected[1]["match_reason"] == "port"

    assert 2 in detected
    assert detected[2]["pid"] == 2100
    assert detected[2]["pids"] == [2100, 2101]
    assert detected[2]["match_reason"] == "command_cwd"

    assert 3 not in detected

    assert 4 in detected
    assert detected[4]["provider"] == "docker"
    assert detected[4]["container_names"] == ["myapp-web-1"]
    assert detected[4]["port"] == 8081
    assert detected[4]["match_reason"] == "docker_compose"

    assert 5 not in detected
    assert 6 not in detected
    assert 7 not in detected


def test_end_to_end_external_detection_and_safe_stop(tmp_path: Path) -> None:
    port = _find_free_port()
    work_dir = tmp_path / "ext_svc"
    work_dir.mkdir()

    # Spawn a lightweight external TCP listener outside ProcessManager.
    server_code = (
        "import socket, time\n"
        "s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
        "s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)\n"
        f"s.bind(('127.0.0.1', {port}))\n"
        "s.listen(5)\n"
        "time.sleep(60)\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", server_code],
        cwd=str(work_dir),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        _wait_for_port(port)

        app = create_app(db_path=tmp_path / "desknit.db")
        with TestClient(app) as client:
            sec_resp = client.post("/api/sections", json={"name": "External Test"})
            assert sec_resp.status_code == 201
            section_id = sec_resp.json()["id"]

            act_resp = client.post(
                f"/api/sections/{section_id}/actions",
                json={
                    "name": "External Listener",
                    "start_cmd": f"python -m dummy_server --port {port}",
                    "cwd": str(work_dir),
                    "category": "backend",
                },
            )
            assert act_resp.status_code == 201
            action_id = act_resp.json()["id"]

            # 1. Reconcile detects the live external listener.
            rec_resp = client.post("/api/actions/reconcile")
            assert rec_resp.status_code == 200
            rec_data = rec_resp.json()
            assert rec_data["external_count"] >= 1
            ext = rec_data["external"][str(action_id)]
            assert ext["pid"] == proc.pid
            assert ext["port"] == port

            # 2. Starting an already-external action is rejected with 409.
            start_resp = client.post(f"/api/actions/{action_id}/start")
            assert start_resp.status_code == 409

            # 3. Stopping WITHOUT confirm_external returns 409 and leaves process alive.
            stop_unconfirmed = client.post(f"/api/actions/{action_id}/stop")
            assert stop_unconfirmed.status_code == 409
            detail = stop_unconfirmed.json()["detail"]
            assert detail["code"] == "external_confirmation_required"
            assert psutil.pid_exists(proc.pid)

            # 4. Section stop-all skips external actions and leaves process alive.
            stop_all_resp = client.post(f"/api/sections/{section_id}/stop-all")
            assert stop_all_resp.status_code == 200
            skipped = stop_all_resp.json()["skipped_external"]
            assert any(item["action_id"] == action_id for item in skipped)
            assert psutil.pid_exists(proc.pid)

            # 5. Stopping WITH confirm_external=True terminates process and writes audit log.
            stop_confirmed = client.post(
                f"/api/actions/{action_id}/stop",
                json={"confirm_external": True},
            )
            assert stop_confirmed.status_code == 200
            assert stop_confirmed.json()["state"] == "STOPPED"
            proc.wait(timeout=5.0)
            assert proc.poll() is not None

            logs = app.state.db.list_audit_logs(limit=20)
            assert any(entry["endpoint_or_tool"] == "stop_external_action" for entry in logs)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)
