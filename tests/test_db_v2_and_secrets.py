"""Unit tests for Phase 2 config helpers, SQLite migration v2, chat/settings CRUD, and secrets."""

from __future__ import annotations

import os
import sqlite3
import stat
from pathlib import Path

import pytest

from backend.config import (
    MAX_PINNED_MESSAGES,
    OLLAMA_DEFAULT_BASE_URL,
    OLLAMA_DEFAULT_KEEP_ALIVE,
    OLLAMA_DEFAULT_MODEL,
    OLLAMA_DEFAULT_NUM_CTX,
    OLLAMA_DEFAULT_TEMPERATURE,
    get_secrets_path,
    get_tldr_cache_dir,
)
from backend.db import _MIGRATION_1_SQL, Database, PinLimitExceededError
from backend.secrets_store import SecretsStore, mask_secret


def test_migration_v1_to_v2_preserves_existing_data(tmp_path: Path) -> None:
    db_path = tmp_path / "upgrade.db"

    # Build a v1-only database with existing section and action rows.
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE schema_migrations (
                version INTEGER PRIMARY KEY,
                applied_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE app_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )
        conn.executescript(_MIGRATION_1_SQL)
        conn.execute(
            "INSERT INTO schema_migrations (version, applied_at) VALUES (1, '2026-01-01T00:00:00')"
        )
        conn.execute("INSERT INTO app_meta (key, value) VALUES ('demo_seeded', '1')")
        cursor = conn.execute(
            """
            INSERT INTO sections (
                name, description, sort_order, is_collapsed, created_at, updated_at
            )
            VALUES ('Existing', 'Kept across upgrade', 0, 0, '2026-01-01', '2026-01-01')
            """
        )
        section_id = cursor.lastrowid
        conn.execute(
            """
            INSERT INTO actions (
                section_id, name, category, start_cmd, cwd, env_vars, is_one_shot,
                sort_order, created_at, updated_at
            )
            VALUES (?, 'Keep Me', 'custom', 'echo ok', ?, '{}', 0, 0, '2026-01-01', '2026-01-01')
            """,
            (section_id, str(tmp_path)),
        )
        conn.commit()

    db = Database(db_path)
    db.init_db()

    with sqlite3.connect(db_path) as conn:
        versions = [
            row[0]
            for row in conn.execute(
                "SELECT version FROM schema_migrations ORDER BY version"
            ).fetchall()
        ]
    assert {1, 2}.issubset(versions)

    sections = db.list_sections_with_actions()
    assert len(sections) == 1
    assert sections[0]["name"] == "Existing"
    assert len(sections[0]["actions"]) == 1
    assert sections[0]["actions"][0]["name"] == "Keep Me"

    # Re-running init_db must be idempotent.
    db.init_db()
    with sqlite3.connect(db_path) as conn:
        versions_after = [
            row[0]
            for row in conn.execute(
                "SELECT version FROM schema_migrations ORDER BY version"
            ).fetchall()
        ]
    assert versions_after == versions


