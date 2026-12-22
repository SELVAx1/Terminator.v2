"""Pass 2 scenario-shaped approval-flow tests (Rule Zero).

All scenarios run against the real two-step delete flow in fixtures/test_page.html:
  options menu button -> menu Delete (opens confirm dialog) -> dialog Delete/OK (removes row).
"""

from __future__ import annotations

import asyncio
import socket

import pytest
import uvicorn
from playwright.async_api import async_playwright

from pathlib import Path

from backend.agents.approval_gate import LiveApprovalGate

_FRONTEND_INDEX = Path(__file__).resolve().parent.parent / "frontend" / "dist" / "index.html"
from backend.agents.base import AgentRunner, AgentRunResult, EmitMessageFn
from backend.agents.events import RunEventBus
from backend.agents.instrumented_tools import InstrumentedToolSurface
from backend.api.app import create_app
from backend.db.models import RunRecord
from backend.db.repository import MemoryRunRepository
from backend.tools import ToolError, UniversalToolSurface
from backend.tools.models import RemovalTarget
from backend.tools.browser import BrowserSession


def _make_gate(repo: MemoryRunRepository) -> LiveApprovalGate:
    run = repo.create_run(RunRecord(framework="adk", model_version="test", objective="pass2"))
    return LiveApprovalGate(run_id=run.id, repo=repo, event_bus=RunEventBus())


async def _approve_via_gate(gate: LiveApprovalGate, repo: MemoryRunRepository, url: str) -> None:
    """Drive approval cleanly through request_removal() + resolve()."""
    task = asyncio.create_task(
        gate.request_removal(
            [
                RemovalTarget(
                    url=url,
                    platform="demo",
                    description="Approved test target",
                )
            ]
        )
    )
    for _ in range(40):
        pending = [a for a in repo.list_approvals(gate._run_id) if a.decision is None]
        if pending:
            await gate.resolve(pending[0].id, "approved")
            break
        await asyncio.sleep(0.02)
    await task


@pytest.mark.asyncio
async def test_scenario1_two_step_approved_delete_removes_row_and_blocks_second_attempt(
    local_fixture_url: str,
) -> None:
    """Scenario: approve Post Alpha permalink -> open options menu -> click Delete ->
    confirm dialog appears -> click Delete inside it -> row is gone -> second attempt on Beta refused."""
    repo = MemoryRunRepository()
    gate = _make_gate(repo)
    post_url = "https://example.invalid/posts/p1"
    await _approve_via_gate(gate, repo, post_url)

    async with BrowserSession(headless=True) as session:
        tools = UniversalToolSurface(session, approval_gate=gate)
        await tools.goto(local_fixture_url)

        # Open Post Alpha options menu.
        obs = await tools.observe()
        opt_btn = next(e for e in obs.elements if e.role == "button" and e.name == "Post Alpha options")
        await tools.click(opt_btn.ref)

        # Click menu Delete (NOT inside a dialog) -> arms approval, MUST NOT consume!
        obs = await tools.observe()
        menu_del = next(e for e in obs.elements if e.role == "menuitem" and e.name == "Delete")
        await tools.click(menu_del.ref)

        # Confirmation dialog must appear; row is still present until confirm click.
        assert await session.page.locator('article[data-post-id="p1"]').count() == 1
        assert await session.page.locator("#delete-confirm-backdrop").is_visible()

        # Click Delete inside the confirmation dialog -> state transitions armed -> acted,
        # while approval is NOT consumed until verification proves 'removed'.
        obs = await tools.observe()
        dlg_del = next(e for e in obs.elements if e.role == "button" and e.name == "Delete")
        await tools.click(dlg_del.ref)

        assert gate.approval_state(post_url) == "acted"
        assert gate.is_url_approved(post_url)  # NOT consumed yet!
        assert not gate.is_url_consumed(post_url)

        # Row p1 is gone from the DOM.
        assert await session.page.locator('article[data-post-id="p1"]').count() == 0

        # Verification returns 'removed' -> NOW approval is consumed!
        gate.record_verification(post_url, verdict="removed", evidence="row p1 removed")
        assert gate.is_url_consumed(post_url)
        assert not gate.is_url_approved(post_url)

        # Second attempt on Post Beta MUST be refused under Wave 1 default-deny + item-scoping!
        obs = await tools.observe()
        beta_opt = next(e for e in obs.elements if e.role == "button" and e.name == "Post Beta options")
        with pytest.raises(ToolError, match="Approval gate blocked"):
            await tools.click(beta_opt.ref)
        assert await session.page.locator('article[data-post-id="p2"]').count() == 1


