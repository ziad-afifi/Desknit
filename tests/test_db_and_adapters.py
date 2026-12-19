"""Unit tests for SQLite database layer and cross-platform OS adapters."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest

from backend.db import Database
from backend.os_adapters import LinuxAdapter, TelemetrySnapshot, WindowsAdapter


def test_init_db_migration_and_demo_seed_idempotency(tmp_path: Path) -> None:
    db_path = tmp_path / "tether.db"
    db = Database(db_path)
    db.init_db()

    with sqlite3.connect(db_path) as conn:
        versions = [
            row[0] for row in conn.execute("SELECT version FROM schema_migrations").fetchall()
        ]
    assert versions == [1, 2]

    sections = db.list_sections_with_actions()
    assert len(sections) == 1
    demo_section = sections[0]
    assert demo_section["name"] == "Demo Sandbox"
    assert len(demo_section["actions"]) == 2
    one_shot_flags = sorted(a["is_one_shot"] for a in demo_section["actions"])
    assert one_shot_flags == [False, True]

    # Deleting the demo section and re-initializing must not re-seed it.
    assert db.delete_section(demo_section["id"]) is True
    assert db.list_sections_with_actions() == []
    db.init_db()
    assert db.list_sections_with_actions() == []


def test_section_and_action_crud_and_cascade(tmp_path: Path) -> None:
    db = Database(tmp_path / "crud.db")
    db.init_db()

    sec_a = db.create_section("Alpha", description="First", is_collapsed=False)
    sec_b = db.create_section("Beta", description="Second", is_collapsed=True)
    assert db.get_section(sec_a["id"]) is not None
    assert sec_b["is_collapsed"] is True

    updated_sec = db.update_section(sec_a["id"], name="Alpha Updated", is_collapsed=True)
    assert updated_sec is not None
    assert updated_sec["name"] == "Alpha Updated"
    assert updated_sec["is_collapsed"] is True

    reordered = db.reorder_sections([sec_b["id"], sec_a["id"]])
    non_demo_ids = [s["id"] for s in reordered if s["id"] in {sec_a["id"], sec_b["id"]}]
    assert non_demo_ids == [sec_b["id"], sec_a["id"]]

    action = db.create_action(
        section_id=sec_a["id"],
        name="API Server",
        start_cmd="uvicorn app:app",
        stop_cmd="pkill uvicorn",
        cwd=str(tmp_path),
        category="backend",
        env_vars={"PORT": "8000", "DEBUG": "1"},
        status_cmd="curl -sf http://127.0.0.1:8000/health",
        is_one_shot=False,
    )
    fetched = db.get_action(action["id"])
    assert fetched is not None
    assert fetched["env_vars"] == {"PORT": "8000", "DEBUG": "1"}
    assert fetched["is_one_shot"] is False

    updated_action = db.update_action(
        action["id"],
        name="API v2",
        category="custom",
        env_vars={"ENV": "test"},
        is_one_shot=True,
    )
    assert updated_action is not None
    assert updated_action["name"] == "API v2"
    assert updated_action["category"] == "custom"
    assert updated_action["env_vars"] == {"ENV": "test"}
    assert updated_action["is_one_shot"] is True

    with pytest.raises(ValueError, match="Invalid category"):
        db.create_action(
            section_id=sec_a["id"],
            name="Bad",
            start_cmd="echo hi",
            cwd=str(tmp_path),
            category="invalid-cat",
        )

    assert len(db.list_actions(sec_a["id"])) == 1
    assert db.delete_section(sec_a["id"]) is True
    assert db.get_action(action["id"]) is None
    assert db.delete_action(999999) is False


def test_bulk_create_section_with_actions(tmp_path: Path) -> None:
    db = Database(tmp_path / "bulk.db")
    db.init_db()

    created = db.bulk_create_section_with_actions(
        name="Imported Repo",
        description="Auto-detected actions",
        actions=[
            {
                "name": "Dev Server",
                "category": "frontend",
                "start_cmd": "npm run dev",
                "cwd": str(tmp_path),
            },
            {
                "name": "Seed DB",
                "category": "seeder",
                "start_cmd": "python seed.py",
                "cwd": str(tmp_path),
                "is_one_shot": True,
            },
        ],
    )
    assert created["name"] == "Imported Repo"
    assert len(created["actions"]) == 2
    assert created["actions"][1]["is_one_shot"] is True


def test_bulk_create_rolls_back_on_invalid_action(tmp_path: Path) -> None:
    db = Database(tmp_path / "rollback.db")
    db.init_db()
    before_count = len(db.list_sections_with_actions())

    with pytest.raises(ValueError, match="Invalid category"):
        db.bulk_create_section_with_actions(
            name="Should Not Persist",
            actions=[
                {
                    "name": "Valid",
                    "category": "backend",
                    "start_cmd": "echo ok",
                    "cwd": str(tmp_path),
                },
                {
                    "name": "Invalid",
                    "category": "nope",
                    "start_cmd": "echo bad",
                    "cwd": str(tmp_path),
                },
            ],
        )

    assert len(db.list_sections_with_actions()) == before_count


def test_telemetry_ram_warning_and_sensor_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = LinuxAdapter()

    monkeypatch.setattr(psutil, "cpu_percent", lambda interval=None: 23.4)
    monkeypatch.setattr(
        psutil,
        "virtual_memory",
        lambda: SimpleNamespace(
            used=7 * 1024**3,
            total=8 * 1024**3,
            percent=85.1,
        ),
    )
    monkeypatch.setattr(
        psutil,
        "sensors_temperatures",
        lambda: {"coretemp": [SimpleNamespace(current=64.26)]},
        raising=False,
    )
    high = adapter.get_telemetry()
    assert isinstance(high, TelemetrySnapshot)
    assert high.ram_warning is True
    assert high.temperature_c == 64.3
    assert high.temperature_label == "64.3°C"
    assert high.to_dict()["ram_warning"] is True

    monkeypatch.setattr(
        psutil,
        "virtual_memory",
        lambda: SimpleNamespace(
            used=4 * 1024**3,
            total=8 * 1024**3,
            percent=85.0,
        ),
    )

    def _boom():
        raise RuntimeError("sensor read failed")

    monkeypatch.setattr(psutil, "sensors_temperatures", _boom, raising=False)
    normal = adapter.get_telemetry()
    assert normal.ram_warning is False
    assert normal.temperature_c is None
    assert normal.temperature_label == "N/A"

    monkeypatch.setattr(psutil, "sensors_temperatures", lambda: {}, raising=False)
    empty = adapter.get_telemetry()
    assert empty.temperature_c is None
    assert empty.temperature_label == "N/A"


def test_linux_and_windows_adapters_config_and_elevation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    linux = LinuxAdapter()
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    assert linux.config_dir() == tmp_path / "xdg" / "tether"
    assert linux.elevate_command(["systemctl", "restart", "docker"]) == [
        "pkexec",
        "systemctl",
        "restart",
        "docker",
    ]

    windows = WindowsAdapter()
    monkeypatch.setenv("APPDATA", str(tmp_path / "roaming"))
    assert windows.config_dir() == tmp_path / "roaming" / "tether"
    assert windows.elevate_command(["net", "start", "docker"]) == [
        "powershell",
        "-NoProfile",
        "-Command",
        "Start-Process",
        "-Verb",
        "RunAs",
        "net",
        "start",
        "docker",
    ]
