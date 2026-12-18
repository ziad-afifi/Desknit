"""Application configuration and path resolution for Tether."""

from __future__ import annotations

import os
from pathlib import Path

from backend.os_adapters import get_os_adapter

APP_NAME = "Tether"
HOST = "127.0.0.1"
PORT = 7740
RING_BUFFER_MAX_LINES = 500
PROCESS_STOP_TIMEOUT_SEC = 5.0
RAM_WARNING_THRESHOLD_PERCENT = 85.0
VALID_ACTION_CATEGORIES = (
    "container",
    "frontend",
    "backend",
    "tests",
    "preview",
    "seeder",
    "custom",
)
PROJECT_ROOT = Path(__file__).resolve().parent.parent
FRONTEND_DIR = PROJECT_ROOT / "frontend"


def get_data_dir() -> Path:
    """Return the Tether data directory, creating it if it does not exist."""
    env_dir = os.environ.get("TETHER_DATA_DIR")
    data_dir = Path(env_dir) if env_dir else get_os_adapter().config_dir()
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir


def get_db_path() -> Path:
    """Return the SQLite database path, ensuring its parent directory exists."""
    env_db = os.environ.get("TETHER_DB_PATH")
    if env_db:
        db_path = Path(env_db)
        db_path.parent.mkdir(parents=True, exist_ok=True)
        return db_path
    return get_data_dir() / "tether.db"
