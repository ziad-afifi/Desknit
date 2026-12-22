"""Application configuration and path resolution for Desknit."""

from __future__ import annotations

import logging
import os
import shutil
import sys
from pathlib import Path

from backend.os_adapters import get_os_adapter

logger = logging.getLogger(__name__)

APP_NAME = "Desknit"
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
OLLAMA_DEFAULT_MODEL = "desknit-worker"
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
ROOT_HELPER_PATH = Path("/usr/local/bin/desknit-root-helper")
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
LAN_SESSION_COOKIE_NAME = "desknit_lan_session"
LAN_PBKDF2_ITERATIONS = 600_000
VALID_UI_MODES = ("lite", "enhanced")
DEFAULT_UI_MODE = "lite"


def get_bundle_root() -> Path:
    """Return the root directory for bundled resources (PyInstaller-aware).

    PyInstaller --onedir/--onefile builds unpack assets into sys._MEIPASS; using this helper
    keeps frontend/ resolution identical in frozen binaries and source checkouts.
    """
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS)
    return Path(__file__).resolve().parent.parent


PROJECT_ROOT = get_bundle_root()
FRONTEND_DIR = PROJECT_ROOT / "frontend"


def migrate_legacy_tether_dir(target_dir: Path, legacy_dir: Path | None = None) -> bool:
    """One-time copy from legacy ~/.config/tether into target_dir without deleting the backup.

    Only runs when target_dir does not yet exist so an initialized Desknit profile is never
    overwritten. Renames tether.db* files to desknit.db* and enforces owner-only permissions
    on POSIX systems.
    """
    src_dir = legacy_dir if legacy_dir is not None else target_dir.parent / "tether"
    if target_dir.exists() or not src_dir.is_dir():
        return False

    target_dir.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        os.chmod(target_dir, 0o700)

    for entry in src_dir.rglob("*"):
        rel = entry.relative_to(src_dir)
        dest_rel = rel
        # Only rename top-level tether.db* artifacts (including -wal / -shm sidecars).
        if len(rel.parts) == 1 and rel.name.startswith("tether.db"):
            dest_rel = Path("desknit.db" + rel.name[len("tether.db") :])
        dest = target_dir / dest_rel
        if entry.is_dir():
            dest.mkdir(parents=True, exist_ok=True)
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(entry, dest)
        if os.name != "nt" and dest_rel == Path("secrets.json"):
            os.chmod(dest, 0o600)

    logger.info("Migrated legacy %s data to %s", src_dir, target_dir)
    return True


def _get_env_with_fallback(primary: str, legacy: str) -> str | None:
    """Read primary env var, falling back to legacy Tether env var for v1.0 compatibility."""
    return os.environ.get(primary) or os.environ.get(legacy)


def get_data_dir() -> Path:
    """Return the Desknit data directory, migrating legacy Tether data on first run."""
    env_dir = _get_env_with_fallback("DESKNIT_DATA_DIR", "TETHER_DATA_DIR")
    if env_dir:
        data_dir = Path(env_dir)
    else:
        data_dir = get_os_adapter().config_dir()
        # Skip implicit home-dir migration when env overrides are set so tests stay isolated.
        migrate_legacy_tether_dir(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir


def get_db_path() -> Path:
    """Return the SQLite database path, ensuring its parent directory exists."""
    env_db = _get_env_with_fallback("DESKNIT_DB_PATH", "TETHER_DB_PATH")
    if env_db:
        db_path = Path(env_db)
        db_path.parent.mkdir(parents=True, exist_ok=True)
        return db_path
    return get_data_dir() / "desknit.db"


def get_secrets_path() -> Path:
    """Return the secrets JSON file path, ensuring its parent directory exists."""
    env_secrets = _get_env_with_fallback("DESKNIT_SECRETS_PATH", "TETHER_SECRETS_PATH")
    if env_secrets:
        secrets_path = Path(env_secrets)
        secrets_path.parent.mkdir(parents=True, exist_ok=True)
        return secrets_path
    return get_data_dir() / "secrets.json"


def get_tldr_cache_dir() -> Path:
    """Return the local offline tldr-pages cache directory path."""
    env_tldr = _get_env_with_fallback("DESKNIT_TLDR_DIR", "TETHER_TLDR_DIR")
    if env_tldr:
        return Path(env_tldr)
    if sys.platform == "win32":
        return get_data_dir() / "tldr"
    return Path.home() / ".local" / "share" / "desknit" / "tldr"


def get_bin_dir() -> Path:
    """Return the writable directory for Desknit helper binaries, creating it if missing."""
    env_bin = os.environ.get("DESKNIT_BIN_DIR")
    if env_bin:
        bin_dir = Path(env_bin)
    elif sys.platform == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            bin_dir = Path(local_app_data) / "desknit" / "bin"
        else:
            bin_dir = get_data_dir() / "bin"
    else:
        bin_dir = Path.home() / ".local" / "share" / "desknit" / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    return bin_dir
