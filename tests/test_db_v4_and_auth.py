"""Unit tests for DB migration v4, audit logging, TokenManager RBAC, and LANAuthManager."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from backend.api.auth import (
    REMOTE_ALLOWED_CAPABILITIES,
    REMOTE_FORBIDDEN_CAPABILITIES,
    LANAuthManager,
    TokenManager,
    authenticate_agent_request,
    extract_token_from_request,
    is_capability_allowed,
    require_loopback_desktop,
)
from backend.config import (
    AUDIT_MAX_ARGS_CHARS,
    DEFAULT_TUNNEL_PROVIDER,
    LAN_LOGIN_RATE_LIMIT_MAX,
    LAN_LOGIN_RATE_LIMIT_WINDOW_SEC,
    LAN_OTP_TTL_SEC,
)
from backend.db import Database
from backend.secrets_store import SecretsStore


class _FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _make_request(
    *,
    headers: dict[str, str] | None = None,
    client_host: str = "127.0.0.1",
    listener: str | None = None,
    token_manager: TokenManager | None = None,
) -> SimpleNamespace:
    scope: dict[str, object] = {}
    if listener is not None:
        scope["desknit_listener"] = listener
    app_state = SimpleNamespace(token_manager=token_manager)
    return SimpleNamespace(
        headers=headers or {},
        client=SimpleNamespace(host=client_host),
        scope=scope,
        app=SimpleNamespace(state=app_state),
    )


def test_migration_v4_tables_and_network_settings(tmp_path: Path) -> None:
    db_path = tmp_path / "desknit.db"
    db = Database(db_path)
    db.init_db()

    with sqlite3.connect(db_path) as conn:
        versions = {
            row[0] for row in conn.execute("SELECT version FROM schema_migrations").fetchall()
        }
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
    assert {1, 2, 3, 4}.issubset(versions)
    assert "audit_logs" in tables
    assert "lan_sessions" in tables

    # Re-running init_db is idempotent.
    db.init_db()

    assert db.get_network_settings() == {"tunnel_provider": DEFAULT_TUNNEL_PROVIDER}
    updated = db.update_network_settings({"tunnel_provider": "tailscale"})
    assert updated == {"tunnel_provider": "tailscale"}
    assert db.get_network_settings() == {"tunnel_provider": "tailscale"}

    with pytest.raises(ValueError, match="Invalid tunnel_provider"):
        db.update_network_settings({"tunnel_provider": "ngrok"})

    with pytest.raises(ValueError, match="SecretsStore"):
        db.update_network_settings({"tunnel_api_token": "should-not-persist"})

    # Ephemeral runtime flags are ignored and never persisted as settings.
    db.update_network_settings({"lan_enabled": True, "remote_enabled": True})
    assert db.get_network_settings() == {"tunnel_provider": "tailscale"}


def test_audit_log_redaction_truncation_and_filters(tmp_path: Path) -> None:
    db = Database(tmp_path / "audit.db")
    db.init_db()

    nested_args = {
        "action_id": 7,
        "token": "secret-top-level",
        "nested": {
            "password": "pw",
            "api_key": "ak",
            "apiKey": "ak2",
            "Authorization": "Bearer xyz",
            "cookie": "sid=123",
            "passphrase": "horse battery",
            "client_secret": "cs",
            "keep": "visible",
        },
        "items": [{"user_token": "ut"}, "ok"],
    }
    row = db.add_audit_log(
        "Local Agent",
        "run_action",
        token_scope="local",
        client_ip="127.0.0.1",
        arguments=nested_args,
        status="ok",
        detail="started",
    )
    parsed = json.loads(row["arguments_json"])
    assert parsed["action_id"] == 7
    assert parsed["token"] == "[REDACTED]"
    assert parsed["nested"]["password"] == "[REDACTED]"
    assert parsed["nested"]["api_key"] == "[REDACTED]"
    assert parsed["nested"]["apiKey"] == "[REDACTED]"
    assert parsed["nested"]["Authorization"] == "[REDACTED]"
    assert parsed["nested"]["cookie"] == "[REDACTED]"
    assert parsed["nested"]["passphrase"] == "[REDACTED]"
    assert parsed["nested"]["client_secret"] == "[REDACTED]"
    assert parsed["nested"]["keep"] == "visible"
    assert parsed["items"] == [{"user_token": "[REDACTED]"}, "ok"]

    # Oversized arguments are truncated cleanly and remain valid JSON.
    oversized = {"blob": 'x"\\' * (AUDIT_MAX_ARGS_CHARS * 2)}
    big_row = db.add_audit_log(
        "Remote Agent",
        "propose_shell_command",
        token_scope="remote",
        client_ip="10.0.0.2",
        arguments=oversized,
        status="denied",
        detail="blocked",
    )
    assert len(big_row["arguments_json"]) <= AUDIT_MAX_ARGS_CHARS
    big_parsed = json.loads(big_row["arguments_json"])
    assert "_truncated" in big_parsed

    db.add_audit_log("User", "approve_request", status="error", detail="boom")

    newest_first = db.list_audit_logs()
    assert [r["caller_identity"] for r in newest_first] == ["User", "Remote Agent", "Local Agent"]
    assert len(db.list_audit_logs(caller="Remote Agent")) == 1
    assert len(db.list_audit_logs(status="denied")) == 1
    assert db.list_audit_logs(caller="Remote Agent", status="ok") == []

    with pytest.raises(ValueError, match="Invalid caller_identity"):
        db.add_audit_log("Ghost", "health")
    with pytest.raises(ValueError, match="Invalid audit status"):
        db.add_audit_log("User", "health", status="unknown")


def test_token_manager_generation_permissions_masking_and_rotation(tmp_path: Path) -> None:
    secrets_path = tmp_path / "secrets.json"
    store = SecretsStore(secrets_path)
    mgr = TokenManager(store)

    local_token = mgr.get_token("local")
    remote_token = mgr.get_token("remote")
    assert local_token.startswith("dsk_loc_")
    assert remote_token.startswith("dsk_rem_")
    assert local_token != remote_token

    if os.name == "posix":
        mode = stat.S_IMODE(secrets_path.stat().st_mode)
        assert mode == 0o600

    assert mgr.verify_token(local_token) == ("Local Agent", "local")
    assert mgr.verify_token(remote_token) == ("Remote Agent", "remote")
    assert mgr.verify_token("dsk_loc_wrong") is None
    assert mgr.verify_token(None) is None

    masked = mgr.get_masked_tokens()
    assert masked["local_token_masked"] != local_token
    assert masked["remote_token_masked"] != remote_token
    assert masked["local_token_masked"] is not None
    assert "..." in masked["local_token_masked"]

    rotated_local = mgr.regenerate_token("local")
    assert rotated_local != local_token
    assert rotated_local.startswith("dsk_loc_")
    assert mgr.verify_token(local_token) is None
    assert mgr.verify_token(rotated_local) == ("Local Agent", "local")
    assert mgr.verify_token(remote_token) == ("Remote Agent", "remote")


def test_rbac_capabilities_and_request_authentication(tmp_path: Path) -> None:
    for cap in REMOTE_ALLOWED_CAPABILITIES:
        assert is_capability_allowed("remote", cap) is True
        assert is_capability_allowed("local", cap) is True
        assert is_capability_allowed("desktop", cap) is True

    for cap in REMOTE_FORBIDDEN_CAPABILITIES:
        assert is_capability_allowed("remote", cap) is False
        assert is_capability_allowed("local", cap) is True
        assert is_capability_allowed("desktop", cap) is True

    # Unknown future capability defaults to denied for remote tokens (fail-closed).
    assert is_capability_allowed("remote", "brand_new_dangerous_tool") is False

    mgr = TokenManager(SecretsStore(tmp_path / "secrets.json"))
    local_token = mgr.get_token("local")
    remote_token = mgr.get_token("remote")

    # Header precedence: X-Desknit-Token wins over legacy X-Tether-Token and Bearer.
    req_both = _make_request(
        headers={
            "X-Desknit-Token": local_token,
            "X-Tether-Token": remote_token,
            "Authorization": f"Bearer {remote_token}",
        },
        token_manager=mgr,
    )
    assert extract_token_from_request(req_both) == local_token

    # Legacy X-Tether-Token alias remains supported for v1.0 clients.
    req_legacy = _make_request(
        headers={
            "X-Tether-Token": local_token,
            "Authorization": f"Bearer {remote_token}",
        },
        token_manager=mgr,
    )
    assert extract_token_from_request(req_legacy) == local_token
    legacy_ctx = authenticate_agent_request(req_legacy, required_capability="run_action")
    assert legacy_ctx.identity == "Local Agent"
    assert legacy_ctx.scope == "local"

    req_bearer = _make_request(
        headers={"Authorization": f"Bearer {remote_token}"},
        token_manager=mgr,
    )
    ctx = authenticate_agent_request(req_bearer, required_capability="run_action")
    assert ctx.identity == "Remote Agent"
    assert ctx.scope == "remote"

    with pytest.raises(HTTPException) as exc_401:
        authenticate_agent_request(_make_request(token_manager=mgr))
    assert exc_401.value.status_code == 401

    with pytest.raises(HTTPException) as exc_forbidden_cap:
        authenticate_agent_request(req_bearer, required_capability="delete_path")
    assert exc_forbidden_cap.value.status_code == 403

    with pytest.raises(HTTPException) as exc_disallow_remote:
        authenticate_agent_request(req_bearer, allow_remote=False)
    assert exc_disallow_remote.value.status_code == 403

    # Remote tunnel listener must reject local tokens even if valid.
    req_local_on_remote = _make_request(
        headers={"X-Desknit-Token": local_token},
        listener="remote",
        token_manager=mgr,
    )
    with pytest.raises(HTTPException) as exc_listener:
        authenticate_agent_request(req_local_on_remote)
    assert exc_listener.value.status_code == 403

    # Loopback desktop guard.
    require_loopback_desktop(_make_request(client_host="127.0.0.1"))
    require_loopback_desktop(_make_request(client_host="::1"))
    require_loopback_desktop(_make_request(client_host="testclient"))
    for bad_req in (
        _make_request(client_host="192.168.1.40"),
        _make_request(client_host="127.0.0.1", listener="lan"),
        _make_request(client_host="127.0.0.1", listener="remote"),
    ):
        with pytest.raises(HTTPException) as exc_desk:
            require_loopback_desktop(bad_req)
        assert exc_desk.value.status_code == 403


def test_lan_auth_hashing_rate_limit_otp_qr_and_sessions(tmp_path: Path) -> None:
    db = Database(tmp_path / "lan.db")
    db.init_db()
    secrets_path = tmp_path / "secrets.json"
    store = SecretsStore(secrets_path)
    clock = _FakeClock()
    lan = LANAuthManager(db, store, clock=clock)

    username, plaintext_pw = lan.ensure_credentials()
    assert username == "desknit-admin"
    assert plaintext_pw is not None

    # Subsequent calls never return the plaintext password again.
    username_again, plaintext_again = lan.ensure_credentials()
    assert username_again == "desknit-admin"
    assert plaintext_again is None

    # Plaintext password must never appear in secrets.json.
    raw_secrets = secrets_path.read_text(encoding="utf-8")
    assert plaintext_pw not in raw_secrets
    stored_hash = store.get_secret("lan_password_hash")
    assert stored_hash is not None
    assert stored_hash.startswith("pbkdf2_sha256$")
    assert LANAuthManager.verify_password_hash(plaintext_pw, stored_hash) is True
    assert LANAuthManager.verify_password_hash("wrong", stored_hash) is False

    # Login success & per-IP rate limiting with clock recovery.
    assert lan.verify_login(username, plaintext_pw, "192.168.1.10") == (True, False)
    for _ in range(LAN_LOGIN_RATE_LIMIT_MAX):
        assert lan.verify_login(username, "bad-pass", "192.168.1.10") == (False, False)
    assert lan.is_rate_limited("192.168.1.10") is True
    assert lan.verify_login(username, plaintext_pw, "192.168.1.10") == (False, True)
    # Different IP is unaffected.
    assert lan.verify_login(username, plaintext_pw, "192.168.1.20") == (True, False)

    clock.advance(LAN_LOGIN_RATE_LIMIT_WINDOW_SEC + 1.0)
    assert lan.is_rate_limited("192.168.1.10") is False
    assert lan.verify_login(username, plaintext_pw, "192.168.1.10") == (True, False)

    # Pairing OTP + offline SVG QR.
    pairing = lan.create_pairing_code("http://192.168.1.5:7740/")
    assert pairing["pair_url"].startswith("http://192.168.1.5:7740/pair?code=")
    assert pairing["expires_in_sec"] == int(LAN_OTP_TTL_SEC)
    assert "<svg" in pairing["qr_svg"]

    # Single-use consumption.
    assert lan.consume_pairing_code(pairing["code"]) is True
    assert lan.consume_pairing_code(pairing["code"]) is False

    # TTL expiration.
    expiring = lan.create_pairing_code("http://192.168.1.5:7740")
    clock.advance(LAN_OTP_TTL_SEC + 1.0)
    assert lan.consume_pairing_code(expiring["code"]) is False

    # Sessions: creation, validation, omit hash, revoke one, revoke all, rotate creds.
    raw1, sess1 = lan.create_session(username, "192.168.1.10", "pytest-agent/1")
    raw2, sess2 = lan.create_session(username, "192.168.1.11", "pytest-agent/2")
    assert "session_id_hash" not in sess1
    validated = lan.validate_session(raw1)
    assert validated is not None
    assert "session_id_hash" not in validated
    assert validated["id"] == sess1["id"]

    active = db.list_active_lan_sessions()
    assert [s["id"] for s in active] == [sess2["id"], sess1["id"]]
    assert all("session_id_hash" not in s for s in active)

    assert db.revoke_lan_session(sess1["id"]) is True
    assert db.revoke_lan_session(sess1["id"]) is False
    assert lan.validate_session(raw1) is None
    assert lan.validate_session(raw2) is not None

    # Regenerating credentials revokes remaining sessions and clears active OTPs.
    pending_otp = lan.create_pairing_code("http://192.168.1.5:7740")
    new_user, new_pw = lan.regenerate_credentials()
    assert new_user == "desknit-admin"
    assert new_pw != plaintext_pw
    assert lan.validate_session(raw2) is None
    assert lan.consume_pairing_code(pending_otp["code"]) is False
    assert lan.verify_login(new_user, new_pw, "192.168.1.10") == (True, False)


def test_migrate_legacy_tether_dir_copies_and_preserves_backup(tmp_path: Path) -> None:
    from backend.config import migrate_legacy_tether_dir

    legacy_dir = tmp_path / "tether"
    target_dir = tmp_path / "desknit"
    legacy_dir.mkdir()
    (legacy_dir / "tether.db").write_bytes(b"sqlite-main")
    (legacy_dir / "tether.db-wal").write_bytes(b"sqlite-wal")
    (legacy_dir / "tether.db-shm").write_bytes(b"sqlite-shm")
    (legacy_dir / "secrets.json").write_text('{"local_api_token": "tth_loc_old"}', "utf-8")

    migrated = migrate_legacy_tether_dir(target_dir, legacy_dir)
    assert migrated is True

    # Database artifacts renamed cleanly; legacy dir stays intact as backup.
    assert (target_dir / "desknit.db").read_bytes() == b"sqlite-main"
    assert (target_dir / "desknit.db-wal").read_bytes() == b"sqlite-wal"
    assert (target_dir / "desknit.db-shm").read_bytes() == b"sqlite-shm"
    assert (target_dir / "secrets.json").read_text("utf-8") == '{"local_api_token": "tth_loc_old"}'
    assert (legacy_dir / "tether.db").is_file()
    assert (legacy_dir / "secrets.json").is_file()

    if os.name == "posix":
        assert stat.S_IMODE(target_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE((target_dir / "secrets.json").stat().st_mode) == 0o600

    # Existing desknit dir must never be overwritten by a second migration call.
    (target_dir / "desknit.db").write_bytes(b"fresh-desknit")
    (legacy_dir / "tether.db").write_bytes(b"modified-legacy")
    assert migrate_legacy_tether_dir(target_dir, legacy_dir) is False
    assert (target_dir / "desknit.db").read_bytes() == b"fresh-desknit"
