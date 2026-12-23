"""SQLite database layer with migrations and CRUD for Desknit sections and actions."""

from __future__ import annotations

import json
import sqlite3
import sys
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from backend.config import (
    AUDIT_MAX_ARGS_CHARS,
    DEFAULT_TUNNEL_PROVIDER,
    DEFAULT_UI_MODE,
    MAX_PINNED_MESSAGES,
    OLLAMA_DEFAULT_BASE_URL,
    OLLAMA_DEFAULT_KEEP_ALIVE,
    OLLAMA_DEFAULT_MODEL,
    OLLAMA_DEFAULT_NUM_CTX,
    OLLAMA_DEFAULT_TEMPERATURE,
    PROJECT_ROOT,
    ROLLING_CHAT_BUFFER_SIZE,
    VALID_ACTION_CATEGORIES,
    VALID_APPROVAL_REQUESTERS,
    VALID_APPROVAL_STATUSES,
    VALID_AUDIT_CALLERS,
    VALID_AUDIT_STATUSES,
    VALID_CHAT_ROLES,
    VALID_LLM_PROVIDER_MODES,
    VALID_RISK_LEVELS,
    VALID_TUNNEL_PROVIDERS,
    VALID_UI_MODES,
)

_FORBIDDEN_SETTING_SUBSTRINGS = ("api_key", "secret", "token", "password")
_AUDIT_REDACT_SUBSTRINGS = (
    "token",
    "secret",
    "password",
    "api_key",
    "apikey",
    "authorization",
    "cookie",
    "passphrase",
)


