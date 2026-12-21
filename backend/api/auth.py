"""Authentication, RBAC, and LAN session primitives for Desknit."""

from __future__ import annotations

import hashlib
import hmac
import io
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import qrcode
import qrcode.image.svg
from fastapi import HTTPException, Request

from backend.config import (
    LAN_LOGIN_RATE_LIMIT_MAX,
    LAN_LOGIN_RATE_LIMIT_WINDOW_SEC,
    LAN_OTP_TTL_SEC,
    LAN_PBKDF2_ITERATIONS,
    LAN_SESSION_TTL_SEC,
)
from backend.db import Database
from backend.secrets_store import SecretsStore, mask_secret

_LOCAL_TOKEN_KEY = "local_api_token"
_REMOTE_TOKEN_KEY = "remote_api_token"
_LOCAL_TOKEN_PREFIX = "dsk_loc_"
_REMOTE_TOKEN_PREFIX = "dsk_rem_"

_LAN_USERNAME_KEY = "lan_username"
_LAN_PASSWORD_HASH_KEY = "lan_password_hash"
_DEFAULT_LAN_USERNAME = "desknit-admin"
_MAX_ACTIVE_PAIRING_CODES = 5
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "testclient"})

REMOTE_ALLOWED_CAPABILITIES = frozenset(
    {
        "health",
        "list_actions",
        "run_action",
        "stop_action",
        "get_action_logs",
        "llm_complete",
        "propose_shell_command",
        "get_approval",
    }
)

REMOTE_FORBIDDEN_CAPABILITIES = frozenset(
    {
        "delete_path",
        "fs_read",
        "fs_write",
        "fs_list",
        "fs_create",
        "run_root_helper",
        "approve_request",
        "reject_request",
        "manage_settings",
        "manage_tokens",
        "manage_network",
        "manage_actions",
    }
)


@dataclass(frozen=True)
class CallerContext:
    """Authenticated caller identity attached to protected API requests."""

    identity: str
    scope: str  # "local" | "remote" | "desktop" | "lan"
    client_ip: str


def is_capability_allowed(scope: str, capability: str) -> bool:
    """Enforce fail-closed capability RBAC for remote agent tokens."""
    if scope in {"local", "desktop"}:
        return True
    if scope == "remote":
        # Allowlist-only check so newly added capabilities default to denied for remote callers.
        return capability in REMOTE_ALLOWED_CAPABILITIES
    return False


def _client_ip_from_request(request: Request) -> str:
    if request.client is None or not request.client.host:
        return ""
    return request.client.host


