"""Unit tests for SQLite migration v3 and atomic approval queue CRUD."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from backend.config import (
    APPROVAL_EXEC_TIMEOUT_SEC,
    APPROVAL_MAX_OUTPUT_CHARS,
    ROOT_HELPER_ALL_ACTIONS,
    ROOT_HELPER_MUTATING_ACTIONS,
    ROOT_HELPER_PATH,
    ROOT_HELPER_READ_ACTIONS,
    VALID_APPROVAL_REQUESTERS,
    VALID_APPROVAL_STATUSES,
    VALID_RISK_LEVELS,
)
from backend.db import _MIGRATION_1_SQL, _MIGRATION_2_SQL, Database


def test_phase3_config_constants() -> None:
    assert VALID_APPROVAL_STATUSES == ("PENDING", "APPROVED", "REJECTED", "EXECUTED", "FAILED")
    assert VALID_RISK_LEVELS == ("medium", "high", "critical")
    assert VALID_APPROVAL_REQUESTERS == ("User", "Local Agent", "Remote Agent")
    assert APPROVAL_EXEC_TIMEOUT_SEC == 60.0
    assert APPROVAL_MAX_OUTPUT_CHARS == 16384
    assert ROOT_HELPER_PATH == Path("/usr/local/bin/desknit-root-helper")
    assert ROOT_HELPER_READ_ACTIONS == ("read-sensors", "docker-status", "apt-check-updates")
    assert ROOT_HELPER_MUTATING_ACTIONS == ("restart-docker",)
    assert ROOT_HELPER_ALL_ACTIONS == (
        "read-sensors",
        "docker-status",
        "apt-check-updates",
        "restart-docker",
    )


def test_v2_to_v3_upgrade_preserves_existing_data(tmp_path: Path) -> None:
    db_path = tmp_path / "upgrade_v2_v3.db"
    ts = "2026-01-01T00:00:00+00:00"

    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
        )
        conn.execute("CREATE TABLE app_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.executescript(_MIGRATION_1_SQL)
        conn.executescript(_MIGRATION_2_SQL)
        conn.execute("INSERT INTO schema_migrations (version, applied_at) VALUES (1, ?)", (ts,))
        conn.execute("INSERT INTO schema_migrations (version, applied_at) VALUES (2, ?)", (ts,))
        conn.execute("INSERT INTO app_meta (key, value) VALUES ('demo_seeded', '1')")
        conn.execute(
            """
            INSERT INTO sections (
                name, description, sort_order, is_collapsed, created_at, updated_at
            )
            VALUES ('Legacy Section', 'From v2', 0, 0, ?, ?)
            """,
            (ts, ts),
        )
        section_id = conn.execute(
            "SELECT id FROM sections WHERE name = 'Legacy Section'"
        ).fetchone()[0]
        conn.execute(
            """
            INSERT INTO actions (
                section_id, name, category, start_cmd, cwd, created_at, updated_at
            )
            VALUES (?, 'Legacy Action', 'custom', 'echo legacy', ?, ?, ?)
            """,
            (section_id, str(tmp_path), ts, ts),
        )
        conn.execute(
            """
            INSERT INTO chat_messages (role, content, created_at)
            VALUES ('user', 'hello from v2', ?)
            """,
            (ts,),
        )
        conn.execute(
            """
            INSERT INTO app_settings (key, value_json, updated_at)
            VALUES ('ollama_model', '"desknit-worker"', ?)
            """,
            (ts,),
        )
        conn.commit()

    db = Database(db_path)
    db.init_db()

    with sqlite3.connect(db_path) as conn:
        versions = [
            row[0]
            for row in conn.execute(
                "SELECT version FROM schema_migrations ORDER BY version ASC"
            ).fetchall()
        ]
    assert {1, 2, 3}.issubset(versions)

    sections = db.list_sections_with_actions()
    assert len(sections) == 1
    assert sections[0]["name"] == "Legacy Section"
    assert len(sections[0]["actions"]) == 1
    assert sections[0]["actions"][0]["name"] == "Legacy Action"

    messages = db.list_chat_messages()
    assert len(messages) == 1
    assert messages[0]["content"] == "hello from v2"

    settings = db.get_llm_settings()
    assert settings["ollama_model"] == "desknit-worker"


def test_approval_crud_and_validation(tmp_path: Path) -> None:
    db = Database(tmp_path / "approvals.db")
    db.init_db()

    assert db.count_pending_approvals() == 0
    assert db.get_approval_request(999) is None

    first = db.create_approval_request(
        tool_name="propose_shell_command",
        arguments={"command": "echo hi", "requires_sudo": False},
        summary="Print hi",
        reason="Test run",
        cwd=str(tmp_path),
        risk_level="medium",
        requires_sudo=False,
        requester="User",
    )
    second = db.create_approval_request(
        tool_name="delete_path",
        arguments={"path": str(tmp_path / "old")},
        summary="Delete old folder",
        risk_level="high",
        requires_sudo=False,
        requester="Local Agent",
    )

    assert first["status"] == "PENDING"
    assert first["arguments"] == {"command": "echo hi", "requires_sudo": False}
    assert first["requires_sudo"] is False
    assert first["decided_at"] is None
    assert first["executed_at"] is None

    fetched = db.get_approval_request(first["id"])
    assert fetched is not None
    assert fetched["summary"] == "Print hi"

    assert db.count_pending_approvals() == 2

    all_items = db.list_approval_requests()
    assert [item["id"] for item in all_items] == [second["id"], first["id"]]

    pending_only = db.list_approval_requests(status="PENDING", limit=1)
    assert [item["id"] for item in pending_only] == [second["id"]]

    with pytest.raises(ValueError, match="Invalid risk_level"):
        db.create_approval_request(
            tool_name="propose_shell_command",
            arguments={},
            summary="Bad risk",
            risk_level="extreme",
        )

    with pytest.raises(ValueError, match="Invalid requester"):
        db.create_approval_request(
            tool_name="propose_shell_command",
            arguments={},
            summary="Bad requester",
            requester="Unknown",
        )

    with pytest.raises(ValueError, match="Invalid approval status"):
        db.list_approval_requests(status="RUNNING")

    with pytest.raises(ValueError, match="tool_name"):
        db.create_approval_request(tool_name="  ", arguments={}, summary="Empty tool")

    with pytest.raises(ValueError, match="summary"):
        db.create_approval_request(tool_name="delete_path", arguments={}, summary="")

    with pytest.raises(ValueError, match="arguments must be a dictionary"):
        db.create_approval_request(
            tool_name="delete_path",
            arguments=["bad"],  # type: ignore[arg-type]
            summary="Bad args",
        )


def test_atomic_cas_transition_approval_status(tmp_path: Path) -> None:
    db = Database(tmp_path / "cas.db")
    db.init_db()

    req_exec = db.create_approval_request(
        tool_name="propose_shell_command",
        arguments={"command": "uname -a"},
        summary="Check kernel",
        risk_level="medium",
        requester="User",
    )
    req_rej = db.create_approval_request(
        tool_name="delete_path",
        arguments={"path": str(tmp_path / "tmp")},
        summary="Delete tmp",
        risk_level="critical",
        requester="Remote Agent",
    )
    assert db.count_pending_approvals() == 2

    approved = db.transition_approval_status(
        req_exec["id"],
        "PENDING",
        "APPROVED",
        set_decided=True,
    )
    assert approved is not None
    assert approved["status"] == "APPROVED"
    assert approved["decided_at"] is not None
    assert approved["executed_at"] is None

    # Double-approve must return None (atomic CAS prevents races).
    second_approve = db.transition_approval_status(
        req_exec["id"],
        "PENDING",
        "APPROVED",
        set_decided=True,
    )
    assert second_approve is None

    executed = db.transition_approval_status(
        req_exec["id"],
        "APPROVED",
        "EXECUTED",
        output="Linux test",
        returncode=0,
        set_executed=True,
    )
    assert executed is not None
    assert executed["status"] == "EXECUTED"
    assert executed["output"] == "Linux test"
    assert executed["returncode"] == 0
    assert executed["executed_at"] is not None

    rejected = db.transition_approval_status(
        req_rej["id"],
        "PENDING",
        "REJECTED",
        set_decided=True,
    )
    assert rejected is not None
    assert rejected["status"] == "REJECTED"
    assert rejected["decided_at"] is not None
    assert db.count_pending_approvals() == 0

    assert db.list_approval_requests(status="REJECTED")[0]["id"] == req_rej["id"]
    assert db.transition_approval_status(999999, "PENDING", "APPROVED") is None

    with pytest.raises(ValueError, match="Invalid approval status"):
        db.transition_approval_status(req_exec["id"], "INVALID", "EXECUTED")
    with pytest.raises(ValueError, match="Invalid approval status"):
        db.transition_approval_status(req_exec["id"], "EXECUTED", "INVALID")
