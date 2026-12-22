"""Throwaway-profile session health probe.

Loads the candidate storageState in a fresh headless Chromium context, visits
the platform home URL, and verifies it comes back logged in (not on a login wall).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from backend.accounts.platforms import get_platform_spec
from backend.tools.browser import BrowserSession

_HANDLE_RE = re.compile(r"@([A-Za-z0-9_.-]{2,40})")


@dataclass(frozen=True)
class HealthProbeResult:
    ok: bool
    handle: str | None = None
    reason: str | None = None
    final_url: str | None = None


async def run_health_probe(platform: str, storage_state: dict[str, Any]) -> HealthProbeResult:
    """Open the platform home page in a throwaway Playwright context and verify logged-in state."""
    spec = get_platform_spec(platform)
    try:
        async with BrowserSession(headless=True, storage_state=storage_state) as session:
            page = session.page
            await page.goto(spec.home_url, wait_until="domcontentloaded", timeout=20000)
            try:
                await page.wait_for_load_state("networkidle", timeout=5000)
            except Exception:
                pass

            final_url = page.url
            parsed = urlparse(final_url)
            path_l = parsed.path.lower()

            for marker in spec.login_url_markers:
                if marker in path_l:
                    return HealthProbeResult(
                        ok=False,
                        final_url=final_url,
                        reason=f"Redirected to sign-in or challenge page ({final_url}).",
                    )

            # Generic check for visible password input indicating a login wall.
            password_inputs = await page.locator("input[type='password']:visible").count()
            if password_inputs > 0:
                return HealthProbeResult(
                    ok=False,
                    final_url=final_url,
                    reason=f"Login wall detected (visible password input) on {final_url}.",
                )

            handle: str | None = None
            try:
                text = await page.evaluate("() => (document.body ? document.body.innerText.slice(0, 4000) : '')")
                match = _HANDLE_RE.search(text or "")
                if match:
                    handle = "@" + match.group(1)
            except Exception:
                handle = None

            return HealthProbeResult(ok=True, handle=handle, final_url=final_url)
    except Exception as exc:
        return HealthProbeResult(ok=False, reason=f"Health probe error: {exc}")