def _sha256_hex(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class TokenManager:
    """Manages local and remote bearer tokens persisted in SecretsStore."""

    def __init__(self, secrets_store: SecretsStore) -> None:
        self.secrets_store = secrets_store

    def _scope_meta(self, scope: str) -> tuple[str, str]:
        if scope == "local":
            return _LOCAL_TOKEN_KEY, _LOCAL_TOKEN_PREFIX
        if scope == "remote":
            return _REMOTE_TOKEN_KEY, _REMOTE_TOKEN_PREFIX
        raise ValueError(f"Invalid token scope {scope!r}; expected 'local' or 'remote'")

    def _generate_token(self, prefix: str) -> str:
        return f"{prefix}{secrets.token_urlsafe(32)}"

    def ensure_tokens(self) -> None:
        """Generate and persist any missing local or remote API token."""
        if not self.secrets_store.has_secret(_LOCAL_TOKEN_KEY):
            self.secrets_store.set_secret(
                _LOCAL_TOKEN_KEY, self._generate_token(_LOCAL_TOKEN_PREFIX)
            )
        if not self.secrets_store.has_secret(_REMOTE_TOKEN_KEY):
            self.secrets_store.set_secret(
                _REMOTE_TOKEN_KEY, self._generate_token(_REMOTE_TOKEN_PREFIX)
            )

    def get_token(self, scope: str) -> str:
        """Return the active token for the requested scope, creating it if absent."""
        key, _ = self._scope_meta(scope)
        self.ensure_tokens()
        token = self.secrets_store.get_secret(key)
        if not token:
            return self.regenerate_token(scope)
        return token

    def get_masked_tokens(self) -> dict[str, str | None]:
        """Return display-safe masked representations of both API tokens."""
        return {
            "local_token_masked": mask_secret(self.secrets_store.get_secret(_LOCAL_TOKEN_KEY)),
            "remote_token_masked": mask_secret(self.secrets_store.get_secret(_REMOTE_TOKEN_KEY)),
        }

    def regenerate_token(self, scope: str) -> str:
        """Rotate the token for the requested scope and return the new plaintext token."""
        key, prefix = self._scope_meta(scope)
        new_token = self._generate_token(prefix)
        self.secrets_store.set_secret(key, new_token)
        return new_token

    def verify_token(self, raw_token: str | None) -> tuple[str, str] | None:
        """Verify a raw token in constant time against both local and remote tokens."""
        if not raw_token:
            return None
        self.ensure_tokens()
        local_token = self.secrets_store.get_secret(_LOCAL_TOKEN_KEY) or ""
        remote_token = self.secrets_store.get_secret(_REMOTE_TOKEN_KEY) or ""
        # Evaluate both comparisons unconditionally to avoid leaking which scope matched via timing.
        local_match = bool(local_token) and hmac.compare_digest(raw_token, local_token)
        remote_match = bool(remote_token) and hmac.compare_digest(raw_token, remote_token)
        if local_match:
            return ("Local Agent", "local")
        if remote_match:
            return ("Remote Agent", "remote")
        return None


def extract_token_from_request(request: Request) -> str | None:
    """Extract an API token from X-Desknit-Token, legacy X-Tether-Token, or Bearer header."""
    # Check primary header first; keep X-Tether-Token alias so v1.0 scripts continue working.
    header_token = request.headers.get("X-Desknit-Token") or request.headers.get("X-Tether-Token")
    if header_token and header_token.strip():
        return header_token.strip()

    auth_header = request.headers.get("Authorization")
    if not auth_header:
        return None
    parts = auth_header.strip().split(None, 1)
    if len(parts) == 2 and parts[0].lower() == "bearer" and parts[1].strip():
        return parts[1].strip()
    return None


def authenticate_agent_request(
    request: Request,
    *,
    allow_remote: bool = True,
    required_capability: str | None = None,
) -> CallerContext:
    """Validate an agent request token and enforce listener and capability RBAC."""
    token_manager: TokenManager | None = getattr(request.app.state, "token_manager", None)
    if token_manager is None:
        raise HTTPException(status_code=401, detail="Invalid or missing Desknit API token")

    raw_token = extract_token_from_request(request)
    verified = token_manager.verify_token(raw_token)
    if verified is None:
        raise HTTPException(status_code=401, detail="Invalid or missing Desknit API token")

    identity, scope = verified
    listener = request.scope.get("desknit_listener") or request.scope.get("tether_listener")
    # The isolated remote tunnel listener must never accept a privileged local token.
    if listener == "remote" and scope != "remote":
        raise HTTPException(
            status_code=403,
            detail="Remote tunnel listener accepts only remote API tokens",
        )

    if scope == "remote" and (
        not allow_remote
        or (
            required_capability is not None
            and not is_capability_allowed("remote", required_capability)
        )
    ):
        raise HTTPException(
            status_code=403,
            detail="Remote token is not permitted to perform this operation",
        )

    return CallerContext(
        identity=identity,
        scope=scope,
        client_ip=_client_ip_from_request(request),
    )


def require_loopback_desktop(request: Request) -> None:
    """Reject requests arriving from non-loopback hosts or secondary LAN/remote listeners."""
    listener = request.scope.get("desknit_listener") or request.scope.get("tether_listener")
    client_host = _client_ip_from_request(request)
    if listener in {"lan", "remote"} or client_host not in _LOOPBACK_HOSTS:
        raise HTTPException(
            status_code=403,
            detail="This endpoint is restricted to the local Desknit desktop app",
        )


class LANAuthManager:
    """Handles LAN credentials, per-IP login rate limiting, OTP QR pairing, and DB sessions."""

    def __init__(
        self,
        db: Database,
        secrets_store: SecretsStore,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.db = db
        self.secrets_store = secrets_store
        self._clock = clock
        self._lock = threading.Lock()
        self._failed_attempts: dict[str, list[float]] = {}
        self._pairing_codes: dict[str, float] = {}

    @staticmethod
    def hash_password(password: str) -> str:
        """Hash a plaintext password using PBKDF2-HMAC-SHA256 with a random 16-byte salt."""
        if not isinstance(password, str) or not password:
            raise ValueError("Password must be a non-empty string")
        salt = secrets.token_bytes(16)
        digest = hashlib.pbkdf2_hmac(
            "sha256",
            password.encode("utf-8"),
            salt,
            LAN_PBKDF2_ITERATIONS,
        )
        return f"pbkdf2_sha256${LAN_PBKDF2_ITERATIONS}${salt.hex()}${digest.hex()}"

    @staticmethod
    def verify_password_hash(password: str, stored: str) -> bool:
        """Verify a plaintext password against a stored PBKDF2-HMAC-SHA256 hash."""
        if not isinstance(password, str) or not isinstance(stored, str):
            return False
        parts = stored.split("$")
        if len(parts) != 4 or parts[0] != "pbkdf2_sha256":
            return False
        try:
            iterations = int(parts[1])
            salt = bytes.fromhex(parts[2])
            expected_digest = bytes.fromhex(parts[3])
        except ValueError:
            return False
        if iterations <= 0 or not salt or not expected_digest:
            return False
        candidate = hashlib.pbkdf2_hmac(
            "sha256",
            password.encode("utf-8"),
            salt,
            iterations,
        )
        return hmac.compare_digest(candidate, expected_digest)

    def ensure_credentials(self) -> tuple[str, str | None]:
        """Ensure LAN credentials exist in SecretsStore; return plaintext password only on init."""
        existing_user = self.secrets_store.get_secret(_LAN_USERNAME_KEY)
        existing_hash = self.secrets_store.get_secret(_LAN_PASSWORD_HASH_KEY)
        if existing_user and existing_hash:
            return (existing_user, None)

        username = existing_user or _DEFAULT_LAN_USERNAME
        plaintext_password = secrets.token_urlsafe(12)
        password_hash = self.hash_password(plaintext_password)
        self.secrets_store.set_secret(_LAN_USERNAME_KEY, username)
        self.secrets_store.set_secret(_LAN_PASSWORD_HASH_KEY, password_hash)
        return (username, plaintext_password)

    def regenerate_credentials(self) -> tuple[str, str]:
        """Rotate the LAN password, revoke all active LAN sessions, and invalidate pairing OTPs."""
        username = self.secrets_store.get_secret(_LAN_USERNAME_KEY) or _DEFAULT_LAN_USERNAME
        new_password = secrets.token_urlsafe(12)
        new_hash = self.hash_password(new_password)
        self.secrets_store.set_secret(_LAN_USERNAME_KEY, username)
        self.secrets_store.set_secret(_LAN_PASSWORD_HASH_KEY, new_hash)
        self.db.revoke_all_lan_sessions()
        with self._lock:
            self._pairing_codes.clear()
        return (username, new_password)

    def get_username(self) -> str:
        """Ensure LAN credentials exist and return the configured username."""
        username, _ = self.ensure_credentials()
        return username

    def _prune_attempts_locked(self, client_ip: str, now: float) -> list[float]:
        cutoff = now - LAN_LOGIN_RATE_LIMIT_WINDOW_SEC
        attempts = [ts for ts in self._failed_attempts.get(client_ip, []) if ts > cutoff]
        if attempts:
            self._failed_attempts[client_ip] = attempts
        else:
            self._failed_attempts.pop(client_ip, None)
        return attempts

    def is_rate_limited(self, client_ip: str) -> bool:
        """Return True if client_ip has reached the failed-login cap within the active window."""
        now = self._clock()
        with self._lock:
            attempts = self._prune_attempts_locked(client_ip, now)
            return len(attempts) >= LAN_LOGIN_RATE_LIMIT_MAX

    def record_failed_login(self, client_ip: str) -> int:
        """Record a failed login timestamp for client_ip and return the active window count."""
        now = self._clock()
        with self._lock:
            attempts = self._prune_attempts_locked(client_ip, now)
            attempts.append(now)
            self._failed_attempts[client_ip] = attempts
            return len(attempts)

    def clear_failed_logins(self, client_ip: str) -> None:
        """Clear failed login tracking for client_ip after a successful login."""
        with self._lock:
            self._failed_attempts.pop(client_ip, None)

    def verify_login(self, username: str, password: str, client_ip: str) -> tuple[bool, bool]:
        """Verify LAN credentials with per-IP rate limiting. Returns (ok, rate_limited)."""
        if self.is_rate_limited(client_ip):
            return (False, True)

        self.ensure_credentials()
        stored_user = self.secrets_store.get_secret(_LAN_USERNAME_KEY) or ""
        stored_hash = self.secrets_store.get_secret(_LAN_PASSWORD_HASH_KEY) or ""
        user_ok = hmac.compare_digest(username or "", stored_user)
        # Always run PBKDF2 verification even when username mismatches to reduce timing leaks.
        pass_ok = self.verify_password_hash(password or "", stored_hash)
        if user_ok and pass_ok:
            self.clear_failed_logins(client_ip)
            return (True, False)

        self.record_failed_login(client_ip)
        return (False, False)

    def _prune_pairing_codes_locked(self, now: float) -> None:
        expired = [code for code, expires_at in self._pairing_codes.items() if expires_at <= now]
        for code in expired:
            del self._pairing_codes[code]

    def create_pairing_code(self, base_lan_url: str) -> dict[str, Any]:
        """Create a single-use pairing OTP and render an offline inline SVG QR code."""
        now = self._clock()
        code = secrets.token_urlsafe(24)
        expires_at = now + LAN_OTP_TTL_SEC
        with self._lock:
            self._prune_pairing_codes_locked(now)
            while len(self._pairing_codes) >= _MAX_ACTIVE_PAIRING_CODES:
                oldest_code = min(self._pairing_codes, key=lambda item: self._pairing_codes[item])
                del self._pairing_codes[oldest_code]
            self._pairing_codes[code] = expires_at

        pair_url = f"{base_lan_url.rstrip('/')}/pair?code={code}"
        qr = qrcode.QRCode(
            version=None,
            error_correction=qrcode.constants.ERROR_CORRECT_M,
            box_size=8,
            border=2,
        )
        qr.add_data(pair_url)
        qr.make(fit=True)
        img = qr.make_image(image_factory=qrcode.image.svg.SvgPathImage)
        buf = io.BytesIO()
        img.save(buf)
        svg_text = buf.getvalue().decode("utf-8")

        return {
            "code": code,
            "pair_url": pair_url,
            "expires_in_sec": int(LAN_OTP_TTL_SEC),
            "qr_svg": svg_text,
        }

    def consume_pairing_code(self, code: str) -> bool:
        """Atomically verify and consume a single-use pairing OTP if present and unexpired."""
        if not isinstance(code, str) or not code:
            return False
        now = self._clock()
        with self._lock:
            self._prune_pairing_codes_locked(now)
            matched_code: str | None = None
            # Scan all active codes with compare_digest to avoid short-circuit timing leaks.
            for candidate in list(self._pairing_codes.keys()):
                if hmac.compare_digest(code, candidate):
                    matched_code = candidate
            if matched_code is None:
                return False
            del self._pairing_codes[matched_code]
            return True

    def create_session(
        self,
        username: str,
        client_ip: str,
        user_agent: str = "",
    ) -> tuple[str, dict[str, Any]]:
        """Issue a new opaque session token and persist only its SHA-256 hash."""
        raw_token = secrets.token_urlsafe(32)
        token_hash = _sha256_hex(raw_token)
        expires_at = (datetime.now(UTC) + timedelta(seconds=LAN_SESSION_TTL_SEC)).isoformat()
        session = self.db.create_lan_session(
            session_id_hash=token_hash,
            username=username,
            client_ip=client_ip,
            user_agent=user_agent,
            expires_at=expires_at,
        )
        return (raw_token, session)

    def validate_session(self, raw_cookie: str | None) -> dict[str, Any] | None:
        """Validate a raw LAN session cookie by checking its SHA-256 hash in SQLite."""
        if not raw_cookie:
            return None
        return self.db.get_active_lan_session(_sha256_hex(raw_cookie))
