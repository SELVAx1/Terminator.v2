"""Unit tests for explicit owner-only handle extraction in backend.accounts.probe."""

from __future__ import annotations

import pytest

from backend.accounts.probe import _EXPLICIT_HANDLE_JS
from backend.tools.browser import BrowserSession


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("platform", "html", "expected"),
    [
        (
            "x",
            '<nav><a data-testid="AppTabBar_Profile_Link" href="/suizues">Profile</a></nav>',
            "@suizues",
        ),
        (
            "x",
            '<button data-testid="SideNav_AccountSwitcher_Button"><span>Zues</span><span>@suizues</span></button>',
            "@suizues",
        ),
        (
            "instagram",
            (
                '<main><article><a href="/someone_else/"><img alt="someone_else\'s profile picture"></a></article></main>'
                '<nav><a href="/explore/">Explore</a>'
                '<a href="/inzone582026/"><img alt="inzone582026\'s profile picture">Profile</a></nav>'
            ),
            "@inzone582026",
        ),
        (
            "instagram",
            '<main><p>Mentions @other_person in feed</p></main>',
            None,
        ),
        (
            "facebook",
            '<a aria-label="Your profile" href="https://www.facebook.com/alex.rivera">Alex</a>',
            "@alex.rivera",
        ),
        (
            "reddit",
            '<shreddit-app user-name="demo_owner"></shreddit-app>',
            "u/demo_owner",
        ),
    ],
)
async def test_explicit_handle_js_extracts_owner_only(
    platform: str, html: str, expected: str | None
) -> None:
    async with BrowserSession(headless=True) as session:
        await session.page.set_content(f"<!doctype html><html><body>{html}</body></html>")
        got = await session.page.evaluate(_EXPLICIT_HANDLE_JS, platform)
        assert got == expected
