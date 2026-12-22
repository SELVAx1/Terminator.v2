"""Accounts, session validation, health probes, and Chrome extension pairing."""

from backend.accounts.platforms import (
    CANONICAL_PLATFORMS,
    PLATFORM_SPECS,
    PlatformSpec,
    get_platform_spec,
    is_domain_allowed,
)
from backend.accounts.probe import HealthProbeResult, run_health_probe
from backend.accounts.service import AccountService, AccountServiceError, sweep_orphaned_session_files
from backend.accounts.validation import (
    CookieValidationError,
    ValidatedSession,
    chrome_cookies_to_playwright,
    validate_and_normalize_storage_state,
)

__all__ = [
    "AccountService",
    "AccountServiceError",
    "CANONICAL_PLATFORMS",
    "CookieValidationError",
    "HealthProbeResult",
    "PLATFORM_SPECS",
    "PlatformSpec",
    "ValidatedSession",
    "chrome_cookies_to_playwright",
    "get_platform_spec",
    "is_domain_allowed",
    "run_health_probe",
    "sweep_orphaned_session_files",
    "validate_and_normalize_storage_state",
]
