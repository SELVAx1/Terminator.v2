"""Strict cookie/storageState validation, Chrome->Playwright mapping, and expiry rules."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlparse

from backend.accounts.platforms import PlatformSpec, get_platform_spec, is_domain_allowed

MAX_EXPIRY_DAYS = 90
FALLBACK_EXPIRY_DAYS = 30
MIN_REMAINING_MINUTES = 10
EXPIRING_SOON_HOURS = 48


class CookieValidationError(ValueError):
    """Raised loudly when pasted or extension-supplied cookies fail validation."""


@dataclass(frozen=True)
class ValidatedSession:
    platform: str
    storage_state: dict[str, Any]
    expires_at: datetime
    status: str  # 'connected' or 'expiring_soon'


def _map_same_site(raw: str | None) -> str:
    if not raw:
        return "Lax"
    val = str(raw).strip().lower()
    if val in ("no_restriction", "none"):
        return "None"
    if val == "strict":
        return "Strict"
    return "Lax"


def chrome_cookies_to_playwright(cookies: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Convert Chrome MV3 chrome.cookies shapes into Playwright storageState cookies."""
    mapped: list[dict[str, Any]] = []
    for c in cookies:
        if not isinstance(c, dict):
            continue
        name = c.get("name")
        value = c.get("value")
        domain = c.get("domain")
        if not name or domain is None:
            continue
        item: dict[str, Any] = {
            "name": str(name),
            "value": "" if value is None else str(value),
            "domain": str(domain),
            "path": str(c.get("path") or "/"),
            "httpOnly": bool(c.get("httpOnly", False)),
            "secure": bool(c.get("secure", True)),
            "sameSite": _map_same_site(c.get("sameSite")),
        }
        exp = c.get("expirationDate", c.get("expires"))
        if isinstance(exp, (int, float)) and exp > 0:
            item["expires"] = float(exp)
        else:
            item["expires"] = -1
        mapped.append(item)
    return mapped


def _compute_expiry(primary_cookie: dict[str, Any], now: datetime) -> tuple[datetime, str]:
    """Compute expiry strictly from the platform's primary session cookie.

    Capped at 90 days; falls back to 30 days when the cookie carries no expiry;
    rejects when under 10 minutes remain.
    """
    cap = now + timedelta(days=MAX_EXPIRY_DAYS)
    exp = primary_cookie.get("expires")
    if isinstance(exp, (int, float)) and exp > 0:
        raw_dt = datetime.fromtimestamp(float(exp), tz=timezone.utc)
        expires_at = min(raw_dt, cap)
    else:
        expires_at = now + timedelta(days=FALLBACK_EXPIRY_DAYS)

    remaining = expires_at - now
    if remaining < timedelta(minutes=MIN_REMAINING_MINUTES):
        mins = max(0, int(remaining.total_seconds() // 60))
        raise CookieValidationError(
            f"Primary session cookie '{primary_cookie.get('name')}' expires too soon "
            f"({mins} minute(s) left; minimum {MIN_REMAINING_MINUTES} minutes required)."
        )

    status = "expiring_soon" if remaining < timedelta(hours=EXPIRING_SOON_HOURS) else "connected"
    return expires_at, status


def validate_and_normalize_storage_state(
    platform: str,
    raw_state: dict[str, Any] | str,
    *,
    now: datetime | None = None,
) -> ValidatedSession:
    """Validate cookies strictly against platform allowlist, required auth names, and expiry rules."""
    spec: PlatformSpec = get_platform_spec(platform)
    current = now or datetime.now(timezone.utc)

    if isinstance(raw_state, str):
        try:
            parsed = json.loads(raw_state)
        except json.JSONDecodeError as exc:
            raise CookieValidationError(f"Invalid storageState JSON: {exc}") from exc
    elif isinstance(raw_state, dict):
        parsed = raw_state
    else:
        raise CookieValidationError("storageState must be a JSON object or JSON string.")

    cookies = parsed.get("cookies")
    if not isinstance(cookies, list) or not cookies:
        raise CookieValidationError("storageState must contain a non-empty 'cookies' array.")

    normalized_cookies: list[dict[str, Any]] = []
    bad_domains: list[str] = []
    for c in cookies:
        if not isinstance(c, dict):
            raise CookieValidationError("Every cookie entry must be an object.")
        domain = str(c.get("domain") or "")
        if not is_domain_allowed(domain, spec):
            bad_domains.append(domain or "<empty>")
            continue
        name = str(c.get("name") or "")
        if not name:
            continue
        exp_raw = c.get("expires")
        exp_val = float(exp_raw) if isinstance(exp_raw, (int, float)) else -1
        normalized_cookies.append(
            {
                "name": name,
                "value": "" if c.get("value") is None else str(c.get("value")),
                "domain": domain,
                "path": str(c.get("path") or "/"),
                "expires": exp_val,
                "httpOnly": bool(c.get("httpOnly", False)),
                "secure": bool(c.get("secure", True)),
                "sameSite": _map_same_site(c.get("sameSite")),
            }
        )

    if bad_domains:
        unique_bad = ", ".join(sorted(set(bad_domains)))
        allowed = ", ".join(spec.domain_allowlist)
        raise CookieValidationError(
            f"Cookie domain(s) outside {spec.display_name} allowlist ({allowed}): {unique_bad}"
        )

    by_name: dict[str, dict[str, Any]] = {}
    for c in normalized_cookies:
        # Prefer non-empty cookie value if duplicates exist across subdomains.
        existing = by_name.get(c["name"])
        if existing is None or (not existing["value"] and c["value"]):
            by_name[c["name"]] = c

    missing_or_empty = [
        req for req in spec.required_cookies if req not in by_name or not by_name[req]["value"].strip()
    ]
    if missing_or_empty:
        raise CookieValidationError(
            f"Missing or empty required auth cookie(s) for {spec.display_name}: {', '.join(missing_or_empty)}"
        )

    primary_cookie = by_name[spec.primary_session_cookie]
    expires_at, status = _compute_expiry(primary_cookie, current)

    raw_origins = parsed.get("origins")
    origins: list[dict[str, Any]] = []
    if isinstance(raw_origins, list):
        bad_origins: list[str] = []
        for entry in raw_origins:
            if not isinstance(entry, dict):
                raise CookieValidationError("Every origin entry must be an object.")
            origin_url = str(entry.get("origin") or "")
            host = (urlparse(origin_url).hostname or "").strip().lower()
            if not host or not is_domain_allowed(host, spec):
                bad_origins.append(origin_url or "<empty>")
            else:
                origins.append(entry)
        if bad_origins:
            allowed = ", ".join(spec.domain_allowlist)
            raise CookieValidationError(
                f"Origin(s) outside {spec.display_name} allowlist ({allowed}): {', '.join(bad_origins)}"
            )
    normalized_state = {"cookies": normalized_cookies, "origins": origins}

    return ValidatedSession(
        platform=spec.key,
        storage_state=normalized_state,
        expires_at=expires_at,
        status=status,
    )