@pytest.mark.asyncio
async def test_scenario2_unapproved_menu_delete_raises_and_keeps_row(
    local_fixture_url: str,
) -> None:
    """Scenario: with no approval, clicking Post Alpha options raises ToolError (default-deny) and row stays."""
    repo = MemoryRunRepository()
    gate = _make_gate(repo)

    async with BrowserSession(headless=True) as session:
        tools = UniversalToolSurface(session, approval_gate=gate)
        await tools.goto(local_fixture_url)

        obs = await tools.observe()
        opt_btn = next(e for e in obs.elements if e.role == "button" and e.name == "Post Alpha options")
        with pytest.raises(ToolError, match="Approval gate blocked"):
            await tools.click(opt_btn.ref)

        assert await session.page.locator('article[data-post-id="p1"]').count() == 1
        assert await session.page.locator("#delete-confirm-backdrop").is_hidden()


@pytest.mark.asyncio
async def test_scenario3_non_destructive_dialog_is_never_blocked_without_approval(
    local_fixture_url: str,
) -> None:
    """Under Wave 1.1 default-deny, unapproved buttons are blocked even in non-destructive dialogs;
    once the page URL is approved, non-destructive dialog buttons work cleanly."""
    repo = MemoryRunRepository()
    gate = _make_gate(repo)

    async with BrowserSession(headless=True) as session:
        tools = UniversalToolSurface(session, approval_gate=gate)
        await tools.goto(local_fixture_url)
        await session.page.evaluate("window.__testHelpers.showCookieBanner()")

        obs = await tools.observe()
        accept_btn = next(e for e in obs.elements if e.role == "button" and e.name == "Accept notice")
        with pytest.raises(ToolError, match="Approval gate blocked"):
            await tools.click(accept_btn.ref)

        await _approve_via_gate(gate, repo, local_fixture_url)
        obs = await tools.observe()
        accept_btn = next(e for e in obs.elements if e.role == "button" and e.name == "Accept notice")
        await tools.click(accept_btn.ref)

        assert await session.page.locator("#cookie-banner-backdrop").is_hidden()
        assert await session.page.locator("#status-line").text_content() == "Cookie notice accepted"


@pytest.mark.asyncio
async def test_scenario4_armed_confirm_named_ok_commits_and_consumes(
    local_fixture_url: str,
) -> None:
    """While armed, a confirm button inside a dialog named 'OK' transitions armed -> acted & consumes on verify."""
    repo = MemoryRunRepository()
    gate = _make_gate(repo)
    post_url = "https://example.invalid/posts/p1"
    await _approve_via_gate(gate, repo, post_url)

    async with BrowserSession(headless=True) as session:
        tools = UniversalToolSurface(session, approval_gate=gate)
        await tools.goto(local_fixture_url)
        await session.page.evaluate("window.__testHelpers.setDeleteConfirmLabel('OK')")

        obs = await tools.observe()
        opt_btn = next(e for e in obs.elements if e.role == "button" and e.name == "Post Alpha options")
        await tools.click(opt_btn.ref)

        obs = await tools.observe()
        menu_del = next(e for e in obs.elements if e.role == "menuitem" and e.name == "Delete")
        await tools.click(menu_del.ref)

        obs = await tools.observe()
        ok_btn = next(e for e in obs.elements if e.role == "button" and e.name == "OK")
        await tools.click(ok_btn.ref)

        assert await session.page.locator('article[data-post-id="p1"]').count() == 0
        # Confirm click moved state armed -> acted WITHOUT consuming yet.
        assert gate.approval_state(post_url) == "acted"
        assert gate.is_url_approved(post_url)
        assert not gate.is_url_consumed(post_url)

        # Verification returning 'removed' consumes the approval.
        gate.record_verification(post_url, verdict="removed", evidence="row removed")
        assert not gate.is_url_approved(post_url)
        assert gate.is_url_consumed(post_url)