class PinLimitExceededError(ValueError):
    """Raised when attempting to exceed MAX_PINNED_MESSAGES."""


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _require_non_empty(value: str, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string")
    return value.strip()


def _validate_category(category: str) -> str:
    if category not in VALID_ACTION_CATEGORIES:
        allowed = ", ".join(VALID_ACTION_CATEGORIES)
        raise ValueError(f"Invalid category {category!r}; expected one of: {allowed}")
    return category


def _serialize_env_vars(env_vars: dict[str, str] | None) -> str:
    if env_vars is None:
        return "{}"
    if not isinstance(env_vars, dict):
        raise ValueError("env_vars must be a dictionary of strings")
    return json.dumps({str(k): str(v) for k, v in env_vars.items()})


def _deserialize_env_vars(raw: str | None) -> dict[str, str]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    if not isinstance(parsed, dict):
        return {}
    return {str(k): str(v) for k, v in parsed.items()}


def _normalize_source_path(value: str | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("source_path must be a string or None")
    cleaned = value.strip()
    return cleaned or None


def _row_to_section(row: sqlite3.Row) -> dict[str, Any]:
    keys = row.keys()
    return {
        "id": int(row["id"]),
        "name": row["name"],
        "description": row["description"],
        "source_path": row["source_path"] if "source_path" in keys else None,
        "sort_order": int(row["sort_order"]),
        "is_collapsed": bool(row["is_collapsed"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _validate_chat_role(role: str) -> str:
    if role not in VALID_CHAT_ROLES:
        allowed = ", ".join(VALID_CHAT_ROLES)
        raise ValueError(f"Invalid chat role {role!r}; expected one of: {allowed}")
    return role


def _serialize_tool_calls(tool_calls: list[dict[str, Any]] | None) -> str | None:
    if tool_calls is None:
        return None
    if not isinstance(tool_calls, list):
        raise ValueError("tool_calls must be a list of objects or None")
    return json.dumps(tool_calls)


def _deserialize_tool_calls(raw: str | None) -> list[dict[str, Any]] | None:
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, list) else None


def _row_to_chat_message(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "role": row["role"],
        "content": row["content"],
        "tool_calls": _deserialize_tool_calls(row["tool_calls_json"]),
        "tool_name": row["tool_name"],
        "is_pinned": bool(row["is_pinned"]),
        "pinned_at": row["pinned_at"],
        "created_at": row["created_at"],
    }


def _default_llm_settings() -> dict[str, Any]:
    return {
        "provider_mode": "ollama",
        "llm_enabled": True,
        "ollama_base_url": OLLAMA_DEFAULT_BASE_URL,
        "ollama_model": OLLAMA_DEFAULT_MODEL,
        "ollama_keep_alive": OLLAMA_DEFAULT_KEEP_ALIVE,
        "ollama_num_ctx": OLLAMA_DEFAULT_NUM_CTX,
        "ollama_temperature": OLLAMA_DEFAULT_TEMPERATURE,
        "auto_wake_for_agents": False,
        "external_provider_label": "",
        "external_base_url": "",
        "external_model_name": "",
        "allowed_roots": [str(Path.home())],
    }


def _validate_approval_status(status: str) -> str:
    if status not in VALID_APPROVAL_STATUSES:
        allowed = ", ".join(VALID_APPROVAL_STATUSES)
        raise ValueError(f"Invalid approval status {status!r}; expected one of: {allowed}")
    return status


def _validate_risk_level(risk_level: str) -> str:
    if risk_level not in VALID_RISK_LEVELS:
        allowed = ", ".join(VALID_RISK_LEVELS)
        raise ValueError(f"Invalid risk_level {risk_level!r}; expected one of: {allowed}")
    return risk_level


def _validate_approval_requester(requester: str) -> str:
    if requester not in VALID_APPROVAL_REQUESTERS:
        allowed = ", ".join(VALID_APPROVAL_REQUESTERS)
        raise ValueError(f"Invalid requester {requester!r}; expected one of: {allowed}")
    return requester


def _deserialize_arguments(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _row_to_approval(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "tool_name": row["tool_name"],
        "arguments": _deserialize_arguments(row["arguments_json"]),
        "summary": row["summary"],
        "reason": row["reason"],
        "cwd": row["cwd"],
        "risk_level": row["risk_level"],
        "requires_sudo": bool(row["requires_sudo"]),
        "requester": row["requester"],
        "status": row["status"],
        "output": row["output"],
        "error": row["error"],
        "returncode": row["returncode"],
        "created_at": row["created_at"],
        "decided_at": row["decided_at"],
        "executed_at": row["executed_at"],
    }


def _validate_audit_caller(caller_identity: str) -> str:
    if caller_identity not in VALID_AUDIT_CALLERS:
        allowed = ", ".join(VALID_AUDIT_CALLERS)
        raise ValueError(f"Invalid caller_identity {caller_identity!r}; expected one of: {allowed}")
    return caller_identity


def _validate_audit_status(status: str) -> str:
    if status not in VALID_AUDIT_STATUSES:
        allowed = ", ".join(VALID_AUDIT_STATUSES)
        raise ValueError(f"Invalid audit status {status!r}; expected one of: {allowed}")
    return status


def _redact_audit_value(val: Any) -> Any:
    """Recursively mask values whose dict keys look like credentials before audit logging."""
    if isinstance(val, dict):
        redacted: dict[str, Any] = {}
        for k, v in val.items():
            key_str = str(k)
            lower_key = key_str.lower()
            if any(part in lower_key for part in _AUDIT_REDACT_SUBSTRINGS):
                redacted[key_str] = "[REDACTED]"
            else:
                redacted[key_str] = _redact_audit_value(v)
        return redacted
    if isinstance(val, (list, tuple)):
        return [_redact_audit_value(item) for item in val]
    return val


def _serialize_audit_arguments(arguments: Any) -> str:
    """Redact, JSON-serialize, and cap audit arguments while keeping stored text valid JSON."""
    safe_val = {} if arguments is None else _redact_audit_value(arguments)
    serialized = json.dumps(safe_val, default=str)
    if len(serialized) <= AUDIT_MAX_ARGS_CHARS:
        return serialized
    # Reserve room for wrapper overhead so the truncated payload remains valid JSON and <= limit.
    wrapper_overhead = len(json.dumps({"_truncated": ""}))
    keep_len = max(0, AUDIT_MAX_ARGS_CHARS - wrapper_overhead)
    prefix = serialized[:keep_len]
    wrapped = json.dumps({"_truncated": prefix})
    # JSON escaping can expand quotes/backslashes inside prefix; trim until it fits.
    while len(wrapped) > AUDIT_MAX_ARGS_CHARS and prefix:
        prefix = prefix[:-1]
        wrapped = json.dumps({"_truncated": prefix})
    return wrapped


def _default_ui_settings() -> dict[str, Any]:
    return {
        "ui_mode": DEFAULT_UI_MODE,
        "onboarding_completed": False,
        "tour_completed": False,
    }


def _row_to_audit_log(row: sqlite3.Row) -> dict[str, Any]:
    keys = row.keys()
    return {
        "id": int(row["id"]),
        "created_at": row["created_at"],
        "caller_identity": row["caller_identity"],
        "token_scope": row["token_scope"],
        "client_ip": row["client_ip"],
        "endpoint_or_tool": row["endpoint_or_tool"],
        "arguments_json": row["arguments_json"],
        "status": row["status"],
        "detail": row["detail"],
        # V2 prep metadata columns added in migration v6; default to None on older rows/schemas.
        "caller_id": row["caller_id"] if "caller_id" in keys else None,
        "caller_pid": row["caller_pid"] if "caller_pid" in keys else None,
        "caller_cwd": row["caller_cwd"] if "caller_cwd" in keys else None,
    }


def _row_to_lan_session(row: sqlite3.Row) -> dict[str, Any]:
    # Intentionally omit session_id_hash from all returned session dictionaries.
    return {
        "id": int(row["id"]),
        "username": row["username"],
        "client_ip": row["client_ip"],
        "user_agent": row["user_agent"],
        "created_at": row["created_at"],
        "last_seen_at": row["last_seen_at"],
        "expires_at": row["expires_at"],
        "revoked_at": row["revoked_at"],
    }


def _validate_steps(steps: list[dict[str, Any]] | None) -> list[dict[str, Any]] | None:
    """Validate and normalize hybrid chain steps; return None for single-command actions."""
    if steps is None or (isinstance(steps, list) and len(steps) == 0):
        return None
    if not isinstance(steps, list):
        raise ValueError("steps must be a list of step objects or None")

    normalized: list[dict[str, Any]] = []
    for idx, item in enumerate(steps):
        if not isinstance(item, dict):
            raise ValueError(f"step[{idx}] must be an object")
        step_type = item.get("type")
        if step_type == "action":
            action_id = item.get("action_id")
            # Reject booleans explicitly because isinstance(True, int) is True in Python.
            if isinstance(action_id, bool) or not isinstance(action_id, int) or action_id <= 0:
                raise ValueError(f"step[{idx}].action_id must be a positive integer")
            normalized.append({"type": "action", "action_id": int(action_id)})
        elif step_type == "command":
            command = item.get("command")
            if not isinstance(command, str) or not command.strip():
                raise ValueError(f"step[{idx}].command must be a non-empty string")
            raw_label = item.get("label", "")
            if raw_label is None:
                label = ""
            elif isinstance(raw_label, str):
                label = raw_label
            else:
                raise ValueError(f"step[{idx}].label must be a string")
            raw_cwd = item.get("cwd")
            if raw_cwd is None:
                clean_cwd: str | None = None
            elif isinstance(raw_cwd, str):
                clean_cwd = raw_cwd.strip() or None
            else:
                raise ValueError(f"step[{idx}].cwd must be a string or None")
            raw_env = item.get("env_vars")
            if raw_env is None:
                clean_env: dict[str, str] = {}
            elif isinstance(raw_env, dict):
                clean_env = {str(k): str(v) for k, v in raw_env.items()}
            else:
                raise ValueError(f"step[{idx}].env_vars must be a dictionary of strings")
            normalized.append(
                {
                    "type": "command",
                    "label": label,
                    "command": command.strip(),
                    "cwd": clean_cwd,
                    "env_vars": clean_env,
                }
            )
        else:
            raise ValueError(
                f"step[{idx}].type must be 'action' or 'command', got {step_type!r}"
            )
    return normalized


def _deserialize_steps(raw: str | None) -> list[dict[str, Any]] | None:
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, list) or len(parsed) == 0:
        return None
    return parsed


def _row_to_action(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "section_id": int(row["section_id"]),
        "name": row["name"],
        "category": row["category"],
        "start_cmd": row["start_cmd"],
        "stop_cmd": row["stop_cmd"],
        "cwd": row["cwd"],
        "env_vars": _deserialize_env_vars(row["env_vars"]),
        "status_cmd": row["status_cmd"],
        "is_one_shot": bool(row["is_one_shot"]),
        "sort_order": int(row["sort_order"]),
        "steps": _deserialize_steps(row["steps_json"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _build_demo_ticker_cmd() -> str:
    script = (
        "import signal, time; "
        "running = True; "
        "stop = lambda *_: globals().update(running=False); "
        "signal.signal(signal.SIGTERM, stop); "
        "signal.signal(signal.SIGINT, stop); "
        "i = 0; "
        "print('\\033[36m[demo] Live Ticker started\\033[0m', flush=True); "
        "exec('while running:\\n i += 1\\n "
        "print(f\"\\\\033[32m[{time.strftime(\\'%H:%M:%S\\')}]\\\\033[0m "
        "heartbeat #{i}\", flush=True)\\n time.sleep(1.0)'); "
        "print('\\033[33m[demo] Live Ticker stopped cleanly\\033[0m', flush=True)"
    )
    return f'"{sys.executable}" -u -c "{script.replace(chr(34), chr(92) + chr(34))}"'


def _build_demo_seeder_cmd() -> str:
    script = (
        "import time; "
        "steps = ['Connecting to mock store', 'Creating schema', 'Inserting users', "
        "'Inserting sample projects', 'Seed complete!']; "
        "[print(f'\\033[34m[{i}/5]\\033[0m {msg}', flush=True) or time.sleep(0.35) "
        "for i, msg in enumerate(steps, 1)]"
    )
    return f'"{sys.executable}" -u -c "{script}"'


_MIGRATION_1_SQL = """
CREATE TABLE IF NOT EXISTS sections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    sort_order INTEGER NOT NULL DEFAULT 0,
    is_collapsed INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    section_id INTEGER NOT NULL REFERENCES sections(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'custom',
    start_cmd TEXT NOT NULL,
    stop_cmd TEXT,
    cwd TEXT NOT NULL,
    env_vars TEXT NOT NULL DEFAULT '{}',
    status_cmd TEXT,
    is_one_shot INTEGER NOT NULL DEFAULT 0,
    sort_order INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_actions_section_sort
    ON actions(section_id, sort_order, id);
"""

_MIGRATION_2_SQL = """
CREATE TABLE IF NOT EXISTS chat_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    role TEXT NOT NULL,
    content TEXT NOT NULL DEFAULT '',
    tool_calls_json TEXT,
    tool_name TEXT,
    is_pinned INTEGER NOT NULL DEFAULT 0,
    pinned_at TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_chat_messages_pinned
    ON chat_messages(is_pinned, pinned_at, id);

CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

_MIGRATION_3_SQL = """
CREATE TABLE IF NOT EXISTS approval_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tool_name TEXT NOT NULL,
    arguments_json TEXT NOT NULL DEFAULT '{}',
    summary TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    cwd TEXT,
    risk_level TEXT NOT NULL DEFAULT 'medium',
    requires_sudo INTEGER NOT NULL DEFAULT 0,
    requester TEXT NOT NULL DEFAULT 'User',
    status TEXT NOT NULL DEFAULT 'PENDING',
    output TEXT,
    error TEXT,
    returncode INTEGER,
    created_at TEXT NOT NULL,
    decided_at TEXT,
    executed_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_approval_requests_status_created
    ON approval_requests(status, created_at DESC, id DESC);
"""

_MIGRATION_4_SQL = """
CREATE TABLE IF NOT EXISTS audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    caller_identity TEXT NOT NULL,
    token_scope TEXT NOT NULL DEFAULT 'local',
    client_ip TEXT NOT NULL DEFAULT '',
    endpoint_or_tool TEXT NOT NULL,
    arguments_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'ok',
    detail TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_audit_logs_created
    ON audit_logs(created_at DESC, id DESC);

CREATE INDEX IF NOT EXISTS idx_audit_logs_caller_status
    ON audit_logs(caller_identity, status);

CREATE TABLE IF NOT EXISTS lan_sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id_hash TEXT NOT NULL UNIQUE,
    username TEXT NOT NULL,
    client_ip TEXT NOT NULL DEFAULT '',
    user_agent TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    revoked_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_lan_sessions_hash
    ON lan_sessions(session_id_hash);
"""


class Database:
    """Thin typed wrapper around stdlib sqlite3 for Desknit persistence."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)

    @contextmanager
    def _connect(self):
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def init_db(self) -> None:
        """Create metadata tables, apply pending migrations, and seed demo data once."""
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version INTEGER PRIMARY KEY,
                    applied_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS app_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )
            applied = {
                int(row["version"])
                for row in conn.execute("SELECT version FROM schema_migrations").fetchall()
            }
            if 1 not in applied:
                conn.executescript(_MIGRATION_1_SQL)
                conn.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                    (1, _utc_now_iso()),
                )
            if 2 not in applied:
                conn.executescript(_MIGRATION_2_SQL)
                conn.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                    (2, _utc_now_iso()),
                )
            if 3 not in applied:
                conn.executescript(_MIGRATION_3_SQL)
                conn.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                    (3, _utc_now_iso()),
                )
            if 4 not in applied:
                conn.executescript(_MIGRATION_4_SQL)
                conn.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                    (4, _utc_now_iso()),
                )
            if 5 not in applied:
                # Guard ALTER TABLE idempotently in case steps_json already exists.
                columns = {
                    row["name"]
                    for row in conn.execute("PRAGMA table_info(actions)").fetchall()
                }
                if "steps_json" not in columns:
                    conn.execute("ALTER TABLE actions ADD COLUMN steps_json TEXT;")
                conn.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                    (5, _utc_now_iso()),
                )
            if 6 not in applied:
                # Guard each ALTER TABLE idempotently so partially migrated DBs heal cleanly.
                audit_columns = {
                    row["name"]
                    for row in conn.execute("PRAGMA table_info(audit_logs)").fetchall()
                }
                for col_name, col_type in (
                    ("caller_id", "TEXT"),
                    ("caller_pid", "INTEGER"),
                    ("caller_cwd", "TEXT"),
                ):
                    if col_name not in audit_columns:
                        conn.execute(
                            f"ALTER TABLE audit_logs ADD COLUMN {col_name} {col_type};"
                        )
                conn.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                    (6, _utc_now_iso()),
                )
            if 7 not in applied:
                section_columns = {
                    row["name"]
                    for row in conn.execute("PRAGMA table_info(sections)").fetchall()
                }
                if "source_path" not in section_columns:
                    conn.execute("ALTER TABLE sections ADD COLUMN source_path TEXT;")
                # Backfill legacy imported sections so Rescan & conflict detection work.
                legacy_rows = conn.execute(
                    """
                    SELECT id, description FROM sections
                    WHERE source_path IS NULL AND description LIKE 'Imported from %'
                    """
                ).fetchall()
                prefix = "Imported from "
                for row in legacy_rows:
                    desc = str(row["description"] or "")
                    if desc.startswith(prefix):
                        parsed_path = desc[len(prefix) :].strip()
                        if parsed_path:
                            conn.execute(
                                "UPDATE sections SET source_path = ? WHERE id = ?",
                                (parsed_path, int(row["id"])),
                            )
                conn.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                    (7, _utc_now_iso()),
                )

            self._seed_demo_if_needed(conn)

    def _seed_demo_if_needed(self, conn: sqlite3.Connection) -> None:
        seeded = conn.execute(
            "SELECT value FROM app_meta WHERE key = 'demo_seeded'"
        ).fetchone()
        if seeded is not None:
            return

        section_count = int(
            conn.execute("SELECT COUNT(*) AS cnt FROM sections").fetchone()["cnt"]
        )
        if section_count > 0:
            conn.execute(
                "INSERT INTO app_meta (key, value) VALUES ('demo_seeded', '1')"
            )
            return

        now = _utc_now_iso()
        cursor = conn.execute(
            """
            INSERT INTO sections (
                name, description, sort_order, is_collapsed, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                "Demo Sandbox",
                "Safe local demo actions to test live logs, Run/Off, and one-shot completion.",
                0,
                0,
                now,
                now,
            ),
        )
        section_id = int(cursor.lastrowid)

        demo_actions = [
            (
                section_id,
                "Live Ticker (Demo)",
                "custom",
                _build_demo_ticker_cmd(),
                None,
                str(PROJECT_ROOT),
                "{}",
                None,
                0,
                0,
                now,
                now,
            ),
            (
                section_id,
                "Mock Data Seeder (One-Shot)",
                "seeder",
                _build_demo_seeder_cmd(),
                None,
                str(PROJECT_ROOT),
                "{}",
                None,
                1,
                1,
                now,
                now,
            ),
        ]
        conn.executemany(
            """
            INSERT INTO actions (
                section_id, name, category, start_cmd, stop_cmd, cwd,
                env_vars, status_cmd, is_one_shot, sort_order, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            demo_actions,
        )
        conn.execute("INSERT INTO app_meta (key, value) VALUES ('demo_seeded', '1')")

    def list_sections_with_actions(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            section_rows = conn.execute(
                "SELECT * FROM sections ORDER BY sort_order ASC, id ASC"
            ).fetchall()
            action_rows = conn.execute(
                "SELECT * FROM actions ORDER BY section_id ASC, sort_order ASC, id ASC"
            ).fetchall()

        actions_by_section: dict[int, list[dict[str, Any]]] = {}
        for row in action_rows:
            action = _row_to_action(row)
            actions_by_section.setdefault(action["section_id"], []).append(action)

        sections: list[dict[str, Any]] = []
        for row in section_rows:
            section = _row_to_section(row)
            section["actions"] = actions_by_section.get(section["id"], [])
            sections.append(section)
        return sections

    def get_section(self, section_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM sections WHERE id = ?", (section_id,)
            ).fetchone()
        return _row_to_section(row) if row else None

    def create_section(
        self,
        name: str,
        description: str = "",
        sort_order: int | None = None,
        is_collapsed: bool = False,
        source_path: str | None = None,
    ) -> dict[str, Any]:
        clean_name = _require_non_empty(name, "name")
        clean_source_path = _normalize_source_path(source_path)
        now = _utc_now_iso()
        with self._connect() as conn:
            if sort_order is None:
                max_row = conn.execute(
                    "SELECT COALESCE(MAX(sort_order), -1) AS max_order FROM sections"
                ).fetchone()
                sort_order = int(max_row["max_order"]) + 1
            cursor = conn.execute(
                """
                INSERT INTO sections (
                    name, description, source_path, sort_order, is_collapsed,
                    created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    clean_name,
                    description,
                    clean_source_path,
                    int(sort_order),
                    int(bool(is_collapsed)),
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM sections WHERE id = ?", (cursor.lastrowid,)
            ).fetchone()
        return _row_to_section(row)

    def update_section(self, section_id: int, **fields: Any) -> dict[str, Any] | None:
        allowed = {"name", "description", "source_path", "sort_order", "is_collapsed"}
        updates: dict[str, Any] = {}
        for key, value in fields.items():
            if key not in allowed:
                continue
            if key == "name":
                updates[key] = _require_non_empty(value, "name")
            elif key == "source_path":
                updates[key] = _normalize_source_path(value)
            elif key == "is_collapsed":
                updates[key] = int(bool(value))
            elif key == "sort_order":
                updates[key] = int(value)
            else:
                updates[key] = value

        with self._connect() as conn:
            existing = conn.execute(
                "SELECT * FROM sections WHERE id = ?", (section_id,)
            ).fetchone()
            if existing is None:
                return None
            if not updates:
                return _row_to_section(existing)
            updates["updated_at"] = _utc_now_iso()
            assignments = ", ".join(f"{col} = ?" for col in updates)
            values = [*updates.values(), section_id]
            conn.execute(f"UPDATE sections SET {assignments} WHERE id = ?", values)
            row = conn.execute(
                "SELECT * FROM sections WHERE id = ?", (section_id,)
            ).fetchone()
        return _row_to_section(row)

    def delete_section(self, section_id: int) -> bool:
        with self._connect() as conn:
            cursor = conn.execute("DELETE FROM sections WHERE id = ?", (section_id,))
            return cursor.rowcount > 0

    def reorder_sections(self, section_ids: list[int]) -> list[dict[str, Any]]:
        now = _utc_now_iso()
        with self._connect() as conn:
            for order, section_id in enumerate(section_ids):
                conn.execute(
                    "UPDATE sections SET sort_order = ?, updated_at = ? WHERE id = ?",
                    (order, now, int(section_id)),
                )
        return self.list_sections_with_actions()

    def list_actions(self, section_id: int | None = None) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if section_id is None:
                rows = conn.execute(
                    "SELECT * FROM actions ORDER BY section_id ASC, sort_order ASC, id ASC"
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM actions WHERE section_id = ? ORDER BY sort_order ASC, id ASC",
                    (section_id,),
                ).fetchall()
        return [_row_to_action(row) for row in rows]

    def get_action(self, action_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM actions WHERE id = ?", (action_id,)
            ).fetchone()
        return _row_to_action(row) if row else None

    def create_action(
        self,
        section_id: int,
        name: str,
        start_cmd: str,
        cwd: str,
        category: str = "custom",
        stop_cmd: str | None = None,
        env_vars: dict[str, str] | None = None,
        status_cmd: str | None = None,
        is_one_shot: bool = False,
        sort_order: int | None = None,
        steps: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        clean_name = _require_non_empty(name, "name")
        clean_steps = _validate_steps(steps)
        if clean_steps is not None:
            # Auto-fill summary for NOT NULL start_cmd when callers omit it for a chain.
            if isinstance(start_cmd, str) and start_cmd.strip():
                clean_start_cmd = start_cmd.strip()
            else:
                clean_start_cmd = f"Chain ({len(clean_steps)} steps)"
            steps_json: str | None = json.dumps(clean_steps)
        else:
            clean_start_cmd = _require_non_empty(start_cmd, "start_cmd")
            steps_json = None
        clean_cwd = _require_non_empty(cwd, "cwd")
        clean_category = _validate_category(category)
        env_json = _serialize_env_vars(env_vars)
        now = _utc_now_iso()

        with self._connect() as conn:
            if sort_order is None:
                max_row = conn.execute(
                    "SELECT COALESCE(MAX(sort_order), -1) AS max_order "
                    "FROM actions WHERE section_id = ?",
                    (section_id,),
                ).fetchone()
                sort_order = int(max_row["max_order"]) + 1
            cursor = conn.execute(
                """
                INSERT INTO actions (
                    section_id, name, category, start_cmd, stop_cmd, cwd,
                    env_vars, status_cmd, is_one_shot, sort_order, steps_json,
                    created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(section_id),
                    clean_name,
                    clean_category,
                    clean_start_cmd,
                    stop_cmd,
                    clean_cwd,
                    env_json,
                    status_cmd,
                    int(bool(is_one_shot)),
                    int(sort_order),
                    steps_json,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM actions WHERE id = ?", (cursor.lastrowid,)
            ).fetchone()
        return _row_to_action(row)

    def update_action(self, action_id: int, **fields: Any) -> dict[str, Any] | None:
        allowed = {
            "section_id",
            "name",
            "category",
            "start_cmd",
            "stop_cmd",
            "cwd",
            "env_vars",
            "status_cmd",
            "is_one_shot",
            "sort_order",
            "steps",
        }
        has_steps_field = "steps" in fields
        clean_steps: list[dict[str, Any]] | None = None
        if has_steps_field:
            clean_steps = _validate_steps(fields["steps"])
            if clean_steps is not None:
                for step in clean_steps:
                    if step["type"] == "action" and step["action_id"] == int(action_id):
                        raise ValueError("A chain cannot reference itself")

        updates: dict[str, Any] = {}
        for key, value in fields.items():
            if key not in allowed:
                continue
            if key == "steps":
                updates["steps_json"] = (
                    json.dumps(clean_steps) if clean_steps is not None else None
                )
            elif key == "start_cmd":
                is_blank = value is None or (isinstance(value, str) and not value.strip())
                if clean_steps is not None and is_blank:
                    updates[key] = f"Chain ({len(clean_steps)} steps)"
                else:
                    updates[key] = _require_non_empty(value, key)
            elif key in {"name", "cwd"}:
                updates[key] = _require_non_empty(value, key)
            elif key == "category":
                updates[key] = _validate_category(value)
            elif key == "env_vars":
                updates[key] = _serialize_env_vars(value)
            elif key == "is_one_shot":
                updates[key] = int(bool(value))
            elif key in {"section_id", "sort_order"}:
                updates[key] = int(value)
            else:
                updates[key] = value

        with self._connect() as conn:
            existing = conn.execute(
                "SELECT * FROM actions WHERE id = ?", (action_id,)
            ).fetchone()
            if existing is None:
                return None
            if has_steps_field and clean_steps is None:
                effective_start_cmd = updates.get("start_cmd", existing["start_cmd"])
                _require_non_empty(effective_start_cmd, "start_cmd")
            if not updates:
                return _row_to_action(existing)
            updates["updated_at"] = _utc_now_iso()
            assignments = ", ".join(f"{col} = ?" for col in updates)
            values = [*updates.values(), action_id]
            conn.execute(f"UPDATE actions SET {assignments} WHERE id = ?", values)
            row = conn.execute(
                "SELECT * FROM actions WHERE id = ?", (action_id,)
            ).fetchone()
        return _row_to_action(row)

    def delete_action(self, action_id: int) -> bool:
        with self._connect() as conn:
            cursor = conn.execute("DELETE FROM actions WHERE id = ?", (action_id,))
            return cursor.rowcount > 0

    def bulk_create_section_with_actions(
        self,
        name: str,
        actions: list[dict[str, Any]],
        description: str = "",
        source_path: str | None = None,
    ) -> dict[str, Any]:
        clean_section_name = _require_non_empty(name, "name")
        clean_source_path = _normalize_source_path(source_path)
        now = _utc_now_iso()
        with self._connect() as conn:
            max_row = conn.execute(
                "SELECT COALESCE(MAX(sort_order), -1) AS max_order FROM sections"
            ).fetchone()
            section_sort_order = int(max_row["max_order"]) + 1
            cursor = conn.execute(
                """
                INSERT INTO sections (
                    name, description, source_path, sort_order, is_collapsed,
                    created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    clean_section_name,
                    description,
                    clean_source_path,
                    section_sort_order,
                    0,
                    now,
                    now,
                ),
            )
            section_id = int(cursor.lastrowid)

            for index, spec in enumerate(actions):
                clean_name = _require_non_empty(spec.get("name", ""), "name")
                clean_start_cmd = _require_non_empty(spec.get("start_cmd", ""), "start_cmd")
                clean_cwd = _require_non_empty(spec.get("cwd", ""), "cwd")
                clean_category = _validate_category(spec.get("category", "custom"))
                env_json = _serialize_env_vars(spec.get("env_vars"))
                conn.execute(
                    """
                    INSERT INTO actions (
                        section_id, name, category, start_cmd, stop_cmd, cwd,
                        env_vars, status_cmd, is_one_shot, sort_order, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        section_id,
                        clean_name,
                        clean_category,
                        clean_start_cmd,
                        spec.get("stop_cmd"),
                        clean_cwd,
                        env_json,
                        spec.get("status_cmd"),
                        int(bool(spec.get("is_one_shot", False))),
                        int(spec.get("sort_order", index)),
                        now,
                        now,
                    ),
                )

            section_row = conn.execute(
                "SELECT * FROM sections WHERE id = ?", (section_id,)
            ).fetchone()
            action_rows = conn.execute(
                "SELECT * FROM actions WHERE section_id = ? ORDER BY sort_order ASC, id ASC",
                (section_id,),
            ).fetchall()

        section = _row_to_section(section_row)
        section["actions"] = [_row_to_action(row) for row in action_rows]
        return section

    def _validate_bulk_action_spec(
        self, spec: dict[str, Any], default_sort_order: int
    ) -> dict[str, Any]:
        if not isinstance(spec, dict):
            raise ValueError("Each action must be an object")
        return {
            "name": _require_non_empty(spec.get("name", ""), "name"),
            "start_cmd": _require_non_empty(spec.get("start_cmd", ""), "start_cmd"),
            "cwd": _require_non_empty(spec.get("cwd", ""), "cwd"),
            "category": _validate_category(spec.get("category", "custom")),
            "stop_cmd": spec.get("stop_cmd"),
            "env_json": _serialize_env_vars(spec.get("env_vars")),
            "status_cmd": spec.get("status_cmd"),
            "is_one_shot": int(bool(spec.get("is_one_shot", False))),
            "sort_order": int(spec.get("sort_order", default_sort_order)),
        }

    def validate_bulk_actions(self, actions: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Validate a batch of action payloads without mutating the database."""
        return [
            self._validate_bulk_action_spec(spec, idx)
            for idx, spec in enumerate(actions)
        ]

    def append_actions_to_section(
        self,
        section_id: int,
        actions: list[dict[str, Any]],
        *,
        source_path: str | None = None,
    ) -> tuple[dict[str, Any] | None, int]:
        """Atomically append only non-duplicate actions to an existing section."""
        # Lazy import avoids importing scanner parsers when only Database is needed.
        from backend.repo_scanner import action_dedup_key

        clean_source_path = _normalize_source_path(source_path)
        now = _utc_now_iso()

        with self._connect() as conn:
            section_row = conn.execute(
                "SELECT * FROM sections WHERE id = ?", (section_id,)
            ).fetchone()
            if section_row is None:
                return None, 0

            existing_rows = conn.execute(
                "SELECT * FROM actions WHERE section_id = ? ORDER BY sort_order ASC, id ASC",
                (section_id,),
            ).fetchall()
            seen_keys = {action_dedup_key(_row_to_action(row)) for row in existing_rows}
            next_sort_order = (
                max((int(row["sort_order"]) for row in existing_rows), default=-1) + 1
            )

            added_count = 0
            for spec in actions:
                key = action_dedup_key(spec)
                if key in seen_keys:
                    continue
                validated = self._validate_bulk_action_spec(spec, next_sort_order)
                seen_keys.add(key)
                conn.execute(
                    """
                    INSERT INTO actions (
                        section_id, name, category, start_cmd, stop_cmd, cwd,
                        env_vars, status_cmd, is_one_shot, sort_order, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        int(section_id),
                        validated["name"],
                        validated["category"],
                        validated["start_cmd"],
                        validated["stop_cmd"],
                        validated["cwd"],
                        validated["env_json"],
                        validated["status_cmd"],
                        validated["is_one_shot"],
                        next_sort_order,
                        now,
                        now,
                    ),
                )
                next_sort_order += 1
                added_count += 1

            # Backfill source_path only if the section doesn't already have one linked.
            current_source = section_row["source_path"]
            if clean_source_path and not current_source:
                conn.execute(
                    "UPDATE sections SET source_path = ?, updated_at = ? WHERE id = ?",
                    (clean_source_path, now, int(section_id)),
                )
            elif added_count > 0:
                conn.execute(
                    "UPDATE sections SET updated_at = ? WHERE id = ?",
                    (now, int(section_id)),
                )

            updated_section_row = conn.execute(
                "SELECT * FROM sections WHERE id = ?", (section_id,)
            ).fetchone()
            action_rows = conn.execute(
                "SELECT * FROM actions WHERE section_id = ? ORDER BY sort_order ASC, id ASC",
                (section_id,),
            ).fetchall()

        section = _row_to_section(updated_section_row)
        section["actions"] = [_row_to_action(row) for row in action_rows]
        return section, added_count

    def replace_section_actions(
        self,
        section_id: int,
        actions: list[dict[str, Any]],
        *,
        name: str | None = None,
        description: str | None = None,
        source_path: str | None = None,
    ) -> dict[str, Any] | None:
        """Atomically replace all actions in a section after validating every incoming item."""
        clean_name = _require_non_empty(name, "name") if name is not None else None
        clean_source_path = (
            _normalize_source_path(source_path) if source_path is not None else None
        )
        # Validate all incoming actions before opening a destructive DELETE transaction.
        validated_actions = [
            self._validate_bulk_action_spec(spec, idx)
            for idx, spec in enumerate(actions)
        ]
        now = _utc_now_iso()

        with self._connect() as conn:
            existing = conn.execute(
                "SELECT * FROM sections WHERE id = ?", (section_id,)
            ).fetchone()
            if existing is None:
                return None

            conn.execute("DELETE FROM actions WHERE section_id = ?", (section_id,))
            for idx, validated in enumerate(validated_actions):
                conn.execute(
                    """
                    INSERT INTO actions (
                        section_id, name, category, start_cmd, stop_cmd, cwd,
                        env_vars, status_cmd, is_one_shot, sort_order, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        int(section_id),
                        validated["name"],
                        validated["category"],
                        validated["start_cmd"],
                        validated["stop_cmd"],
                        validated["cwd"],
                        validated["env_json"],
                        validated["status_cmd"],
                        validated["is_one_shot"],
                        idx,
                        now,
                        now,
                    ),
                )

            updates: dict[str, Any] = {"updated_at": now}
            if clean_name is not None:
                updates["name"] = clean_name
            if description is not None:
                updates["description"] = description
            if source_path is not None:
                updates["source_path"] = clean_source_path
            assignments = ", ".join(f"{col} = ?" for col in updates)
            conn.execute(
                f"UPDATE sections SET {assignments} WHERE id = ?",
                [*updates.values(), int(section_id)],
            )

            section_row = conn.execute(
                "SELECT * FROM sections WHERE id = ?", (section_id,)
            ).fetchone()
            action_rows = conn.execute(
                "SELECT * FROM actions WHERE section_id = ? ORDER BY sort_order ASC, id ASC",
                (section_id,),
            ).fetchall()

        section = _row_to_section(section_row)
        section["actions"] = [_row_to_action(row) for row in action_rows]
        return section

    # --- Chat Messages & Pinned Memory (Phase 2) ---

    def add_chat_message(
        self,
        role: str,
        content: str,
        tool_calls: list[dict[str, Any]] | None = None,
        tool_name: str | None = None,
        is_pinned: bool = False,
    ) -> dict[str, Any]:
        """Insert a chat message, enforcing role validation and the pinned message cap."""
        clean_role = _validate_chat_role(role)
        if not isinstance(content, str):
            raise ValueError("content must be a string")
        tool_calls_json = _serialize_tool_calls(tool_calls)
        now = _utc_now_iso()

        with self._connect() as conn:
            if is_pinned:
                pinned_count = int(
                    conn.execute(
                        "SELECT COUNT(*) AS cnt FROM chat_messages WHERE is_pinned = 1"
                    ).fetchone()["cnt"]
                )
                if pinned_count >= MAX_PINNED_MESSAGES:
                    raise PinLimitExceededError(
                        f"Maximum {MAX_PINNED_MESSAGES} pinned messages allowed"
                    )
            pinned_at = now if is_pinned else None
            cursor = conn.execute(
                """
                INSERT INTO chat_messages (
                    role, content, tool_calls_json, tool_name, is_pinned, pinned_at, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    clean_role,
                    content,
                    tool_calls_json,
                    tool_name,
                    int(bool(is_pinned)),
                    pinned_at,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM chat_messages WHERE id = ?", (cursor.lastrowid,)
            ).fetchone()
        return _row_to_chat_message(row)

    def get_chat_message(self, message_id: int) -> dict[str, Any] | None:
        """Fetch a single chat message by ID."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM chat_messages WHERE id = ?", (message_id,)
            ).fetchone()
        return _row_to_chat_message(row) if row else None

    def list_chat_messages(self, limit: int = 100) -> list[dict[str, Any]]:
        """Return up to `limit` most recent chat messages in chronological order."""
        if limit <= 0:
            return []
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM (
                    SELECT * FROM chat_messages ORDER BY id DESC LIMIT ?
                )
                ORDER BY id ASC
                """,
                (int(limit),),
            ).fetchall()
        return [_row_to_chat_message(row) for row in rows]

    def list_pinned_messages(self) -> list[dict[str, Any]]:
        """Return all pinned chat messages ordered by pin time then ID."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM chat_messages WHERE is_pinned = 1 ORDER BY pinned_at ASC, id ASC"
            ).fetchall()
        return [_row_to_chat_message(row) for row in rows]

    def get_pinned_count(self) -> int:
        """Return the number of currently pinned chat messages."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM chat_messages WHERE is_pinned = 1"
            ).fetchone()
        return int(row["cnt"])

    def get_rolling_unpinned_messages(
        self, limit: int = ROLLING_CHAT_BUFFER_SIZE
    ) -> list[dict[str, Any]]:
        """Return the last `limit` unpinned user/assistant messages in chronological order."""
        if limit <= 0:
            return []
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM (
                    SELECT * FROM chat_messages
                    WHERE is_pinned = 0 AND role IN ('user', 'assistant')
                    ORDER BY id DESC
                    LIMIT ?
                )
                ORDER BY id ASC
                """,
                (int(limit),),
            ).fetchall()
        return [_row_to_chat_message(row) for row in rows]

    def pin_chat_message(self, message_id: int) -> dict[str, Any] | None:
        """Pin a chat message by ID (idempotent), enforcing MAX_PINNED_MESSAGES."""
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT * FROM chat_messages WHERE id = ?", (message_id,)
            ).fetchone()
            if existing is None:
                return None
            if bool(existing["is_pinned"]):
                return _row_to_chat_message(existing)
            pinned_count = int(
                conn.execute(
                    "SELECT COUNT(*) AS cnt FROM chat_messages WHERE is_pinned = 1"
                ).fetchone()["cnt"]
            )
            if pinned_count >= MAX_PINNED_MESSAGES:
                raise PinLimitExceededError(
                    f"Maximum {MAX_PINNED_MESSAGES} pinned messages allowed"
                )
            conn.execute(
                "UPDATE chat_messages SET is_pinned = 1, pinned_at = ? WHERE id = ?",
                (_utc_now_iso(), message_id),
            )
            row = conn.execute(
                "SELECT * FROM chat_messages WHERE id = ?", (message_id,)
            ).fetchone()
        return _row_to_chat_message(row)

    def unpin_chat_message(self, message_id: int) -> dict[str, Any] | None:
        """Unpin a chat message by ID."""
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT * FROM chat_messages WHERE id = ?", (message_id,)
            ).fetchone()
            if existing is None:
                return None
            conn.execute(
                "UPDATE chat_messages SET is_pinned = 0, pinned_at = NULL WHERE id = ?",
                (message_id,),
            )
            row = conn.execute(
                "SELECT * FROM chat_messages WHERE id = ?", (message_id,)
            ).fetchone()
        return _row_to_chat_message(row)

    def clear_chat_messages(self, include_pinned: bool = False) -> int:
        """Delete unpinned chat messages, or all messages when include_pinned is True."""
        with self._connect() as conn:
            if include_pinned:
                cursor = conn.execute("DELETE FROM chat_messages")
            else:
                cursor = conn.execute("DELETE FROM chat_messages WHERE is_pinned = 0")
            return cursor.rowcount

    # --- Non-Secret LLM Settings (Phase 2) ---

    def get_llm_settings(self) -> dict[str, Any]:
        """Return default LLM settings merged with persisted non-secret overrides."""
        settings = _default_llm_settings()
        with self._connect() as conn:
            rows = conn.execute("SELECT key, value_json FROM app_settings").fetchall()
        for row in rows:
            key = row["key"]
            if key not in settings:
                continue
            try:
                settings[key] = json.loads(row["value_json"])
            except json.JSONDecodeError:
                continue
        return settings

    def update_llm_settings(self, updates: dict[str, Any]) -> dict[str, Any]:
        """Validate and persist non-secret LLM settings, rejecting secret-like keys."""
        defaults = _default_llm_settings()
        validated: dict[str, Any] = {}

        for key, value in updates.items():
            lower_key = str(key).lower()
            if any(part in lower_key for part in _FORBIDDEN_SETTING_SUBSTRINGS):
                raise ValueError("Secrets must be stored in SecretsStore, not SQLite")
            if key not in defaults:
                continue

            if key == "provider_mode":
                if value not in VALID_LLM_PROVIDER_MODES:
                    allowed = ", ".join(VALID_LLM_PROVIDER_MODES)
                    raise ValueError(
                        f"Invalid provider_mode {value!r}; expected one of: {allowed}"
                    )
                validated[key] = value
            elif key in {"llm_enabled", "auto_wake_for_agents"}:
                if not isinstance(value, bool):
                    raise ValueError(f"{key} must be a boolean")
                validated[key] = value
            elif key == "ollama_num_ctx":
                if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                    raise ValueError("ollama_num_ctx must be a positive integer")
                validated[key] = value
            elif key == "ollama_temperature":
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    raise ValueError("ollama_temperature must be a number between 0.0 and 2.0")
                temp = float(value)
                if not (0.0 <= temp <= 2.0):
                    raise ValueError("ollama_temperature must be a number between 0.0 and 2.0")
                validated[key] = temp
            elif key == "allowed_roots":
                if not isinstance(value, list) or not all(
                    isinstance(item, str) and item.strip() for item in value
                ):
                    raise ValueError("allowed_roots must be a list of non-empty strings")
                validated[key] = [item.strip() for item in value]
            else:
                if not isinstance(value, str):
                    raise ValueError(f"{key} must be a string")
                validated[key] = value.strip()

        if validated:
            now = _utc_now_iso()
            with self._connect() as conn:
                for key, value in validated.items():
                    conn.execute(
                        """
                        INSERT INTO app_settings (key, value_json, updated_at)
                        VALUES (?, ?, ?)
                        ON CONFLICT(key) DO UPDATE SET
                            value_json = excluded.value_json,
                            updated_at = excluded.updated_at
                        """,
                        (key, json.dumps(value), now),
                    )
        return self.get_llm_settings()

    # --- Approval Queue (Phase 3) ---

    def create_approval_request(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        summary: str,
        *,
        reason: str = "",
        cwd: str | None = None,
        risk_level: str = "medium",
        requires_sudo: bool = False,
        requester: str = "User",
    ) -> dict[str, Any]:
        """Insert a new Layer-2 approval request with status PENDING."""
        clean_tool = _require_non_empty(tool_name, "tool_name")
        clean_summary = _require_non_empty(summary, "summary")
        if not isinstance(arguments, dict):
            raise ValueError("arguments must be a dictionary")
        clean_risk = _validate_risk_level(risk_level)
        clean_requester = _validate_approval_requester(requester)
        now = _utc_now_iso()

        with self._connect() as conn:
            cursor = conn.execute(
                """
                INSERT INTO approval_requests (
                    tool_name, arguments_json, summary, reason, cwd,
                    risk_level, requires_sudo, requester, status, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?)
                """,
                (
                    clean_tool,
                    json.dumps(arguments),
                    clean_summary,
                    str(reason),
                    cwd,
                    clean_risk,
                    int(bool(requires_sudo)),
                    clean_requester,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM approval_requests WHERE id = ?", (cursor.lastrowid,)
            ).fetchone()
        return _row_to_approval(row)

    def get_approval_request(self, approval_id: int) -> dict[str, Any] | None:
        """Fetch a single approval request by ID."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM approval_requests WHERE id = ?", (approval_id,)
            ).fetchone()
        return _row_to_approval(row) if row else None

    def list_approval_requests(
        self, status: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        """Return approval requests newest first, optionally filtered by status."""
        if status is not None:
            _validate_approval_status(status)
        if limit <= 0:
            return []
        with self._connect() as conn:
            if status is None:
                rows = conn.execute(
                    "SELECT * FROM approval_requests ORDER BY id DESC LIMIT ?",
                    (int(limit),),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM approval_requests WHERE status = ? ORDER BY id DESC LIMIT ?",
                    (status, int(limit)),
                ).fetchall()
        return [_row_to_approval(row) for row in rows]

    def count_pending_approvals(self) -> int:
        """Return the count of approval requests currently in PENDING status."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM approval_requests WHERE status = 'PENDING'"
            ).fetchone()
        return int(row["cnt"])

    def transition_approval_status(
        self,
        approval_id: int,
        expected_status: str,
        new_status: str,
        *,
        output: str | None = None,
        error: str | None = None,
        returncode: int | None = None,
        set_decided: bool = False,
        set_executed: bool = False,
    ) -> dict[str, Any] | None:
        """Atomically transition an approval request using compare-and-swap on status.

        Returns None when the row does not exist or its current status does not match
        expected_status, preventing double-approval or double-execution races.
        """
        _validate_approval_status(expected_status)
        _validate_approval_status(new_status)

        now = _utc_now_iso()
        updates: dict[str, Any] = {"status": new_status}
        if output is not None:
            updates["output"] = output
        if error is not None:
            updates["error"] = error
        if returncode is not None:
            updates["returncode"] = int(returncode)
        if set_decided:
            updates["decided_at"] = now
        if set_executed:
            updates["executed_at"] = now

        assignments = ", ".join(f"{col} = ?" for col in updates)
        params = [*updates.values(), int(approval_id), expected_status]

        with self._connect() as conn:
            cursor = conn.execute(
                f"UPDATE approval_requests SET {assignments} WHERE id = ? AND status = ?",
                params,
            )
            if cursor.rowcount == 0:
                return None
            row = conn.execute(
                "SELECT * FROM approval_requests WHERE id = ?", (approval_id,)
            ).fetchone()
        return _row_to_approval(row) if row else None

    # --- Audit Logs, LAN Sessions & Network Settings (Phase 4) ---

    def add_audit_log(
        self,
        caller_identity: str,
        endpoint_or_tool: str,
        *,
        token_scope: str = "local",
        client_ip: str = "",
        arguments: Any = None,
        status: str = "ok",
        detail: str = "",
        caller_id: str | None = None,
        caller_pid: int | None = None,
        caller_cwd: str | None = None,
    ) -> dict[str, Any]:
        """Insert a redacted, size-capped audit log entry."""
        clean_caller = _validate_audit_caller(caller_identity)
        clean_endpoint = _require_non_empty(endpoint_or_tool, "endpoint_or_tool")
        clean_status = _validate_audit_status(status)
        arguments_json = _serialize_audit_arguments(arguments)
        now = _utc_now_iso()

        with self._connect() as conn:
            cursor = conn.execute(
                """
                INSERT INTO audit_logs (
                    created_at, caller_identity, token_scope, client_ip,
                    endpoint_or_tool, arguments_json, status, detail,
                    caller_id, caller_pid, caller_cwd
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    now,
                    clean_caller,
                    str(token_scope),
                    str(client_ip),
                    clean_endpoint,
                    arguments_json,
                    clean_status,
                    str(detail),
                    caller_id,
                    caller_pid,
                    caller_cwd,
                ),
            )
            row = conn.execute(
                "SELECT * FROM audit_logs WHERE id = ?", (cursor.lastrowid,)
            ).fetchone()
        return _row_to_audit_log(row)

    def list_audit_logs(
        self,
        *,
        caller: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Return audit log entries newest first, optionally filtered by caller and status."""
        clauses: list[str] = []
        params: list[Any] = []
        if caller is not None:
            _validate_audit_caller(caller)
            clauses.append("caller_identity = ?")
            params.append(caller)
        if status is not None:
            _validate_audit_status(status)
            clauses.append("status = ?")
            params.append(status)

        clamped_limit = max(1, min(500, int(limit)))
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(clamped_limit)

        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM audit_logs {where_sql} ORDER BY id DESC LIMIT ?",
                params,
            ).fetchall()
        return [_row_to_audit_log(row) for row in rows]

    def create_lan_session(
        self,
        session_id_hash: str,
        username: str,
        client_ip: str,
        user_agent: str,
        expires_at: str,
    ) -> dict[str, Any]:
        """Persist a new hashed LAN session and return its public metadata."""
        clean_hash = _require_non_empty(session_id_hash, "session_id_hash")
        clean_user = _require_non_empty(username, "username")
        clean_expires = _require_non_empty(expires_at, "expires_at")
        now = _utc_now_iso()

        with self._connect() as conn:
            cursor = conn.execute(
                """
                INSERT INTO lan_sessions (
                    session_id_hash, username, client_ip, user_agent,
                    created_at, last_seen_at, expires_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    clean_hash,
                    clean_user,
                    str(client_ip),
                    str(user_agent),
                    now,
                    now,
                    clean_expires,
                ),
            )
            row = conn.execute(
                "SELECT * FROM lan_sessions WHERE id = ?", (cursor.lastrowid,)
            ).fetchone()
        return _row_to_lan_session(row)

    def get_active_lan_session(self, session_id_hash: str) -> dict[str, Any] | None:
        """Return an unrevoked, unexpired LAN session matching the hash and refresh last_seen."""
        if not session_id_hash:
            return None
        now = _utc_now_iso()
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM lan_sessions
                WHERE session_id_hash = ? AND revoked_at IS NULL AND expires_at > ?
                """,
                (session_id_hash, now),
            ).fetchone()
            if row is None:
                return None
            conn.execute(
                "UPDATE lan_sessions SET last_seen_at = ? WHERE id = ?",
                (now, int(row["id"])),
            )
            updated = conn.execute(
                "SELECT * FROM lan_sessions WHERE id = ?", (int(row["id"]),)
            ).fetchone()
        return _row_to_lan_session(updated) if updated else None

    def list_active_lan_sessions(self) -> list[dict[str, Any]]:
        """Return all unrevoked, unexpired LAN sessions ordered newest first."""
        now = _utc_now_iso()
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM lan_sessions
                WHERE revoked_at IS NULL AND expires_at > ?
                ORDER BY id DESC
                """,
                (now,),
            ).fetchall()
        return [_row_to_lan_session(row) for row in rows]

    def revoke_lan_session(self, session_id: int) -> bool:
        """Revoke a single active LAN session by ID. Returns True if revoked."""
        now = _utc_now_iso()
        with self._connect() as conn:
            cursor = conn.execute(
                "UPDATE lan_sessions SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL",
                (now, int(session_id)),
            )
            return cursor.rowcount > 0

    def revoke_all_lan_sessions(self) -> int:
        """Revoke all active LAN sessions and return how many were revoked."""
        now = _utc_now_iso()
        with self._connect() as conn:
            cursor = conn.execute(
                "UPDATE lan_sessions SET revoked_at = ? WHERE revoked_at IS NULL",
                (now,),
            )
            return cursor.rowcount

    def get_network_settings(self) -> dict[str, Any]:
        """Return persisted non-secret network preferences (tunnel enablement stays ephemeral)."""
        provider = DEFAULT_TUNNEL_PROVIDER
        with self._connect() as conn:
            row = conn.execute(
                "SELECT value_json FROM app_settings WHERE key = 'tunnel_provider'"
            ).fetchone()
        if row is not None:
            try:
                parsed = json.loads(row["value_json"])
            except json.JSONDecodeError:
                parsed = None
            if parsed in VALID_TUNNEL_PROVIDERS:
                provider = parsed
        return {"tunnel_provider": provider}

    def update_network_settings(self, updates: dict[str, Any]) -> dict[str, Any]:
        """Validate and persist non-secret network settings, rejecting secret-like keys."""
        validated: dict[str, Any] = {}
        for key, value in updates.items():
            lower_key = str(key).lower()
            if any(part in lower_key for part in _FORBIDDEN_SETTING_SUBSTRINGS):
                raise ValueError("Secrets must be stored in SecretsStore, not SQLite")
            if key == "tunnel_provider":
                if value not in VALID_TUNNEL_PROVIDERS:
                    allowed = ", ".join(VALID_TUNNEL_PROVIDERS)
                    raise ValueError(
                        f"Invalid tunnel_provider {value!r}; expected one of: {allowed}"
                    )
                validated[key] = value

        if validated:
            now = _utc_now_iso()
            with self._connect() as conn:
                for key, value in validated.items():
                    conn.execute(
                        """
                        INSERT INTO app_settings (key, value_json, updated_at)
                        VALUES (?, ?, ?)
                        ON CONFLICT(key) DO UPDATE SET
                            value_json = excluded.value_json,
                            updated_at = excluded.updated_at
                        """,
                        (key, json.dumps(value), now),
                    )
        return self.get_network_settings()

    # --- Dual UI Mode & Onboarding Settings ---

    def get_ui_settings(self) -> dict[str, Any]:
        """Return default UI settings merged with persisted app_settings overrides."""
        settings = _default_ui_settings()
        with self._connect() as conn:
            rows = conn.execute("SELECT key, value_json FROM app_settings").fetchall()
        for row in rows:
            key = row["key"]
            if key not in settings:
                continue
            try:
                settings[key] = json.loads(row["value_json"])
            except json.JSONDecodeError:
                continue
        return settings

    def update_ui_settings(self, updates: dict[str, Any]) -> dict[str, Any]:
        """Validate and persist dual UI mode and onboarding flags, rejecting secret-like keys."""
        defaults = _default_ui_settings()
        validated: dict[str, Any] = {}

        for key, value in updates.items():
            lower_key = str(key).lower()
            if any(part in lower_key for part in _FORBIDDEN_SETTING_SUBSTRINGS):
                raise ValueError("Secrets must be stored in SecretsStore, not SQLite")
            if key not in defaults:
                continue
            if key == "ui_mode":
                if value not in VALID_UI_MODES:
                    allowed = ", ".join(VALID_UI_MODES)
                    raise ValueError(
                        f"Invalid ui_mode {value!r}; expected one of: {allowed}"
                    )
                validated[key] = value
            elif key in {"onboarding_completed", "tour_completed"}:
                if not isinstance(value, bool):
                    raise ValueError(f"{key} must be a boolean")
                validated[key] = value

        if validated:
            now = _utc_now_iso()
            with self._connect() as conn:
                for key, value in validated.items():
                    conn.execute(
                        """
                        INSERT INTO app_settings (key, value_json, updated_at)
                        VALUES (?, ?, ?)
                        ON CONFLICT(key) DO UPDATE SET
                            value_json = excluded.value_json,
                            updated_at = excluded.updated_at
                        """,
                        (key, json.dumps(value), now),
                    )
        return self.get_ui_settings()