def test_chat_crud_pin_limit_rolling_buffer_and_clear(tmp_path: Path) -> None:
    db = Database(tmp_path / "chat.db")
    db.init_db()

    m1 = db.add_chat_message("user", "Hello")
    m2 = db.add_chat_message(
        "assistant",
        "Checking health",
        tool_calls=[{"name": "get_system_health", "args": {}}],
    )
    m3 = db.add_chat_message("tool", '{"cpu": 10}', tool_name="get_system_health")
    m4 = db.add_chat_message("assistant", "CPU is 10%")

    assert db.get_chat_message(m2["id"])["tool_calls"] == [
        {"name": "get_system_health", "args": {}}
    ]
    assert db.get_chat_message(m3["id"])["tool_name"] == "get_system_health"
    assert db.get_chat_message(999999) is None

    all_msgs = db.list_chat_messages(limit=10)
    assert [m["id"] for m in all_msgs] == [m1["id"], m2["id"], m3["id"], m4["id"]]
    assert [m["id"] for m in db.list_chat_messages(limit=2)] == [m3["id"], m4["id"]]

    with pytest.raises(ValueError, match="Invalid chat role"):
        db.add_chat_message("system", "Disallowed role")

    # Pin up to MAX_PINNED_MESSAGES (5).
    pinned_ids: list[int] = []
    for idx in range(MAX_PINNED_MESSAGES):
        msg = db.add_chat_message("user", f"Pinned note {idx + 1}")
        pinned = db.pin_chat_message(msg["id"])
        assert pinned is not None
        assert pinned["is_pinned"] is True
        assert pinned["pinned_at"] is not None
        pinned_ids.append(msg["id"])

    # Pinning an already-pinned message is idempotent and does not raise.
    repinned = db.pin_chat_message(pinned_ids[0])
    assert repinned is not None
    assert repinned["is_pinned"] is True
    assert db.get_pinned_count() == MAX_PINNED_MESSAGES
    assert [m["id"] for m in db.list_pinned_messages()] == pinned_ids

    # 6th pin via pin_chat_message or add_chat_message(is_pinned=True) must raise.
    overflow_msg = db.add_chat_message("user", "Too many pins")
    with pytest.raises(PinLimitExceededError, match=f"Maximum {MAX_PINNED_MESSAGES}"):
        db.pin_chat_message(overflow_msg["id"])
    with pytest.raises(PinLimitExceededError, match=f"Maximum {MAX_PINNED_MESSAGES}"):
        db.add_chat_message("assistant", "Also too many", is_pinned=True)

    assert db.pin_chat_message(999999) is None
    assert db.unpin_chat_message(999999) is None

    # Unpinning frees one slot.
    unpinned = db.unpin_chat_message(pinned_ids[0])
    assert unpinned is not None
    assert unpinned["is_pinned"] is False
    assert unpinned["pinned_at"] is None
    assert db.get_pinned_count() == MAX_PINNED_MESSAGES - 1

    newly_pinned = db.pin_chat_message(overflow_msg["id"])
    assert newly_pinned is not None
    assert newly_pinned["is_pinned"] is True
    assert db.get_pinned_count() == MAX_PINNED_MESSAGES

    # Rolling buffer returns only unpinned user/assistant messages capped to limit.
    rolling = db.get_rolling_unpinned_messages(limit=3)
    assert all(not m["is_pinned"] for m in rolling)
    assert all(m["role"] in ("user", "assistant") for m in rolling)
    assert [m["id"] for m in rolling] == [m2["id"], m4["id"], pinned_ids[0]]

    # clear_chat_messages(include_pinned=False) preserves pinned rows.
    deleted_unpinned = db.clear_chat_messages(include_pinned=False)
    assert deleted_unpinned == 5
    remaining = db.list_chat_messages(limit=50)
    assert len(remaining) == MAX_PINNED_MESSAGES
    assert all(m["is_pinned"] for m in remaining)

    deleted_all = db.clear_chat_messages(include_pinned=True)
    assert deleted_all == MAX_PINNED_MESSAGES
    assert db.list_chat_messages(limit=50) == []


