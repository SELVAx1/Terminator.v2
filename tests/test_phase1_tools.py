"""Phase 1 verification suite: universal tool surface + observe() contract.

Tests run against real Chromium and fixtures/test_page.html with a known DOM.
No mocks, no skips when Playwright is absent — failures surface loudly.
"""

from __future__ import annotations

import base64

import pytest

from backend.tools import (
    TOOL_NAMES,
    StaleRefError,
    ToolError,
    UnconfiguredApprovalGate,
    UniversalToolSurface,
)
from backend.tools.browser import BrowserSession


EXPECTED_EXACT_TOOLS = [
    "click",
    "extract",
    "goto",
    "observe",
    "press",
    "request_removal",
    "screenshot",
    "scroll",
    "type",
    "wait",
    "wait_for",
]


def _find(obs, *, role: str, name_contains: str | None = None):
    matches = []
    for el in obs.elements:
        if el.role != role:
            continue
        if name_contains is None or name_contains.lower() in el.name.lower():
            matches.append(el)
    return matches


def test_exact_universal_tool_surface() -> None:
    assert sorted(TOOL_NAMES) == EXPECTED_EXACT_TOOLS
    assert len(TOOL_NAMES) == 11


@pytest.mark.asyncio
async def test_observe_contract_pruning_landmarks_and_stability(local_fixture_url: str) -> None:
    async with BrowserSession(headless=True) as session:
        tools = UniversalToolSurface(session)
        nav = await tools.goto(local_fixture_url)
        assert nav.ok is True
        assert nav.details["status"] == 200

        obs1 = await tools.observe()
        obs2 = await tools.observe()

        # Stability: unchanged page produces identical snapshot hash and identical refs.
        assert obs1.snapshot_hash == obs2.snapshot_hash
        assert [(e.index, e.ref, e.role, e.name, e.state) for e in obs1.elements] == [
            (e.index, e.ref, e.role, e.name, e.state) for e in obs2.elements
        ]

        # Numbered list format with zero CSS selector leakage.
        assert "1. " in obs1.formatted
        assert "css=" not in obs1.formatted.lower()
        assert "xpath=" not in obs1.formatted.lower()
        assert "#" not in obs1.formatted.split("\n", 4)[4]  # No #id selectors in element lines
        assert "select-post" not in obs1.formatted
        assert "mystery-icon-btn" not in obs1.formatted

        # Landmarks and headings present.
        assert _find(obs1, role="banner")
        assert _find(obs1, role="navigation", name_contains="Primary navigation")
        assert _find(obs1, role="main")
        assert _find(obs1, role="complementary", name_contains="Account summary")
        assert _find(obs1, role="contentinfo")
        assert _find(obs1, role="heading", name_contains="Demo Profile")
        assert _find(obs1, role="heading", name_contains="Recent Posts")

        # Interactive states captured accurately.
        toggle = _find(obs1, role="button", name_contains="More options")[0]
        assert toggle.state.get("expanded") is False

        checkbox = _find(obs1, role="checkbox", name_contains="Include replies")[0]
        assert checkbox.state.get("checked") is True

        disabled_btn = _find(obs1, role="button", name_contains="Disabled Action")[0]
        assert disabled_btn.state.get("disabled") is True

        # Unnamed icon-only button IS retained so agent knows to call screenshot().
        unnamed_buttons = [el for el in obs1.elements if el.role == "button" and el.name == ""]
        assert len(unnamed_buttons) == 1
        assert "(unnamed)" in unnamed_buttons[0].format_line()

        # Hidden nodes MUST be dropped.
        all_text = obs1.formatted
        assert "Hidden Display Button" not in all_text
        assert "Should never appear in observe output" not in all_text
        assert "Hidden Visibility Button" not in all_text
        assert "Invisible paragraph" not in all_text
        assert "Hidden Attribute Button" not in all_text
        assert "Aria Hidden Button" not in all_text
        assert "Screen reader hidden text" not in all_text
        assert "Archive" not in all_text  # Inside hidden menu panel

        # Empty containers dropped (no generic/presentation noise).
        assert not _find(obs1, role="generic")
        assert not _find(obs1, role="presentation")
        assert not _find(obs1, role="none")


