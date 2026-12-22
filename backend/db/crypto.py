"""Encryption helper for accounts.encrypted_session_state using Fernet."""

from __future__ import annotations

import json
import os
from typing import Any

from cryptography.fernet import Fernet


class EncryptionKeyError(RuntimeError):
    """Raised when TERMINATOR_ENCRYPTION_KEY is missing or invalid."""


def _load_fernet(key: str | None = None) -> Fernet:
    raw = key or os.environ.get("TERMINATOR_ENCRYPTION_KEY")
    if not raw:
        raise EncryptionKeyError(
            "TERMINATOR_ENCRYPTION_KEY is not set. Generate one with: "
            "python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'"
        )
    try:
        return Fernet(raw.encode("utf-8"))
    except Exception as exc:
        raise EncryptionKeyError(f"Invalid TERMINATOR_ENCRYPTION_KEY: {exc}") from exc


def encrypt_session_state(storage_state: dict[str, Any], *, key: str | None = None) -> bytes:
    fernet = _load_fernet(key)
    payload = json.dumps(storage_state, separators=(",", ":")).encode("utf-8")
    return fernet.encrypt(payload)


def decrypt_session_state(ciphertext: bytes, *, key: str | None = None) -> dict[str, Any]:
    fernet = _load_fernet(key)
    plaintext = fernet.decrypt(ciphertext)
    return dict(json.loads(plaintext.decode("utf-8")))