def test_llm_settings_defaults_persistence_and_validation(tmp_path: Path) -> None:
    db = Database(tmp_path / "settings.db")
    db.init_db()

    defaults = db.get_llm_settings()
    assert defaults["provider_mode"] == "ollama"
    assert defaults["llm_enabled"] is True
    assert defaults["ollama_base_url"] == OLLAMA_DEFAULT_BASE_URL
    assert defaults["ollama_model"] == OLLAMA_DEFAULT_MODEL
    assert defaults["ollama_keep_alive"] == OLLAMA_DEFAULT_KEEP_ALIVE
    assert defaults["ollama_num_ctx"] == OLLAMA_DEFAULT_NUM_CTX
    assert defaults["ollama_temperature"] == OLLAMA_DEFAULT_TEMPERATURE
    assert defaults["auto_wake_for_agents"] is False
    assert defaults["external_provider_label"] == ""
    assert defaults["external_base_url"] == ""
    assert defaults["external_model_name"] == ""
    assert defaults["allowed_roots"] == [str(Path.home())]

    updated = db.update_llm_settings(
        {
            "provider_mode": "external",
            "llm_enabled": False,
            "ollama_num_ctx": 2048,
            "ollama_temperature": 0,
            "auto_wake_for_agents": True,
            "external_provider_label": "OpenRouter",
            "external_base_url": "https://openrouter.ai/api/v1",
            "external_model_name": "qwen/qwen-2.5-coder-32b-instruct",
            "allowed_roots": [str(tmp_path)],
        }
    )
    assert updated["provider_mode"] == "external"
    assert updated["llm_enabled"] is False
    assert updated["ollama_num_ctx"] == 2048
    assert updated["ollama_temperature"] == 0.0
    assert updated["auto_wake_for_agents"] is True
    assert updated["external_provider_label"] == "OpenRouter"
    assert updated["allowed_roots"] == [str(tmp_path)]

    # Secret-like keys must always be rejected.
    for forbidden in ("api_key", "external_api_key", "my_secret", "remote_token", "lan_password"):
        with pytest.raises(ValueError, match="SecretsStore"):
            db.update_llm_settings({forbidden: "super-sensitive"})

    with pytest.raises(ValueError, match="provider_mode"):
        db.update_llm_settings({"provider_mode": "invalid"})
    with pytest.raises(ValueError, match="ollama_num_ctx"):
        db.update_llm_settings({"ollama_num_ctx": 0})
    with pytest.raises(ValueError, match="ollama_temperature"):
        db.update_llm_settings({"ollama_temperature": 2.5})
    with pytest.raises(ValueError, match="allowed_roots"):
        db.update_llm_settings({"allowed_roots": ["   "]})


def test_secrets_store_crud_masking_and_permissions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secrets_path = tmp_path / "nested" / "secrets.json"
    monkeypatch.setenv("DESKNIT_SECRETS_PATH", str(secrets_path))
    assert get_secrets_path() == secrets_path
    assert secrets_path.parent.exists()

    monkeypatch.setenv("DESKNIT_TLDR_DIR", str(tmp_path / "tldr-cache"))
    assert get_tldr_cache_dir() == tmp_path / "tldr-cache"

    assert mask_secret(None) is None
    assert mask_secret("") is None
    assert mask_secret("1234") == "****"
    assert mask_secret("12345678") == "********"
    assert mask_secret("sk-1234567890abcd") == "sk-...abcd"

    store = SecretsStore()
    assert store.get_secret("external_api_key") is None
    assert store.has_secret("external_api_key") is False
    assert store.get_masked_secret("external_api_key") is None
    assert store.delete_secret("external_api_key") is False

    store.set_secret("external_api_key", "  sk-test-1234567890wxyz  ")
    assert store.has_secret("external_api_key") is True
    assert store.get_secret("external_api_key") == "sk-test-1234567890wxyz"
    assert store.get_masked_secret("external_api_key") == "sk-...wxyz"

    if os.name == "posix":
        mode = stat.S_IMODE(secrets_path.stat().st_mode)
        assert mode == 0o600

    # Setting an empty/whitespace value deletes the key.
    store.set_secret("external_api_key", "   ")
    assert store.has_secret("external_api_key") is False
    assert store.get_secret("external_api_key") is None

    # Corrupted JSON raises RuntimeError without leaking file contents.
    sentinel = "LEAK_SENTINEL_VALUE"
    secrets_path.write_text(f"{{invalid {sentinel}", encoding="utf-8")
    with pytest.raises(RuntimeError) as exc_info:
        store.get_secret("anything")
    assert sentinel not in str(exc_info.value)