class _AllowListedTestGate:
    """Minimal test gate permitting only explicit URLs under Wave 1.1 default-deny."""

    def __init__(self, urls: set[str]) -> None:
        self._urls = set(urls)

    async def request_removal(self, targets):
        raise NotImplementedError

    def is_url_approved(self, url: str) -> bool:
        return url in self._urls

    def approval_state(self, url: str):
        return "unarmed" if url in self._urls else None

    def armed_urls(self) -> frozenset[str]:
        return frozenset()

    def arm_approved_url(self, url: str) -> None:
        return None

    def mark_url_acted(self, url: str) -> None:
        return None


@pytest.mark.asyncio
async def test_click_type_press_scroll_wait_for_wait_screenshot_extract(local_fixture_url: str) -> None:
    async with BrowserSession(headless=True) as session:
        tools = UniversalToolSurface(session, approval_gate=_AllowListedTestGate({local_fixture_url}))  # type: ignore[arg-type]
        await tools.goto(local_fixture_url)

        # click(ref) on toggle button updates aria-expanded & reveals Archive link.
        obs = await tools.observe()
        toggle = _find(obs, role="button", name_contains="More options")[0]
        res = await tools.click(toggle.ref)
        assert res.ok is True
        obs_after_toggle = await tools.observe()
        toggle_after = _find(obs_after_toggle, role="button", name_contains="More options")[0]
        assert toggle_after.state.get("expanded") is True
        assert _find(obs_after_toggle, role="link", name_contains="Archive")

        # Disabled button click fails loudly.
        disabled_btn = _find(obs_after_toggle, role="button", name_contains="Disabled Action")[0]
        with pytest.raises(ToolError, match="disabled"):
            await tools.click(disabled_btn.ref)

        # type(ref, text) + press(key).
        obs = await tools.observe()
        search_box = _find(obs, role="searchbox", name_contains="Search posts")[0]
        await tools.type(search_box.ref, "phone")
        await tools.press("Enter")
        obs = await tools.observe()
        assert "Searched: phone" in obs.formatted

        # scroll(direction, amount).
        scroll_res = await tools.scroll("down", 600)
        assert scroll_res.details["scrollY"] > 0
        scroll_up = await tools.scroll("up", 600)
        assert scroll_up.details["scrollY"] == scroll_res.details["scrollY"] - 600

        # wait_for(condition, timeout) catches delayed element appearance.
        obs = await tools.observe()
        trigger = _find(obs, role="button", name_contains="Load delayed banner")[0]
        await tools.click(trigger.ref)
        wf = await tools.wait_for("text:Delayed content loaded", timeout=3000)
        assert wf.ok is True

        # wait_for timeout fails loudly.
        with pytest.raises(ToolError, match="timed out"):
            await tools.wait_for("text:Definitely Never Appears", timeout=200)

        # wait(ms).
        w = await tools.wait(50)
        assert w.details["ms"] == 50

        # screenshot() returns real PNG bytes.
        shot = await tools.screenshot()
        assert shot.mime_type == "image/png"
        png_bytes = base64.b64decode(shot.data_base64)
        assert png_bytes.startswith(b"\x89PNG\r\n\x1a\n")
        assert shot.width == 1280 and shot.height == 800

        # extract(schema) pulls real structured data matching schema.
        extracted = await tools.extract(
            {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "post_count": {"type": "integer"},
                    "posts": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "title": {"type": "string"},
                                "date": {"type": "string"},
                                "url": {"type": "string"},
                                "text": {"type": "string"},
                            },
                        },
                    },
                    "nonexistent_magic_field": {"type": "string"},
                },
            }
        )
        assert extracted.data["title"] == "Terminator v2 — Known DOM Test Page"
        assert extracted.data["post_count"] == 3
        assert len(extracted.data["posts"]) == 3
        assert extracted.data["posts"][0]["title"] == "Post Alpha"
        assert extracted.data["posts"][0]["date"] == "2019-06-15T10:30:00Z"
        assert extracted.data["posts"][0]["url"] == "https://example.invalid/posts/p1"
        assert "nonexistent_magic_field" in extracted.unmatched_fields
        assert extracted.data["nonexistent_magic_field"] is None


