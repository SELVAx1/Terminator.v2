"""Shared approval-gating rules used identically by UniversalToolSurface and ReplayToolSurface."""

from __future__ import annotations

import re
from urllib.parse import urlsplit, urlunsplit

from backend.tools.gate import ApprovalGate
from backend.tools.models import ToolError

_IG_SHORTCODE_RE = re.compile(
    r"^/(?:[^/]+/)?(p|reel|tv)/([^/]+)/?$",
    re.IGNORECASE,
)


def canonicalize_item_url(url: str) -> str:
    """Normalize equivalent permalink variants to one identity without loosening item scope.

    Examples:
    - Strips fragments and trailing slashes (except root '/').
    - Canonicalizes Instagram '/<username>/p/<code>/' and '/p/<code>/' to
      'https://www.instagram.com/p/<code>' (same for '/reel/' and '/tv/').
    """
    raw = (url or "").strip()
    if not raw:
        return raw
    try:
        parts = urlsplit(raw)
    except Exception:
        return raw
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return raw
    scheme = parts.scheme.lower()
    host = parts.netloc.lower()
    path = parts.path or "/"
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/")
    if host in ("instagram.com", "www.instagram.com"):
        host = "www.instagram.com"
        m = _IG_SHORTCODE_RE.match(path)
        if m:
            path = f"/{m.group(1).lower()}/{m.group(2)}"
    return urlunsplit((scheme, host, path, parts.query, ""))

DESTRUCTIVE_NAME_RE = re.compile(
    r"\b(delete|remove|discard|confirm delete|trash|unpublish|unlike|undo|unrepost|unretweet|unsave|unbookmark|unvote|unreact|unfollow)\b",
    re.IGNORECASE,
)
SINGLE_CLICK_UNDO_RE = re.compile(
    r"\b(unlike|unsave|unbookmark|unvote|unreact|unfollow)\b",
    re.IGNORECASE,
)
CANCEL_NAME_RE = re.compile(
    r"\b(cancel|close|dismiss|keep|no|back|not now|maybe later|no thanks|skip|never mind|ignore)\b",
    re.IGNORECASE,
)
ACTIVATION_KEYS = frozenset({"enter", "return", "space", " "})


def is_safe_dialog_dismiss(
    *,
    action: str,
    role: str,
    name: str,
    in_dialog: bool,
) -> bool:
    """Non-destructive dismiss/cancel button inside a dialog or alertdialog."""
    if action != "click" or not in_dialog:
        return False
    if role.lower() != "button":
        return False
    text = (name or "").strip()
    if not text or DESTRUCTIVE_NAME_RE.search(text):
        return False
    return bool(CANCEL_NAME_RE.search(text))


def is_safe_link_navigation(
    *,
    action: str,
    role: str,
    name: str,
    has_href: bool = False,
) -> bool:
    """Non-destructive role='link' or anchor-backed role='tab' click is read-only navigation."""
    if action != "click":
        return False
    if DESTRUCTIVE_NAME_RE.search(name or ""):
        return False
    role_l = role.lower()
    if role_l == "link":
        return True
    if role_l == "tab" and has_href:
        return True
    return False


def check_gate_default_deny(
    gate: ApprovalGate,
    *,
    action: str,
    ref: str | None,
    role: str,
    name: str,
    in_dialog: bool,
    owner_url: str,
    page_url: str,
    has_href: bool = False,
) -> str:
    """Default-deny approval check keyed to owning item permalink URL.

    Allows clicking a non-destructive role='link' or anchor-backed role='tab'
    as read-only navigation.
    """
    if is_safe_link_navigation(action=action, role=role, name=name, has_href=has_href):
        return page_url
    if is_safe_dialog_dismiss(action=action, role=role, name=name, in_dialog=in_dialog):
        return page_url

    target_key = owner_url
    target_state = gate.approval_state(target_key)

    if in_dialog and owner_url == page_url and target_state is None:
        armed = gate.armed_urls()
        if len(armed) == 1:
            target_key = next(iter(armed))
            target_state = gate.approval_state(target_key)

    if not gate.is_url_approved(target_key) or target_state in (None, "acted"):
        reason = (
            "approval for this item was already acted or consumed"
            if target_state == "acted"
            else "item URL is not in the active approved set"
        )
        raise ToolError(
            f"Approval gate blocked {action} on ref '{ref}' ({role} {name!r}) "
            f"for item '{target_key}': {reason}. Call request_removal(targets) first."
        )
    return target_key
