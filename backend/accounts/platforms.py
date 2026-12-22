"""Exact platform definitions for X, Instagram, Facebook, and Reddit."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class PlatformSpec:
    key: str
    display_name: str
    required_cookies: tuple[str, ...]
    primary_session_cookie: str
    domain_allowlist: tuple[str, ...]
    home_url: str
    login_url_markers: tuple[str, ...]


PLATFORM_SPECS: dict[str, PlatformSpec] = {
    "x": PlatformSpec(
        key="x",
        display_name="X",
        required_cookies=("auth_token", "ct0", "twid"),
        primary_session_cookie="auth_token",
        domain_allowlist=(".x.com", "x.com", ".twitter.com", "twitter.com"),
        home_url="https://x.com/home",
        login_url_markers=("/i/flow/login", "/login", "/account/access"),
    ),
    "instagram": PlatformSpec(
        key="instagram",
        display_name="Instagram",
        required_cookies=("sessionid", "csrftoken", "ds_user_id"),
        primary_session_cookie="sessionid",
        domain_allowlist=(".instagram.com", "instagram.com"),
        home_url="https://www.instagram.com/",
        login_url_markers=("/accounts/login", "/challenge"),
    ),
    "facebook": PlatformSpec(
        key="facebook",
        display_name="Facebook",
        required_cookies=("c_user", "xs", "datr"),
        primary_session_cookie="c_user",
        domain_allowlist=(".facebook.com", "facebook.com"),
        home_url="https://www.facebook.com/",
        login_url_markers=("/login", "/checkpoint", "/recover"),
    ),
    "reddit": PlatformSpec(
        key="reddit",
        display_name="Reddit",
        required_cookies=("reddit_session",),
        primary_session_cookie="reddit_session",
        domain_allowlist=(".reddit.com", "reddit.com"),
        home_url="https://www.reddit.com/",
        login_url_markers=("/login", "/register"),
    ),
}

CANONICAL_PLATFORMS: tuple[str, ...] = ("x", "instagram", "facebook", "reddit")


def get_platform_spec(platform: str) -> PlatformSpec:
    key = platform.strip().lower()
    if key not in PLATFORM_SPECS:
        raise ValueError(
            f"Unsupported platform {platform!r}. Allowed: {', '.join(CANONICAL_PLATFORMS)}."
        )
    return PLATFORM_SPECS[key]


def is_domain_allowed(domain: str, spec: PlatformSpec) -> bool:
    """Return True iff `domain` matches the platform's exact allowlist or a subdomain of it."""
    norm = domain.strip().lower().lstrip(".")
    if not norm:
        return False
    for allowed in spec.domain_allowlist:
        base = allowed.lstrip(".").lower()
        if norm == base or norm.endswith("." + base):
            return True
    return False
