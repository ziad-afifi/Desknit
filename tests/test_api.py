"""Integration tests for Desknit FastAPI routes, WebSockets, and static serving."""

from __future__ import annotations

import http.server
import json
import os
import sys
import threading
import time
from pathlib import Path

from fastapi.testclient import TestClient

from backend.main import _configure_linux_webview_env, _wait_for_health, create_app


def _py_cmd(code: str) -> str:
    return f'"{sys.executable}" -u -c "{code}"'


def _wait_until(predicate, timeout: float = 5.0, interval: float = 0.05) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


def test_health_and_telemetry(tmp_path: Path) -> None:
    with TestClient(create_app(db_path=tmp_path / "test.db")) as client:
        health_resp = client.get("/api/health")
        assert health_resp.status_code == 200
        assert health_resp.json() == {"status": "ok", "app": "Desknit", "phase": 1}

        telemetry_resp = client.get("/api/telemetry")
        assert telemetry_resp.status_code == 200
        data = telemetry_resp.json()
        for key in (
            "cpu_percent",
            "ram_used_mb",
            "ram_total_mb",
            "ram_percent",
            "ram_warning",
            "temperature_c",
            "temperature_label",
        ):
            assert key in data


def test_seeded_sections_enriched_with_runtime(tmp_path: Path) -> None:
    with TestClient(create_app(db_path=tmp_path / "test.db")) as client:
        resp = client.get("/api/sections")
        assert resp.status_code == 200
        sections = resp.json()
        assert len(sections) == 1
        assert sections[0]["name"] == "Demo Sandbox"
        actions = sections[0]["actions"]
        assert len(actions) == 2
        for action in actions:
            assert action["runtime"]["state"] == "STOPPED"
            assert action["runtime"]["action_id"] == action["id"]


def test_section_and_action_crud_and_delete_stops_running_action(tmp_path: Path) -> None:
    with TestClient(create_app(db_path=tmp_path / "test.db")) as client:
        # Invalid section name -> 400
        bad_sec = client.post("/api/sections", json={"name": "   "})
        assert bad_sec.status_code == 400

        # Create two sections
        sec_a = client.post(
            "/api/sections",
            json={"name": "Alpha", "description": "First section"},
        )
        assert sec_a.status_code == 201
        sec_a_id = sec_a.json()["id"]
        assert sec_a.json()["actions"] == []

        sec_b = client.post("/api/sections", json={"name": "Beta"})
        assert sec_b.status_code == 201
        sec_b_id = sec_b.json()["id"]

        # Update section
        upd_sec = client.patch(
            f"/api/sections/{sec_a_id}",
            json={"name": "Alpha Updated", "is_collapsed": True},
        )
        assert upd_sec.status_code == 200
        assert upd_sec.json()["name"] == "Alpha Updated"
        assert upd_sec.json()["is_collapsed"] is True

        # Missing section -> 404
        assert client.patch("/api/sections/9999", json={"name": "Nope"}).status_code == 404
        assert client.delete("/api/sections/9999").status_code == 404

        # Reorder sections
        reorder = client.post("/api/sections/reorder", json={"section_ids": [sec_b_id, sec_a_id]})
        assert reorder.status_code == 200
        reordered_ids = [s["id"] for s in reorder.json()]
        assert reordered_ids.index(sec_b_id) < reordered_ids.index(sec_a_id)

        # Create action with invalid category -> 400
        bad_act = client.post(
            f"/api/sections/{sec_a_id}/actions",
            json={
                "name": "Bad",
                "start_cmd": "echo hi",
                "cwd": str(tmp_path),
                "category": "invalid",
            },
        )
        assert bad_act.status_code == 400

        # Create long-running action
        act = client.post(
            f"/api/sections/{sec_a_id}/actions",
            json={
                "name": "Sleeper",
                "start_cmd": _py_cmd("import time; print('alive', flush=True); time.sleep(30)"),
                "cwd": str(tmp_path),
                "category": "custom",
            },
        )
        assert act.status_code == 201
        act_id = act.json()["id"]
        assert act.json()["runtime"]["state"] == "STOPPED"

        # Update action
        upd_act = client.patch(f"/api/actions/{act_id}", json={"name": "Sleeper v2"})
        assert upd_act.status_code == 200
        assert upd_act.json()["name"] == "Sleeper v2"

        # Start and then delete while running
        start_resp = client.post(f"/api/actions/{act_id}/start")
        assert start_resp.status_code == 200
        assert start_resp.json()["state"] == "RUNNING"
        assert act_id in client.get("/api/actions/active").json()["active_action_ids"]

        del_act = client.delete(f"/api/actions/{act_id}")
        assert del_act.status_code == 200
        assert del_act.json() == {"deleted": True, "id": act_id}
        assert act_id not in client.get("/api/actions/active").json()["active_action_ids"]
        assert client.delete(f"/api/actions/{act_id}").status_code == 404

        # Add another running action and delete its parent section
        act2 = client.post(
            f"/api/sections/{sec_a_id}/actions",
            json={
                "name": "Section Child",
                "start_cmd": _py_cmd("import time; time.sleep(30)"),
                "cwd": str(tmp_path),
            },
        ).json()
        assert client.post(f"/api/actions/{act2['id']}/start").status_code == 200
        del_sec = client.delete(f"/api/sections/{sec_a_id}")
        assert del_sec.status_code == 200
        assert del_sec.json() == {"deleted": True, "id": sec_a_id}
        assert act2["id"] not in client.get("/api/actions/active").json()["active_action_ids"]


