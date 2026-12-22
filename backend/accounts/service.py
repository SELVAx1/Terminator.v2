"""Account service enforcing encryption, single-use extension codes, health probe, and lifecycle rules."""

from __future__ import annotations

import logging
import os
import secrets
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

from cryptography.fernet import InvalidToken

from backend.accounts.platforms import CANONICAL_PLATFORMS, get_platform_spec
from backend.accounts.probe import HealthProbeResult, run_health_probe
from backend.accounts.validation import (
    chrome_cookies_to_playwright,
    validate_and_normalize_storage_state,
)
from backend.db.crypto import EncryptionKeyError, decrypt_session_state, encrypt_session_state
from backend.db.models import AccountRecord, utc_now
from backend.db.repository import RunRepository

logger = logging.getLogger(__name__)

PAIRING_CODE_TTL_SECONDS = 300  # 5 minutes
ORPHAN_SWEEP_MAX_AGE_SECONDS = 24 * 60 * 60  # 24 hours

ProbeFn = Callable[[str, dict[str, Any]], Awaitable[HealthProbeResult]]


class AccountServiceError(RuntimeError):
    """Raised loudly when account connection, decryption, or run binding fails."""


def _account_view_for_platform(
    platform: str,
    record: AccountRecord | None,
    has_ciphertext: bool,
    decrypt_failed: bool,
) -> dict[str, Any]:
    spec = get_platform_spec(platform)
    now = utc_now()
    if record is None:
        return {
            "id": None,
            "platform": spec.key,
            "display_name": spec.display_name,
            "handle": None,
            "expiry": None,
            "status": "not_connected",
            "daily_action_count": 0,
            "daily_action_limit": 30,
            "required_cookies": list(spec.required_cookies),
            "domain_allowlist": list(spec.domain_allowlist),
            "last_error": None,
        }

    status = record.status
    last_error = record.last_error
    if decrypt_failed:
        status = "needs_reconnect"
    elif has_ciphertext and record.expiry is not None:
        if record.expiry <= now:
            # Item 1: expired sessions report needs_reconnect (never expired / never deleted).
            status = "needs_reconnect"
            if not last_error:
                last_error = f"Session expired on {record.expiry.date().isoformat()}."
        elif record.expiry - now < timedelta(hours=48) and status == "connected":
            status = "expiring_soon"
    elif not has_ciphertext and status in ("connected", "expiring_soon"):
        status = "not_connected"

    daily_count = record.daily_action_count
    if record.daily_action_date and record.daily_action_date != now.date().isoformat():
        daily_count = 0

    return {
        "id": record.id,
        "platform": spec.key,
        "display_name": spec.display_name,
        "handle": record.handle or record.label or None,
        "expiry": record.expiry.isoformat() if record.expiry else None,
        "status": status,
        "daily_action_count": daily_count,
        "daily_action_limit": record.daily_action_limit,
        "required_cookies": list(spec.required_cookies),
        "primary_session_cookie": spec.primary_session_cookie,
        "domain_allowlist": list(spec.domain_allowlist),
        "last_error": last_error,
    }


def sweep_orphaned_session_files(
    session_dir: Path,
    repo: RunRepository,
    *,
    now_ts: float | None = None,
) -> list[Path]:
    """Delete session files ONLY when owning account row is absent AND file is > 24h old.

    If the ownership lookup fails for any reason, do NOTHING at all and log loudly.
    """
    if not session_dir.exists():
        return []

    try:
        accounts = repo.list_accounts()
    except Exception as exc:
        logger.error("Startup sweep aborted because account ownership lookup failed: %s", exc)
        return []

    known_ids = {a.id for a in accounts}
    known_platforms = {a.platform.lower() for a in accounts}
    current = now_ts if now_ts is not None else time.time()
    deleted: list[Path] = []

    for path in session_dir.iterdir():
        if not path.is_file():
            continue
        stem = path.stem.lower()
        if stem in known_ids or stem in known_platforms:
            continue
        age_seconds = current - path.stat().st_mtime
        if age_seconds > ORPHAN_SWEEP_MAX_AGE_SECONDS:
            path.unlink()
            deleted.append(path)
            logger.info("Startup sweep removed orphaned session file (>24h old): %s", path)

    return deleted


