"""Tests for universal read-only tab navigation and undo/unlike action gating."""

from __future__ import annotations

import asyncio

import pytest

from backend.agents.approval_gate import LiveApprovalGate
from backend.agents.events import RunEventBus
from backend.db.models import AccountRecord, RunRecord
from backend.db.repository import MemoryRunRepository
from backend.tools import RemovalTarget, ToolError, UniversalToolSurface
from backend.tools.browser import BrowserSession


def _make_gate(repo: MemoryRunRepository, *, account_id: str | None = None) -> tuple[RunRecord, LiveApprovalGate]:
    run = repo.create_run(
        RunRecord(framework="adk", model_version="test", objective="tabs-and-undo", account_id=account_id)
    )
    return run, LiveApprovalGate(run_id=run.id, repo=repo, event_bus=RunEventBus(), account_id=account_id)


@pytest.mark.asyncio
async def test_anchor_tab_navigation_allowed_but_button_tab_and_destructive_tab_blocked(tmp_path) -> None:
    page = tmp_path / "tabs.html"
    page.write_text(
        """<!doctype html><html><body>
          <div id="status">posts</div>
          <div role="tablist">
            <a role="tab" href="#replies" onclick="document.getElementById('status').textContent='replies'">Replies</a>
            <a role="tab" href="#unlike-all" onclick="document.getElementById('status').textContent='bad-unlike'">Unlike all</a>
            <a role="tab" href="javascript:void(0)" onclick="document.getElementById('status').textContent='js-tab'">Likes</a>
            <button role="tab" onclick="document.getElementById('status').textContent='btn-tab'">Reposts</button>
          </div>
        </body></html>""",
        encoding="utf-8",
    )
    repo = MemoryRunRepository()
    _, gate = _make_gate(repo)

    async with BrowserSession(headless=True) as session:
        tools = UniversalToolSurface(session, approval_gate=gate)
        await tools.goto(page.as_uri())

        # Real anchor-backed non-destructive tab works without approval.
        obs = await tools.observe()
        replies_tab = next(e for e in obs.elements if e.role == "tab" and e.name == "Replies")
        res = await tools.click(replies_tab.ref)
        assert res.ok is True
        assert await session.page.locator("#status").text_content() == "replies"

        # Destructive-named anchor tab ("Unlike all") stays blocked without approval.
        obs = await tools.observe()
        unlike_tab = next(e for e in obs.elements if e.role == "tab" and e.name == "Unlike all")
        with pytest.raises(ToolError):
            await tools.click(unlike_tab.ref)
        assert await session.page.locator("#status").text_content() == "replies"

        # javascript: href anchor tab stays blocked without approval.
        obs = await tools.observe()
        js_tab = next(e for e in obs.elements if e.role == "tab" and e.name == "Likes")
        with pytest.raises(ToolError):
            await tools.click(js_tab.ref)
        assert await session.page.locator("#status").text_content() == "replies"

        # <button role="tab"> stays blocked without approval.
        obs = await tools.observe()
        btn_tab = next(e for e in obs.elements if e.role == "tab" and e.name == "Reposts")
        with pytest.raises(ToolError):
            await tools.click(btn_tab.ref)
        assert await session.page.locator("#status").text_content() == "replies"


@pytest.mark.asyncio
async def test_unlike_requires_approval_then_acts_and_retains_daily_slot(tmp_path) -> None:
    item_url = "https://example.invalid/posts/liked-1"
    page = tmp_path / "liked.html"
    page.write_text(
        f"""<!doctype html><html><body>
          <article>
            <a href="{item_url}">View liked post</a>
            <button id="unlike" onclick="document.body.dataset.unliked='yes'">Unlike</button>
          </article>
        </body></html>""",
        encoding="utf-8",
    )
    repo = MemoryRunRepository()
    acc = repo.upsert_account(AccountRecord(platform="x", label="X", status="connected", daily_action_limit=30))
    run, gate = _make_gate(repo, account_id=acc.id)

    async with BrowserSession(headless=True) as session:
        tools = UniversalToolSurface(session, approval_gate=gate)
        await tools.goto(page.as_uri())

        # Blocked without approval.
        obs = await tools.observe()
        unlike_btn = next(e for e in obs.elements if e.role == "button" and e.name == "Unlike")
        with pytest.raises(ToolError):
            await tools.click(unlike_btn.ref)
        assert await session.page.evaluate("() => document.body.dataset.unliked || ''") == ""

        # Approve target.
        task = asyncio.create_task(
            gate.request_removal([RemovalTarget(url=item_url, platform="x", description="Unlike post")])
        )
        for _ in range(40):
            pending = [a for a in repo.list_approvals(run.id) if a.decision is None]
            if pending:
                await gate.resolve(pending[0].id, "approved")
                break
            await asyncio.sleep(0.02)
        await task

        # Approved single-click Unlike succeeds AND marks target acted (retaining daily slot).
        obs = await tools.observe()
        unlike_btn = next(e for e in obs.elements if e.role == "button" and e.name == "Unlike")
        res = await tools.click(unlike_btn.ref)
        assert res.ok is True
        assert await session.page.evaluate("() => document.body.dataset.unliked || ''") == "yes"
        assert gate.approval_state(item_url) == "acted"

        gate.record_verification(item_url, verdict="unknown", evidence="No 404 for unlike")
        assert repo.get_account_by_id(acc.id).daily_action_count == 1  # type: ignore[union-attr]
        assert not gate.is_url_approved(item_url)
