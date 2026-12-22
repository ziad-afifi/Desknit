"""Tests for Workstream 2 Task 1: V2 prep hooks, UI modes, frozen paths, and browser fallback."""

from __future__ import annotations

import asyncio
import sqlite3
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend import config, main
from backend.db import Database
from backend.process_manager import ProcessManager


def test_migration_v6_idempotent_and_audit_caller_fields(tmp_path: Path) -> None:
    db_path = tmp_path / "desknit.db"
    db = Database(db_path)
    db.init_db()
    # Re-running init_db must stay idempotent even with v6 already applied.
    db.init_db()

    with sqlite3.connect(db_path) as conn:
        versions = {
            int(row[0]) for row in conn.execute("SELECT version FROM schema_migrations").fetchall()
        }
        columns = {
            row[1] for row in conn.execute("PRAGMA table_info(audit_logs)").fetchall()
        }

    assert 6 in versions
    assert {"caller_id", "caller_pid", "caller_cwd"}.issubset(columns)

    default_entry = db.add_audit_log("User", "/api/health")
    assert default_entry["caller_id"] is None
    assert default_entry["caller_pid"] is None
    assert default_entry["caller_cwd"] is None

    rich_entry = db.add_audit_log(
        "Local Agent",
        "list_actions",
        caller_id="agent-1",
        caller_pid=4242,
        caller_cwd="/home/dev/project",
    )
    assert rich_entry["caller_id"] == "agent-1"
    assert rich_entry["caller_pid"] == 4242
    assert rich_entry["caller_cwd"] == "/home/dev/project"

    listed = db.list_audit_logs(limit=10)
    assert listed[0]["caller_id"] == "agent-1"
    assert listed[0]["caller_pid"] == 4242
    assert listed[0]["caller_cwd"] == "/home/dev/project"
    assert listed[1]["caller_id"] is None


def test_ui_settings_defaults_validation_and_secret_rejection(tmp_path: Path) -> None:
    db = Database(tmp_path / "desknit.db")
    db.init_db()

    assert db.get_ui_settings() == {
        "ui_mode": "lite",
        "onboarding_completed": False,
        "tour_completed": False,
    }

    updated = db.update_ui_settings(
        {
            "ui_mode": "enhanced",
            "onboarding_completed": True,
            "tour_completed": True,
        }
    )
    assert updated == {
        "ui_mode": "enhanced",
        "onboarding_completed": True,
        "tour_completed": True,
    }
    assert db.get_ui_settings() == updated

    with pytest.raises(ValueError, match="ui_mode"):
        db.update_ui_settings({"ui_mode": "ultra"})

    with pytest.raises(ValueError, match="onboarding_completed"):
        db.update_ui_settings({"onboarding_completed": "yes"})

    with pytest.raises(ValueError, match="tour_completed"):
        db.update_ui_settings({"tour_completed": 1})

    with pytest.raises(ValueError, match="SecretsStore"):
        db.update_ui_settings({"api_key": "should-not-store"})


def test_ui_settings_api_and_theme_static_route(tmp_path: Path) -> None:
    app = main.create_app(
        db_path=tmp_path / "desknit.db",
        secrets_path=tmp_path / "secrets.json",
    )
    with TestClient(app) as client:
        res = client.get("/api/ui/settings")
        assert res.status_code == 200
        assert res.json() == {
            "ui_mode": "lite",
            "onboarding_completed": False,
            "tour_completed": False,
            "available_modes": ["lite", "enhanced"],
            "enhanced_theme_href": "/themes/enhanced/theme.css",
        }

        patch_res = client.patch(
            "/api/ui/settings",
            json={"ui_mode": "enhanced", "onboarding_completed": True},
        )
        assert patch_res.status_code == 200
        body = patch_res.json()
        assert body["ui_mode"] == "enhanced"
        assert body["onboarding_completed"] is True
        assert body["tour_completed"] is False

        bad_res = client.patch("/api/ui/settings", json={"ui_mode": "invalid"})
        assert bad_res.status_code == 400

        theme_res = client.get("/themes/enhanced/theme.css")
        assert theme_res.status_code == 200
        assert "placeholder" in theme_res.text

        traversal_res = client.get("/themes/..%2F..%2Fpyproject.toml")
        assert traversal_res.status_code in {400, 403, 404}


def test_process_manager_get_managed_pids(tmp_path: Path) -> None:
    async def _exercise() -> None:
        pm = ProcessManager()
        assert pm.get_managed_pids() == set()

        cmd = f'"{sys.executable}" -u -c "import time; time.sleep(30)"'
        action = {
            "id": 99,
            "name": "Sleeper",
            "start_cmd": cmd,
            "cwd": str(tmp_path),
            "is_one_shot": False,
        }
        status = await pm.start_action(action)
        pid = status["pid"]
        assert isinstance(pid, int)
        assert pm.get_managed_pids() == {pid}

        await pm.stop_action(99)
        assert pm.get_managed_pids() == set()

    asyncio.run(_exercise())


def test_frozen_bundle_root_and_bin_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_meipass = tmp_path / "meipass_bundle"
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(fake_meipass), raising=False)
    assert config.get_bundle_root() == fake_meipass

    monkeypatch.setattr(sys, "frozen", False, raising=False)
    assert config.get_bundle_root() == Path(config.__file__).resolve().parent.parent

    custom_bin = tmp_path / "custom" / "bin"
    monkeypatch.setenv("DESKNIT_BIN_DIR", str(custom_bin))
    resolved = config.get_bin_dir()
    assert resolved == custom_bin
    assert custom_bin.is_dir()


def test_launch_browser_fallback_prefers_chromium_and_falls_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spawned: list[tuple[list[str], dict[str, object]]] = []

    def _fake_which(name: str) -> str | None:
        return "/usr/bin/chromium" if name == "chromium" else None

    def _fake_popen(args: list[str], **kwargs: object) -> object:
        spawned.append((args, kwargs))
        return object()

    opened: list[str] = []
    monkeypatch.setattr(main.shutil, "which", _fake_which)
    monkeypatch.setattr(main.subprocess, "Popen", _fake_popen)
    monkeypatch.setattr(main.webbrowser, "open", lambda url: opened.append(url) or True)

    assert main._launch_browser_fallback("http://127.0.0.1:7740") is True
    assert len(spawned) == 1
    assert spawned[0][0] == ["/usr/bin/chromium", "--app=http://127.0.0.1:7740"]
    assert spawned[0][1].get("start_new_session") is True
    assert opened == []

    spawned.clear()
    monkeypatch.setattr(main.shutil, "which", lambda _name: None)
    assert main._launch_browser_fallback("http://127.0.0.1:7740") is True
    assert spawned == []
    assert opened == ["http://127.0.0.1:7740"]