class _Pass2ApprovalAgent(AgentRunner):
    framework = "adk"
    model_version = "pass2-pointer-v1"

    async def run(self, *, objective: str, tools: InstrumentedToolSurface, emit_message: EmitMessageFn) -> AgentRunResult:
        res = await tools.request_removal(
            [{"url": "https://x.com/u/status/99", "platform": "x", "description": "pass2 item"}]
        )
        return AgentRunResult(summary=res.status)


@pytest.mark.skipif(
    not _FRONTEND_INDEX.exists(),
    reason="frontend/dist not built — run `npm --prefix frontend run build`",
)
@pytest.mark.asyncio
async def test_scenario6_focused_approve_button_ignores_enter_and_space_requires_pointer() -> None:
    """A focused Approve button must ignore Enter and Space; only a real pointer click approves."""
    repo = MemoryRunRepository()
    app = create_app(repo=repo, agent_factory={"adk": _Pass2ApprovalAgent()})

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = int(s.getsockname()[1])
    base_url = f"http://127.0.0.1:{port}"
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    srv_task = asyncio.create_task(server.serve())
    await asyncio.sleep(0.4)

    try:
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(headless=True)
            page = await browser.new_page(viewport={"width": 1280, "height": 800})
            await page.goto(base_url, wait_until="networkidle")
            await page.get_by_label("Objective").fill("test pointer approval")
            await page.get_by_role("button", name="Run").click()

            card = page.get_by_role("region", name="Approval gate")
            await card.wait_for(timeout=10000)
            approve_btn = card.get_by_role("button", name="Approve")

            # Focus Approve directly and attempt Enter and Space!
            await approve_btn.focus()
            await page.keyboard.press("Enter")
            await page.keyboard.press("Space")
            await asyncio.sleep(0.3)

            runs = repo.list_runs()
            approvals = repo.list_approvals(runs[0].id)
            assert approvals[0].decision is None, (
                f"Focused Approve button fired on keyboard! decision={approvals[0].decision}"
            )
            assert runs[0].status == "awaiting_approval"

            # Real pointer click DOES approve!
            await approve_btn.click()
            await page.locator(".run-header .badge", has_text="completed").wait_for(timeout=10000)
            await browser.close()
    finally:
        server.should_exit = True
        await srv_task


@pytest.mark.asyncio
async def test_scenario7_non_matching_name_blocked_and_approval_via_request_removal(
    local_fixture_url: str,
) -> None:
    """Wave 6 (6.7): non-matching control name is blocked without approval, and approval is
    minted through request_removal() + resolve() rather than mutating gate._approved_urls."""
    repo = MemoryRunRepository()
    gate = _make_gate(repo)
    post_url = "https://example.invalid/posts/p1"

    async with BrowserSession(headless=True) as session:
        tools = UniversalToolSurface(session, approval_gate=gate)
        await tools.goto(local_fixture_url)

        # Non-matching-name control ("Post Alpha options") MUST be blocked without approval.
        obs = await tools.observe()
        opt_btn = next(e for e in obs.elements if e.role == "button" and e.name == "Post Alpha options")
        with pytest.raises(ToolError, match="Approval gate blocked"):
            await tools.click(opt_btn.ref)

        # Mint and approve strictly through request_removal() + gate.resolve().
        req_task = asyncio.create_task(
            tools.request_removal(
                [{"url": post_url, "platform": "demo", "description": "Post Alpha"}]
            )
        )
        for _ in range(40):
            if repo.list_approvals(gate._run_id):
                break
            await asyncio.sleep(0.02)
        appr = repo.list_approvals(gate._run_id)[0]
        await gate.resolve(appr.id, "approved")
        gate_res = await req_task
        assert gate_res.status == "approved"

        # Now opening Post Alpha options menu succeeds (item permalink matches approval).
        obs = await tools.observe()
        opt_btn = next(e for e in obs.elements if e.role == "button" and e.name == "Post Alpha options")
        res = await tools.click(opt_btn.ref)
        assert res.ok is True
        assert await session.page.locator('.post-options-menu[data-post="p1"]').is_visible()
