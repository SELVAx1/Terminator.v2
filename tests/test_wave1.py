"""Wave 1 red-then-green tests (1.1 - 1.5 from fd94e72 audit)."""

from __future__ import annotations

import pytest

from backend.agents.approval_gate import LiveApprovalGate
from backend.agents.events import RunEventBus
from backend.agents.verifier import verify_targets
from backend.db.models import RunRecord
from backend.db.repository import MemoryRunRepository
from backend.tools import RemovalTarget, ToolError, UniversalToolSurface
from backend.tools.browser import BrowserSession


def _make_gate(repo: MemoryRunRepository) -> LiveApprovalGate:
    run = repo.create_run(RunRecord(framework="adk", model_version="test", objective="wave1"))
    return LiveApprovalGate(run_id=run.id, repo=repo, event_bus=RunEventBus())


# --- 1.1 ---
@pytest.mark.asyncio
async def test_1_1_unapproved_click_on_trash_raises_default_deny(tmp_path) -> None:
    page_file = tmp_path / "trash.html"
    page_file.write_text(
        """<!doctype html><html><body>
          <article>
            <a href="https://example.invalid/posts/99">View</a>
            <button id="trash" onclick="document.body.dataset.clicked='yes'">Trash</button>
          </article>
        </body></html>""",
        encoding="utf-8",
    )
    repo = MemoryRunRepository()
    gate = _make_gate(repo)

    async with BrowserSession(headless=True) as session:
        tools = UniversalToolSurface(session, approval_gate=gate)
        await tools.goto(page_file.as_uri())
        obs = await tools.observe()
        trash_btn = next(e for e in obs.elements if e.role == "button" and e.name == "Trash")

        with pytest.raises(ToolError):
            await tools.click(trash_btn.ref)
        assert await session.page.evaluate("() => document.body.dataset.clicked || ''") == ""


# --- 1.2 ---
@pytest.mark.asyncio
async def test_1_2_type_then_press_enter_on_unapproved_destructive_raises(tmp_path) -> None:
    page_file = tmp_path / "kbd.html"
    page_file.write_text(
        """<!doctype html><html><body>
          <p id="status">intact</p>
          <article>
            <a href="https://example.invalid/posts/42">View</a>
            <button id="del" onclick="document.getElementById('status').textContent='deleted'">Delete</button>
          </article>
        </body></html>""",
        encoding="utf-8",
    )
    repo = MemoryRunRepository()
    gate = _make_gate(repo)

    async with BrowserSession(headless=True) as session:
        tools = UniversalToolSurface(session, approval_gate=gate)
        await tools.goto(page_file.as_uri())
        obs = await tools.observe()
        del_btn = next(e for e in obs.elements if e.role == "button" and e.name == "Delete")

        with pytest.raises(ToolError):
            await tools.type(del_btn.ref, "")
            await tools.press("Enter")
        assert await session.page.locator("#status").text_content() == "intact"


# --- 1.3 ---
@pytest.mark.asyncio
async def test_1_3_approval_is_scoped_to_owning_item_permalink_not_page_url(
    local_fixture_url: str,
) -> None:
    repo = MemoryRunRepository()
    gate = _make_gate(repo)
    # Approve ONLY Post Alpha's permalink (p1), NOT the page URL and NOT Post Beta (p2).
    gate._approved_urls.add("https://example.invalid/posts/p1")
    gate._url_states["https://example.invalid/posts/p1"] = "unarmed"

    async with BrowserSession(headless=True) as session:
        tools = UniversalToolSurface(session, approval_gate=gate)
        await tools.goto(local_fixture_url)

        # Clicking Post Beta options (owned by p2) MUST be refused under p1's approval!
        obs = await tools.observe()
        beta_opt = next(e for e in obs.elements if e.role == "button" and e.name == "Post Beta options")
        with pytest.raises(ToolError):
            await tools.click(beta_opt.ref)

        # Clicking Post Alpha options (owned by p1) MUST succeed!
        alpha_opt = next(e for e in obs.elements if e.role == "button" and e.name == "Post Alpha options")
        res = await tools.click(alpha_opt.ref)
        assert res.ok is True


# --- 1.4 ---
@pytest.mark.asyncio
async def test_1_4_removal_target_carries_profile_url_and_verifies_removed(tmp_path) -> None:
    gone_page = tmp_path / "gone.html"
    gone_page.write_text("<html><body><h1>Page not found</h1><p>This post was deleted</p></body></html>", encoding="utf-8")
    profile_page = tmp_path / "profile.html"
    profile_page.write_text(
        """<html><body>
          <div data-post-count="1">1 post</div>
          <a data-post-anchor href="https://example.invalid/p/other">Other</a>
        </body></html>""",
        encoding="utf-8",
    )

    target = RemovalTarget(
        url=gone_page.as_uri(),
        platform="demo",
        description="Deleted test post",
        profile_url=profile_page.as_uri(),
    )
    dumped = target.model_dump()
    assert dumped.get("profile_url") == profile_page.as_uri(), "RemovalTarget dropped profile_url!"

    repo = MemoryRunRepository()
    run = repo.create_run(RunRecord(framework="adk", model_version="test", objective="verify"))
    gate = LiveApprovalGate(run_id=run.id, repo=repo, event_bus=RunEventBus())
    gate._approved_urls.add(target.url)

    async with BrowserSession(headless=True) as session:
        records = await verify_targets(
            session=session,
            repo=repo,
            run_id=run.id,
            targets=[dumped],
            gate=gate,
        )
    assert records[0].verdict == "removed"
    assert records[0].verified_by == "verifier"
    assert gate.is_url_consumed(target.url)


# --- 1.5 ---
def test_1_5_non_removed_verdict_drops_url_so_approval_cannot_be_reused() -> None:
    repo = MemoryRunRepository()
    gate = _make_gate(repo)
    url = "https://example.invalid/posts/p1"
    gate._approved_urls.add(url)
    gate._url_states[url] = "acted"

    gate.record_verification(url, verdict="still_visible", evidence="Still present after reload")
    assert not gate.is_url_approved(url), "Non-removed verdict kept URL approved for reuse!"
    assert gate.last_verification_evidence(url) == "Still present after reload"
    # Second attempt on the same URL must fail to arm.
    with pytest.raises(Exception):
        gate.arm_approved_url(url)
