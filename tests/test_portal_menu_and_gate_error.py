"""Tests for portal dropdown menuitem approval resolution and ApprovalGateError-as-data."""

from __future__ import annotations

import pytest

from backend.agents.adk_agent import build_adk_tools
from backend.agents.agent_framework_agent import build_agent_framework_tools
from backend.agents.approval_gate import LiveApprovalGate
from backend.agents.events import RunEventBus
from backend.db.models import RunRecord
from backend.db.repository import MemoryRunRepository
from backend.tools import ToolError, UniversalToolSurface
from backend.tools.browser import BrowserSession
from backend.tools.gate import ApprovalGateError


@pytest.mark.asyncio
async def test_portal_menu_and_confirm_dialog_follow_opened_approved_item(tmp_path) -> None:
    permalink = "https://x.com/suizues/status/2135655567842783709"
    page = tmp_path / "portal_menu.html"
    page.write_text(
        f"""<!doctype html><html><body>
          <article id="tweet-1">
            <a href="https://x.com/suizues">@suizues</a>
            <a href="{permalink}"><time datetime="2026-12-23T10:00:00Z">1h</time></a>
            <p>Reply text</p>
            <button id="more" onclick="document.getElementById('portal-menu').hidden=false">More</button>
          </article>
          <!-- Portal menu attached to document.body, OUTSIDE <article> (just like X) -->
          <div id="portal-menu" role="menu" hidden>
            <button role="menuitem" onclick="document.getElementById('portal-menu').hidden=true; document.getElementById('portal-dlg').hidden=false">Delete</button>
          </div>
          <div id="portal-dlg" role="dialog" hidden>
            <button id="confirm-del" onclick="document.getElementById('tweet-1').remove(); document.getElementById('portal-dlg').hidden=true">Delete</button>
          </div>
        </body></html>""",
        encoding="utf-8",
    )
    repo = MemoryRunRepository()
    run = repo.create_run(RunRecord(framework="adk", model_version="test", objective="portal-test"))
    gate = LiveApprovalGate(run_id=run.id, repo=repo, event_bus=RunEventBus())
    gate._approved_urls.add(permalink)
    gate._url_states[permalink] = "unarmed"

    async with BrowserSession(headless=True) as session:
        tools = UniversalToolSurface(session, approval_gate=gate)
        await tools.goto(page.as_uri())

        # Step 1: open More inside tweet-1 -> records _last_opened_item_url = permalink.
        obs = await tools.observe()
        more = next(e for e in obs.elements if e.role == "button" and e.name == "More")
        assert (await tools.click(more.ref)).ok is True
        assert tools._last_opened_item_url == permalink

        # Step 2: click portal menuitem "Delete" (outside <article>) -> resolves to permalink, arms it.
        obs = await tools.observe()
        del_item = next(e for e in obs.elements if e.role == "menuitem" and e.name == "Delete")
        assert (await tools.click(del_item.ref)).ok is True
        assert gate.approval_state(permalink) == "armed"

        # Step 3: click portal dialog "Delete" -> acts and clears _last_opened_item_url.
        obs = await tools.observe()
        confirm = next(e for e in obs.elements if e.role == "button" and e.name == "Delete")
        assert (await tools.click(confirm.ref)).ok is True
        assert gate.approval_state(permalink) == "acted"
        assert tools._last_opened_item_url is None
        assert await session.page.locator("#tweet-1").count() == 0

        # Step 4: second click attempt is refused loudly.
        with pytest.raises(ToolError):
            gate.arm_approved_url(permalink) if False else await tools.click(confirm.ref)


class _DuplicateGateSurface:
    async def request_removal(self, targets):
        raise ApprovalGateError("Target(s) already in active approval scope; refusing duplicate approval.")


@pytest.mark.asyncio
async def test_approval_gate_error_returned_as_data_in_both_arms() -> None:
    msg = "Target(s) already in active approval scope"
    adk_tools = {t.func.__name__: t.func for t in build_adk_tools(_DuplicateGateSurface())}  # type: ignore[arg-type]
    adk_res = await adk_tools["request_removal"]([{"url": "https://x.com/u/status/1", "platform": "x", "description": "d"}])
    assert adk_res["ok"] is False
    assert msg in adk_res["error"]

    af_tools = {t.name: t.func for t in build_agent_framework_tools(_DuplicateGateSurface())}  # type: ignore[arg-type]
    af_res = await af_tools["request_removal"]([{"url": "https://x.com/u/status/1", "platform": "x", "description": "d"}])
    assert af_res["ok"] is False
    assert msg in af_res["error"]