def test_one_shot_websocket_logs_and_status(tmp_path: Path) -> None:
    with TestClient(create_app(db_path=tmp_path / "test.db")) as client:
        sec_id = client.post("/api/sections", json={"name": "WS Test"}).json()["id"]
        act_id = client.post(
            f"/api/sections/{sec_id}/actions",
            json={
                "name": "Quick Echo",
                "start_cmd": _py_cmd(
                    "import time; time.sleep(0.15); print('ws-hello', flush=True); "
                    "time.sleep(0.05); print('ws-done', flush=True)"
                ),
                "cwd": str(tmp_path),
                "category": "seeder",
                "is_one_shot": True,
            },
        ).json()["id"]

        with (
            client.websocket_connect(f"/ws/logs/{act_id}") as log_ws,
            client.websocket_connect("/ws/status") as status_ws,
        ):
            backlog = log_ws.receive_json()
            assert backlog["type"] == "backlog"
            assert backlog["action_id"] == act_id

            snapshot = status_ws.receive_json()
            assert snapshot["type"] == "snapshot"

            start_resp = client.post(f"/api/actions/{act_id}/start")
            assert start_resp.status_code == 200

            seen_lines: list[str] = []
            while "ws-done" not in seen_lines:
                msg = log_ws.receive_json()
                assert msg["type"] == "log"
                seen_lines.append(msg["line"])

            assert "ws-hello" in seen_lines

            seen_states: list[str] = []
            while "SUCCESS" not in seen_states:
                event = status_ws.receive_json()
                if event.get("action_id") == act_id:
                    seen_states.append(event["state"])

            assert "RUNNING" in seen_states
            assert "SUCCESS" in seen_states


def test_duplicate_start_conflict_stop_and_clear_logs(tmp_path: Path) -> None:
    with TestClient(create_app(db_path=tmp_path / "test.db")) as client:
        sec_id = client.post("/api/sections", json={"name": "Lifecycle"}).json()["id"]
        act_id = client.post(
            f"/api/sections/{sec_id}/actions",
            json={
                "name": "Long Runner",
                "start_cmd": _py_cmd(
                    "import time; print('started-line', flush=True); time.sleep(30)"
                ),
                "cwd": str(tmp_path),
            },
        ).json()["id"]

        assert client.post(f"/api/actions/{act_id}/start").status_code == 200
        assert client.post(f"/api/actions/{act_id}/start").status_code == 409

        assert _wait_until(
            lambda: any(
                "started-line" in entry["line"]
                for entry in client.get(f"/api/actions/{act_id}/logs").json()["logs"]
            )
        )

        stop_resp = client.post(f"/api/actions/{act_id}/stop")
        assert stop_resp.status_code == 200
        assert stop_resp.json()["state"] == "STOPPED"

        logs_before = client.get(f"/api/actions/{act_id}/logs?tail=1").json()
        assert len(logs_before["logs"]) == 1

        clear_resp = client.delete(f"/api/actions/{act_id}/logs")
        assert clear_resp.status_code == 200
        assert clear_resp.json() == {"cleared": True, "action_id": act_id}
        assert client.get(f"/api/actions/{act_id}/logs").json()["logs"] == []

        # Missing cwd -> 400
        bad_cwd_id = client.post(
            f"/api/sections/{sec_id}/actions",
            json={
                "name": "Missing Dir",
                "start_cmd": "echo hi",
                "cwd": str(tmp_path / "does-not-exist"),
            },
        ).json()["id"]
        assert client.post(f"/api/actions/{bad_cwd_id}/start").status_code == 400


