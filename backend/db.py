"""SQLite database layer with migrations and CRUD for Tether sections and actions."""

from __future__ import annotations

import json
import sqlite3
import sys
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from backend.config import PROJECT_ROOT, VALID_ACTION_CATEGORIES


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


def _row_to_section(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "name": row["name"],
        "description": row["description"],
        "sort_order": int(row["sort_order"]),
        "is_collapsed": bool(row["is_collapsed"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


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


class Database:
    """Thin typed wrapper around stdlib sqlite3 for Tether persistence."""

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
    ) -> dict[str, Any]:
        clean_name = _require_non_empty(name, "name")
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
                    name, description, sort_order, is_collapsed, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (clean_name, description, int(sort_order), int(bool(is_collapsed)), now, now),
            )
            row = conn.execute(
                "SELECT * FROM sections WHERE id = ?", (cursor.lastrowid,)
            ).fetchone()
        return _row_to_section(row)

    def update_section(self, section_id: int, **fields: Any) -> dict[str, Any] | None:
        allowed = {"name", "description", "sort_order", "is_collapsed"}
        updates: dict[str, Any] = {}
        for key, value in fields.items():
            if key not in allowed:
                continue
            if key == "name":
                updates[key] = _require_non_empty(value, "name")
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
    ) -> dict[str, Any]:
        clean_name = _require_non_empty(name, "name")
        clean_start_cmd = _require_non_empty(start_cmd, "start_cmd")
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
                    env_vars, status_cmd, is_one_shot, sort_order, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
        }
        updates: dict[str, Any] = {}
        for key, value in fields.items():
            if key not in allowed:
                continue
            if key in {"name", "start_cmd", "cwd"}:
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
    ) -> dict[str, Any]:
        clean_section_name = _require_non_empty(name, "name")
        now = _utc_now_iso()
        with self._connect() as conn:
            max_row = conn.execute(
                "SELECT COALESCE(MAX(sort_order), -1) AS max_order FROM sections"
            ).fetchone()
            section_sort_order = int(max_row["max_order"]) + 1
            cursor = conn.execute(
                """
                INSERT INTO sections (
                    name, description, sort_order, is_collapsed, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (clean_section_name, description, section_sort_order, 0, now, now),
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
