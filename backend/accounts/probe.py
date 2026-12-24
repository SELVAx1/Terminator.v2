"""Throwaway-profile session health probe using the shared BrowserContextConfig.

Reads the handle ONLY from explicit logged-in-user identity elements — never by
scraping arbitrary @mentions from page body text. Returns None when uncertain.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from backend.accounts.platforms import get_platform_spec
from backend.tools.browser import BrowserSession, DEFAULT_BROWSER_CONFIG


@dataclass(frozen=True)
class HealthProbeResult:
    ok: bool
    handle: str | None = None
    reason: str | None = None
    final_url: str | None = None


_EXPLICIT_HANDLE_JS = r"""
(platform) => {
  const cleanHandle = (raw) => {
    if (!raw) return null;
    const trimmed = String(raw).trim().replace(/^\/+/, '').replace(/\/.*$/, '');
    if (!trimmed) return null;
    return trimmed.startsWith('@') ? trimmed : '@' + trimmed;
  };
  // Generic explicit current-user metadata attributes.
  const meta = document.querySelector('meta[name="current-user-handle"]');
  if (meta && meta.content) return cleanHandle(meta.content);
  const explicitEl = document.querySelector('[data-current-user-handle], [data-testid="logged-in-user-handle"]');
  if (explicitEl) {
    const val = explicitEl.getAttribute('data-current-user-handle') || explicitEl.textContent;
    const h = cleanHandle(val);
    if (h) return h;
  }
  // X logged-in owner profile nav link or account switcher button.
  if (platform === 'x') {
    const profileLink = document.querySelector('a[data-testid="AppTabBar_Profile_Link"][href]');
    if (profileLink) {
      const href = profileLink.getAttribute('href') || '';
      const seg = href.replace(/^\/+/, '').split('/')[0];
      if (seg && !['home', 'explore', 'notifications', 'messages', 'settings', 'i'].includes(seg)) {
        return '@' + seg;
      }
    }
    const switcher = document.querySelector('[data-testid="SideNav_AccountSwitcher_Button"]');
    if (switcher && switcher.innerText) {
      const m = switcher.innerText.match(/@([A-Za-z0-9_]{1,15})\b/);
      if (m) return '@' + m[1];
    }
  }
  // Instagram logged-in owner profile link (never feed avatars).
  if (platform === 'instagram') {
    const reserved = new Set([
      'explore', 'reels', 'direct', 'accounts', 'stories', 'p', 'reel', 'tv',
      'notifications', 'create', 'about', 'legal', 'directory', 'your_activity',
    ]);
    const fromAnchor = (a) => {
      if (!a) return null;
      const href = (a.getAttribute('href') || '').trim();
      const m = href.match(/^\/([A-Za-z0-9._]{1,30})\/?$/);
      if (!m) return null;
      const user = m[1];
      if (reserved.has(user.toLowerCase())) return null;
      return '@' + user;
    };
    const navAnchors = document.querySelectorAll('nav a[href^="/"], [role="navigation"] a[href^="/"]');
    for (const a of navAnchors) {
      const h = fromAnchor(a);
      if (!h) continue;
      const img = a.querySelector('img[alt]');
      const alt = (img && img.getAttribute('alt') || '').toLowerCase();
      const text = (a.textContent || '').trim().toLowerCase();
      const label = (a.getAttribute('aria-label') || '').toLowerCase();
      if (alt.includes('profile picture') || text === 'profile' || label === 'profile') {
        return h;
      }
    }
    // Fallback: any anchor whose own img alt is "<user>'s profile picture" matching its href.
    const pics = document.querySelectorAll('a[href^="/"] img[alt*="profile picture" i]');
    for (const img of pics) {
      const a = img.closest('a[href^="/"]');
      const h = fromAnchor(a);
      if (!h) continue;
      const user = h.slice(1).toLowerCase();
      const alt = (img.getAttribute('alt') || '').toLowerCase();
      if (alt.startsWith(user + "'s profile picture") && !a.closest('article, main')) {
        return h;
      }
    }
  }
  // Facebook logged-in owner profile link (aria-label only; never feed links).
  if (platform === 'facebook') {
    const profileLink = document.querySelector(
      'a[aria-label="Your profile"][href], a[aria-label="Profile"][href]'
    );
    if (profileLink) {
      const href = profileLink.getAttribute('href') || '';
      const idMatch = href.match(/[?&]id=(\d+)/);
      if (idMatch) return 'id:' + idMatch[1];
      const pathMatch = href.match(/^https?:\/\/(?:www\.)?facebook\.com\/([A-Za-z0-9.]+)\/?(?:$|\?)/i)
        || href.match(/^\/([A-Za-z0-9.]+)\/?(?:$|\?)/);
      if (pathMatch) {
        const seg = pathMatch[1];
        if (!['profile.php', 'home.php', 'watch', 'marketplace', 'groups', 'gaming', 'friends'].includes(seg.toLowerCase())) {
          return '@' + seg;
        }
      }
    }
  }
  // Reddit explicit current-user attribute when rendered.
  if (platform === 'reddit') {
    const userDrawer = document.querySelector('shreddit-app[user-name]');
    if (userDrawer) {
      const u = userDrawer.getAttribute('user-name');
      if (u) return 'u/' + u.replace(/^u\//, '');
    }
  }
  return null;
}
"""


async def run_health_probe(platform: str, storage_state: dict[str, Any]) -> HealthProbeResult:
    """Open the platform home page in a throwaway Playwright context using DEFAULT_BROWSER_CONFIG."""
    spec = get_platform_spec(platform)
    headless = os.environ.get("TERMINATOR_HEADLESS", "false").lower() in ("1", "true", "yes")
    try:
        async with BrowserSession(
            headless=headless,
            config=DEFAULT_BROWSER_CONFIG,
            storage_state=storage_state,
        ) as session:
            page = session.page
            resp = await page.goto(spec.home_url, wait_until="domcontentloaded", timeout=20000)
            try:
                await page.wait_for_load_state("networkidle", timeout=5000)
            except Exception:
                pass

            status_code = resp.status if resp is not None else None
            final_url = page.url
            if status_code is not None and status_code >= 400:
                return HealthProbeResult(
                    ok=False,
                    final_url=final_url,
                    reason=(
                        f"{spec.display_name} returned HTTP {status_code} on {final_url}. "
                        "If running headless, set TERMINATOR_HEADLESS=false (default)."
                    ),
                )

            parsed = urlparse(final_url)
            path_l = parsed.path.lower()

            for marker in spec.login_url_markers:
                if marker in path_l:
                    return HealthProbeResult(
                        ok=False,
                        final_url=final_url,
                        reason=f"Redirected to sign-in or challenge page ({final_url}).",
                    )

            password_inputs = await page.locator("input[type='password']:visible").count()
            if password_inputs > 0:
                return HealthProbeResult(
                    ok=False,
                    final_url=final_url,
                    reason=f"Login wall detected (visible password input) on {final_url}.",
                )

            if spec.key == "x":
                try:
                    await page.locator(
                        'a[data-testid="AppTabBar_Profile_Link"][href], [data-testid="SideNav_AccountSwitcher_Button"]'
                    ).first.wait_for(state="attached", timeout=4000)
                except Exception:
                    pass
            elif spec.key == "instagram":
                try:
                    await page.locator('nav a[href^="/"], a[href^="/"] img[alt*="profile picture" i]').first.wait_for(
                        state="attached", timeout=4000
                    )
                except Exception:
                    pass
            elif spec.key == "facebook":
                try:
                    await page.locator(
                        'a[aria-label="Your profile"][href], a[aria-label="Profile"][href]'
                    ).first.wait_for(state="attached", timeout=4000)
                except Exception:
                    pass

            handle: str | None = None
            try:
                handle = await page.evaluate(_EXPLICIT_HANDLE_JS, spec.key)
            except Exception:
                handle = None

            return HealthProbeResult(ok=True, handle=handle, final_url=final_url)
    except Exception as exc:
        return HealthProbeResult(ok=False, reason=f"Health probe error: {exc}")
