"""Owner-only JSON secrets store for Desknit API keys and local tokens."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

from backend.config import get_secrets_path


def mask_secret(value: str | None) -> str | None:
    """Return a display-safe masked representation of a secret string."""
    if not value:
        return None
    if len(value) <= 8:
        return "*" * len(value)
    return f"{value[:3]}...{value[-4:]}"


class SecretsStore:
    """Flat key-value JSON secrets store with atomic writes and POSIX 0o600 permissions."""

    def __init__(self, secrets_path: Path | None = None) -> None:
        self.secrets_path = Path(secrets_path) if secrets_path is not None else get_secrets_path()

    def _validate_key(self, key: str) -> str:
        if not isinstance(key, str) or not key.strip():
            raise ValueError("Secret key must be a non-empty string")
        return key.strip()

    def _read_all(self) -> dict[str, str]:
        if not self.secrets_path.exists():
            return {}
        try:
            raw = self.secrets_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise RuntimeError("Failed to read secrets store") from exc
        if not raw.strip():
            return {}
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            # Never chain or include raw file contents in error messages.
            raise RuntimeError("Secrets store contains invalid JSON") from None
        if not isinstance(parsed, dict):
            raise RuntimeError("Secrets store must contain a JSON object")
        return {str(k): str(v) for k, v in parsed.items() if isinstance(v, str)}

    def _write_all(self, data: dict[str, str]) -> None:
        parent = self.secrets_path.parent
        parent_existed = parent.exists()
        parent.mkdir(parents=True, exist_ok=True)
        if os.name == "posix" and not parent_existed:
            os.chmod(parent, 0o700)

        fd, tmp_name = tempfile.mkstemp(
            dir=parent,
            prefix=".secrets.",
            suffix=".tmp",
        )
        tmp_path = Path(tmp_name)
        try:
            if os.name == "posix":
                os.chmod(tmp_path, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(data, handle, indent=2, sort_keys=True)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, self.secrets_path)
            if os.name == "posix":
                os.chmod(self.secrets_path, 0o600)
        except Exception:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            raise

    def get_secret(self, key: str) -> str | None:
        """Return the stored secret value for key, or None if missing."""
        clean_key = self._validate_key(key)
        return self._read_all().get(clean_key)

    def set_secret(self, key: str, value: str) -> None:
        """Store a trimmed secret value; delete the key if the trimmed value is empty."""
        clean_key = self._validate_key(key)
        if not isinstance(value, str):
            raise ValueError("Secret value must be a string")
        clean_value = value.strip()
        data = self._read_all()
        if not clean_value:
            if clean_key in data:
                del data[clean_key]
                self._write_all(data)
            return
        data[clean_key] = clean_value
        self._write_all(data)

    def delete_secret(self, key: str) -> bool:
        """Delete a secret by key. Return True if the key existed and was removed."""
        clean_key = self._validate_key(key)
        data = self._read_all()
        if clean_key not in data:
            return False
        del data[clean_key]
        self._write_all(data)
        return True

    def has_secret(self, key: str) -> bool:
        """Return True if a non-empty secret exists for key."""
        return bool(self.get_secret(key))

    def get_masked_secret(self, key: str) -> str | None:
        """Return the masked display form of the secret for key, or None if missing."""
        return mask_secret(self.get_secret(key))
