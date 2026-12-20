"""Application configuration and path resolution for Tether."""

from __future__ import annotations

import os
import sys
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
# Phase 2 LLM worker and chat memory defaults
OLLAMA_DEFAULT_BASE_URL = "http://127.0.0.1:11434"
OLLAMA_DEFAULT_MODEL = "tether-worker"
OLLAMA_FALLBACK_MODEL = "qwen2.5:1.5b"
OLLAMA_DEFAULT_KEEP_ALIVE = "3m"
OLLAMA_DEFAULT_NUM_CTX = 3072
OLLAMA_DEFAULT_TEMPERATURE = 0.15
MAX_PINNED_MESSAGES = 5
ROLLING_CHAT_BUFFER_SIZE = 6
MAX_TOOL_ITERATIONS = 5
VALID_LLM_PROVIDER_MODES = ("ollama", "external")
VALID_CHAT_ROLES = ("user", "assistant", "tool")
# Phase 3 approval queue and scoped root-helper constants
VALID_APPROVAL_STATUSES = ("PENDING", "APPROVED", "REJECTED", "EXECUTED", "FAILED")
VALID_RISK_LEVELS = ("medium", "high", "critical")
VALID_APPROVAL_REQUESTERS = ("User", "Local Agent", "Remote Agent")
APPROVAL_EXEC_TIMEOUT_SEC = 60.0
APPROVAL_MAX_OUTPUT_CHARS = 16384
ROOT_HELPER_PATH = Path("/usr/local/bin/tether-root-helper")
ROOT_HELPER_READ_ACTIONS = ("read-sensors", "docker-status", "apt-check-updates")
ROOT_HELPER_MUTATING_ACTIONS = ("restart-docker",)
ROOT_HELPER_ALL_ACTIONS = ROOT_HELPER_READ_ACTIONS + ROOT_HELPER_MUTATING_ACTIONS
# Phase 4 external agent, audit log, LAN auth, and remote tunnel defaults
REMOTE_TUNNEL_PORT = 7741
VALID_TUNNEL_PROVIDERS = ("cloudflared", "tailscale")
DEFAULT_TUNNEL_PROVIDER = "cloudflared"
VALID_AUDIT_CALLERS = ("User", "Local Agent", "Remote Agent", "LAN User")
VALID_AUDIT_STATUSES = ("ok", "denied", "error")
AUDIT_MAX_ARGS_CHARS = 2000
LAN_LOGIN_RATE_LIMIT_MAX = 5
LAN_LOGIN_RATE_LIMIT_WINDOW_SEC = 60.0
LAN_OTP_TTL_SEC = 300.0
LAN_SESSION_TTL_SEC = 86400.0
LAN_SESSION_COOKIE_NAME = "tether_lan_session"
LAN_PBKDF2_ITERATIONS = 600_000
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


def get_secrets_path() -> Path:
    """Return the secrets JSON file path, ensuring its parent directory exists."""
    env_secrets = os.environ.get("TETHER_SECRETS_PATH")
    if env_secrets:
        secrets_path = Path(env_secrets)
        secrets_path.parent.mkdir(parents=True, exist_ok=True)
        return secrets_path
    return get_data_dir() / "secrets.json"


def get_tldr_cache_dir() -> Path:
    """Return the local offline tldr-pages cache directory path."""
    env_tldr = os.environ.get("TETHER_TLDR_DIR")
    if env_tldr:
        return Path(env_tldr)
    if sys.platform == "win32":
        return get_data_dir() / "tldr"
    return Path.home() / ".local" / "share" / "tether" / "tldr"