@pytest.mark.asyncio
async def test_dom_drift_fails_loudly_and_never_clicks_wrong_element(local_fixture_url: str) -> None:
    async with BrowserSession(headless=True) as session:
        tools = UniversalToolSurface(
            session,
            approval_gate=_AllowListedTestGate({local_fixture_url, "https://example.invalid/posts/p1"}),  # type: ignore[arg-type]
        )
        await tools.goto(local_fixture_url)

        # Case 1: Action before any observe() fails loudly.
        with pytest.raises(StaleRefError, match="observe\\(\\) has not been called"):
            await tools.click("r00000000")

        # Case 2: Inserting a sibling <article> above Post Alpha shifts its unnamed article ref ->
        # fails loudly with StaleRefError and clicks nothing.
        obs = await tools.observe()
        alpha_btn = _find(obs, role="button", name_contains="Select Post Alpha")[0]
        await session.page.evaluate("window.__testHelpers.insertPostAtTop('p0', 'Post Zero')")
        with pytest.raises(StaleRefError):
            await tools.click(alpha_btn.ref)
        action_log = await session.page.evaluate("window.__actionLog")
        assert action_log == []  # NOTHING was clicked!

        # Case 3: Removing target element -> fails loudly.
        obs = await tools.observe()
        zero_btn = _find(obs, role="button", name_contains="Select Post Zero")[0]
        await session.page.evaluate("window.__testHelpers.removePost('p0')")
        with pytest.raises(StaleRefError) as exc_info:
            await tools.click(zero_btn.ref)
        assert "element_missing_from_current_tree" in exc_info.value.reasons

        # Case 4: Renaming button -> fails loudly.
        obs = await tools.observe()
        beta_btn = _find(obs, role="button", name_contains="Select Post Beta")[0]
        await session.page.evaluate("window.__testHelpers.renameButton('p2', 'DELETE EVERYTHING')")
        with pytest.raises(StaleRefError):
            await tools.click(beta_btn.ref)
        assert await session.page.evaluate("window.__actionLog") == []

        # Case 5: Replacing button node in-place with same label -> catches backend_dom_node_id change!
        obs = await tools.observe()
        gamma_btn = _find(obs, role="button", name_contains="Select Post Gamma")[0]
        await session.page.evaluate(
            "window.__testHelpers.replaceButtonWithDifferentAction('p3', 'p999', 'Select Post Gamma')"
        )
        with pytest.raises(StaleRefError) as exc_info:
            await tools.click(gamma_btn.ref)
        assert any(r.startswith("dom_node_replaced") for r in exc_info.value.reasons)
        assert await session.page.evaluate("window.__actionLog") == []

        # Case 6: Unexpected dialog appears between observe and click -> fails loudly!
        obs = await tools.observe()
        alpha_btn = _find(obs, role="button", name_contains="Select Post Alpha")[0]
        await session.page.evaluate("window.__testHelpers.showDialog('Unexpected prompt')")
        with pytest.raises(StaleRefError):
            await tools.click(alpha_btn.ref)
        assert await session.page.evaluate("window.__actionLog") == []

        # Dismiss dialog via press("Escape"), verify invisible tracking node does NOT cause false stale error.
        await tools.press("Escape")
        obs = await tools.observe()
        alpha_btn = _find(obs, role="button", name_contains="Select Post Alpha")[0]
        await session.page.evaluate("window.__testHelpers.injectInvisibleTrackingNode()")
        ok_res = await tools.click(alpha_btn.ref)
        assert ok_res.ok is True
        final_log = await session.page.evaluate("window.__actionLog")
        assert final_log[-1]["target"] == "p1"


@pytest.mark.asyncio
async def test_unconfigured_approval_gate_stub_raises_loudly(local_fixture_url: str) -> None:
    """Rule: If a capability is stubbed, a test asserts the stub raises."""
    async with BrowserSession(headless=True) as session:
        tools = UniversalToolSurface(session, approval_gate=UnconfiguredApprovalGate())
        await tools.goto(local_fixture_url)

        with pytest.raises(ToolError, match="at least one explicit target"):
            await tools.request_removal([])

        with pytest.raises(NotImplementedError, match="Approval gate is not configured"):
            await tools.request_removal(
                [
                    {
                        "url": "https://example.invalid/posts/p1",
                        "platform": "demo",
                        "description": "Post Alpha mentioning phone 555-0100",
                    }
                ]
            )