class AccountService:
    """High-level manager for the 4 canonical platform accounts."""

    def __init__(self, repo: RunRepository, *, probe_fn: ProbeFn | None = None) -> None:
        self._repo = repo
        self._probe_fn: ProbeFn = probe_fn or run_health_probe

    def list_platform_accounts(self) -> list[dict[str, Any]]:
        records = {a.platform.lower(): a for a in self._repo.list_accounts()}
        views: list[dict[str, Any]] = []
        for platform in CANONICAL_PLATFORMS:
            rec = records.get(platform)
            has_blob = False
            decrypt_failed = False
            if rec is not None:
                blob = self._repo.get_account_encrypted_state(platform)
                has_blob = blob is not None
                if blob is not None:
                    try:
                        decrypt_session_state(blob)
                    except (InvalidToken, ValueError, TypeError, EncryptionKeyError) as exc:
                        detail = str(exc).strip() or f"{type(exc).__name__} (corrupt ciphertext or mismatched key)"
                        logger.warning("Account '%s' ciphertext could not be decrypted: %s", platform, detail)
                        decrypt_failed = True
                        if rec.status != "needs_reconnect":
                            rec = self._repo.upsert_account(
                                rec.model_copy(
                                    update={
                                        "status": "needs_reconnect",
                                        "last_error": f"Stored session cannot be decrypted: {detail}",
                                    }
                                )
                            )
            views.append(_account_view_for_platform(platform, rec, has_blob, decrypt_failed))
        return views

    def mint_extension_code(self, platform: str, *, session_id: str | None = None) -> dict[str, Any]:
        spec = get_platform_spec(platform)
        code = secrets.token_urlsafe(12)
        expires_at = utc_now() + timedelta(seconds=PAIRING_CODE_TTL_SECONDS)
        record = self._repo.create_extension_code(
            code, spec.key, expires_at, session_id=session_id
        )
        return {
            "code": record["code"],
            "platform": record["platform"],
            "expires_at": record["expires_at"],
            "ttl_seconds": PAIRING_CODE_TTL_SECONDS,
        }

    async def connect_via_extension(
        self,
        *,
        code: str,
        platform: str,
        cookies: list[dict[str, Any]],
        session_id: str | None = None,
    ) -> dict[str, Any]:
        spec = get_platform_spec(platform)
        # Single-use, 5-minute TTL, exact platform AND requesting session match enforced atomically.
        try:
            self._repo.consume_extension_code_atomically(
                code.strip(), spec.key, session_id=session_id
            )
        except (KeyError, RuntimeError) as exc:
            raise AccountServiceError(str(exc)) from exc

        pw_cookies = chrome_cookies_to_playwright(cookies)
        return await self.connect_via_paste(
            platform=spec.key,
            storage_state={"cookies": pw_cookies, "origins": []},
        )

    async def connect_via_paste(
        self,
        *,
        platform: str,
        storage_state: dict[str, Any] | str,
    ) -> dict[str, Any]:
        spec = get_platform_spec(platform)

        # Refuse to store if encryption key is absent — never write plaintext!
        if not os.environ.get("TERMINATOR_ENCRYPTION_KEY"):
            raise EncryptionKeyError(
                "TERMINATOR_ENCRYPTION_KEY is not set. Refusing to store session state without encryption."
            )

        validated = validate_and_normalize_storage_state(spec.key, storage_state)

        # Health probe runs in a throwaway profile BEFORE anything is stored.
        probe = await self._probe_fn(spec.key, validated.storage_state)
        if not probe.ok:
            raise AccountServiceError(
                f"Health probe failed for {spec.display_name}: {probe.reason or 'not logged in'}. Nothing was stored."
            )

        try:
            ciphertext = encrypt_session_state(validated.storage_state)
        except EncryptionKeyError:
            raise
        except Exception as exc:
            # Failed encrypt keeps caller plaintext untouched and logs loudly without storing plaintext.
            logger.error("Failed to encrypt session state for %s: %s", spec.key, exc)
            raise AccountServiceError(f"Failed to encrypt session state for {spec.display_name}: {exc}") from exc

        existing = self._repo.get_account_by_platform(spec.key)
        today_str = datetime.now(timezone.utc).date().isoformat()
        record = AccountRecord(
            id=existing.id if existing else AccountRecord(platform=spec.key, label="").id,
            platform=spec.key,
            label=probe.handle or (existing.label if existing else spec.display_name),
            handle=probe.handle or (existing.handle if existing else None),
            expiry=validated.expires_at,
            status=validated.status,  # type: ignore[arg-type]
            daily_action_count=existing.daily_action_count if (existing and existing.daily_action_date == today_str) else 0,
            daily_action_date=today_str,
            last_error=None,
        )
        saved = self._repo.upsert_account(record, encrypted_session_state=ciphertext)
        return _account_view_for_platform(spec.key, saved, True, False)

    def disconnect(self, platform: str) -> dict[str, Any]:
        """Explicit user disconnect trigger — removes stored encrypted state."""
        spec = get_platform_spec(platform)
        self._repo.delete_account_session(spec.key)
        return _account_view_for_platform(spec.key, None, False, False)

    def resolve_for_run(self, platform: str) -> tuple[AccountRecord, dict[str, Any]]:
        """Decrypt and return the bound account for a run; refuse loudly if unavailable or invalid.

        Never silently deletes state on corrupt ciphertext; marks 'needs_reconnect'.
        Deletes stored state ONLY if detected expired (explicit lifecycle trigger #2).
        """
        spec = get_platform_spec(platform)
        record = self._repo.get_account_by_platform(spec.key)
        if record is None:
            raise AccountServiceError(
                f"No connected {spec.display_name} account. Connect {spec.display_name} before starting this run."
            )

        blob = self._repo.get_account_encrypted_state(spec.key)
        if blob is None:
            raise AccountServiceError(
                f"{spec.display_name} has no stored session state. Connect {spec.display_name} first."
            )

        if record.expiry is not None and record.expiry <= utc_now():
            # Item 1: expiry MUST NEVER delete stored state or account row.
            exp_date = record.expiry.date().isoformat()
            msg = f"Session expired on {exp_date} ({record.expiry.isoformat()}). Reconnect {spec.display_name}."
            self._repo.upsert_account(
                record.model_copy(update={"status": "needs_reconnect", "last_error": msg})
            )
            raise AccountServiceError(f"{spec.display_name} {msg}")

        try:
            decrypted = decrypt_session_state(blob)
        except (InvalidToken, ValueError, TypeError, EncryptionKeyError) as exc:
            detail = str(exc).strip() or f"{type(exc).__name__} (corrupt ciphertext or mismatched key)"
            self._repo.upsert_account(
                record.model_copy(
                    update={"status": "needs_reconnect", "last_error": f"Decryption failed: {detail}"}
                )
            )
            raise AccountServiceError(
                f"{spec.display_name} session needs reconnect (stored state cannot be decrypted: {detail})."
            ) from exc

        return record, decrypted