def test_section_run_all_and_stop_all(tmp_path: Path) -> None:
    with TestClient(create_app(db_path=tmp_path / "test.db")) as client:
        sec_id = client.post("/api/sections", json={"name": "Batch"}).json()["id"]
        for name in ("Worker 1", "Worker 2"):
            resp = client.post(
                f"/api/sections/{sec_id}/actions",
                json={
                    "name": name,
                    "start_cmd": _py_cmd("import time; time.sleep(30)"),
                    "cwd": str(tmp_path),
                },
            )
            assert resp.status_code == 201

        run_resp = client.post(f"/api/sections/{sec_id}/run-all")
        assert run_resp.status_code == 200
        assert len(run_resp.json()["results"]) == 2
        assert all(item["state"] == "RUNNING" for item in run_resp.json()["results"])

        stop_resp = client.post(f"/api/sections/{sec_id}/stop-all")
        assert stop_resp.status_code == 200
        assert len(stop_resp.json()["results"]) == 2
        assert all(item["state"] == "STOPPED" for item in stop_resp.json()["results"])


def test_repo_scan_and_import(tmp_path: Path) -> None:
    repo = tmp_path / "sample-repo"
    repo.mkdir()
    (repo / "package.json").write_text(
        json.dumps({"scripts": {"dev": "vite", "test": "vitest"}, "dependencies": {"vite": "5"}}),
        encoding="utf-8",
    )

    with TestClient(create_app(db_path=tmp_path / "test.db")) as client:
        bad_scan = client.post("/api/repo/scan", json={"path": str(tmp_path / "missing")})
        assert bad_scan.status_code == 400

        scan_resp = client.post("/api/repo/scan", json={"path": str(repo)})
        assert scan_resp.status_code == 200
        scan_data = scan_resp.json()
        assert scan_data["suggested_section_name"] == "sample-repo"
        assert len(scan_data["actions"]) >= 2

        import_resp = client.post(
            "/api/repo/import",
            json={
                "name": "Sample Repo",
                "description": "Imported from scan",
                "actions": scan_data["actions"],
            },
        )
        assert import_resp.status_code == 201
        imported = import_resp.json()
        assert imported["name"] == "Sample Repo"
        assert len(imported["actions"]) == len(scan_data["actions"])

        sections = client.get("/api/sections").json()
        assert any(s["id"] == imported["id"] for s in sections)


def test_frontend_and_static_serving_with_traversal_protection(tmp_path: Path) -> None:
    ui_dir = tmp_path / "frontend"
    (ui_dir / "css").mkdir(parents=True)
    (ui_dir / "js").mkdir(parents=True)
    (ui_dir / "index.html").write_text("<html><body>Desknit UI</body></html>", encoding="utf-8")
    (ui_dir / "css" / "app.css").write_text("body { color: #fff; }", encoding="utf-8")
    (ui_dir / "js" / "app.js").write_text("console.log('ok');", encoding="utf-8")
    secret = tmp_path / "secret.txt"
    secret.write_text("do-not-leak", encoding="utf-8")

    app = create_app(db_path=tmp_path / "test.db", frontend_dir=ui_dir)
    with TestClient(app) as client:
        index_resp = client.get("/")
        assert index_resp.status_code == 200
        assert "Desknit UI" in index_resp.text

        css_resp = client.get("/css/app.css")
        assert css_resp.status_code == 200
        assert "color: #fff" in css_resp.text

        js_resp = client.get("/js/app.js")
        assert js_resp.status_code == 200
        assert "console.log('ok')" in js_resp.text

        assert client.get("/css/missing.css").status_code == 404
        assert client.get("/css/%2e%2e/%2e%2e/secret.txt").status_code in {400, 404}
        assert client.get("/js/%2e%2e/%2e%2e/secret.txt").status_code in {400, 404}


def test_wait_for_health_bypasses_http_proxy(monkeypatch) -> None:
    class _HealthHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/api/health":
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"status":"ok"}')
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, format: str, *args) -> None:  # noqa: A002
            return

    server = http.server.HTTPServer(("127.0.0.1", 0), _HealthHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
    # Clear NO_PROXY so the test verifies ProxyHandler({}) rather than env exemptions.
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)

    try:
        _wait_for_health("127.0.0.1", port, thread, timeout=2.0)
    finally:
        server.shutdown()
        thread.join(timeout=2.0)
        server.server_close()


def test_configure_linux_webview_env(monkeypatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.delenv("WEBKIT_DISABLE_DMABUF_RENDERER", raising=False)
    _configure_linux_webview_env()
    assert os.environ.get("WEBKIT_DISABLE_DMABUF_RENDERER") == "1"

    monkeypatch.setenv("WEBKIT_DISABLE_DMABUF_RENDERER", "0")
    _configure_linux_webview_env()
    assert os.environ.get("WEBKIT_DISABLE_DMABUF_RENDERER") == "0"

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.delenv("WEBKIT_DISABLE_DMABUF_RENDERER", raising=False)
    _configure_linux_webview_env()
    assert "WEBKIT_DISABLE_DMABUF_RENDERER" not in os.environ
