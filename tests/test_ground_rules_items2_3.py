"""Red-then-green tests for Item 2 (consumption at verified success) and Item 3 (evidence verifier)."""

from __future__ import annotations

import pytest

from backend.agents.approval_gate import LiveApprovalGate
from backend.agents.events import RunEventBus
from backend.db.models import RunRecord
from backend.db.repository import MemoryRunRepository
from backend.tools import TOOL_NAMES, ToolError, UniversalToolSurface
from backend.tools.browser import BrowserSession
from backend.tools.gate import ApprovalGateError
from backend.tools.models import RemovalTarget


def _make_gate(repo: MemoryRunRepository) -> LiveApprovalGate:
    run = repo.create_run(RunRecord(framework="adk", model_version="test", objective="verify"))
    return LiveApprovalGate(run_id=run.id, repo=repo, event_bus=RunEventBus())


# --- ITEM 2 ---
@pytest.mark.asyncio
async def test_item2_consume_only_on_verified_success_and_return_to_armed_on_failure(
    local_fixture_url: str,
) -> None:
    """Updated for Wave 1.3 (item permalink) and Wave 1.5 (drop URL on non-removed verdict)."""
    import asyncio

    repo = MemoryRunRepository()
    gate = _make_gate(repo)
    post_url = "https://example.invalid/posts/p1"

    task = asyncio.create_task(
        gate.request_removal([RemovalTarget(url=post_url, platform="demo", description="p1")])
    )
    for _ in range(40):
        pending = [a for a in repo.list_approvals(gate._run_id) if a.decision is None]
        if pending:
            await gate.resolve(pending[0].id, "approved")
            break
        await asyncio.sleep(0.02)
    await task

    async with BrowserSession(headless=True) as session:
        tools = UniversalToolSurface(session, approval_gate=gate)
        await tools.goto(local_fixture_url)

        # Open options menu -> click Delete (unarmed -> armed).
        obs = await tools.observe()
        opt_btn = next(e for e in obs.elements if e.role == "button" and e.name == "Post Alpha options")
        await tools.click(opt_btn.ref)
        obs = await tools.observe()
        menu_del = next(e for e in obs.elements if e.role == "menuitem" and e.name == "Delete")
        await tools.click(menu_del.ref)
        assert gate.approval_state(post_url) == "armed"

        # Click confirm Delete inside dialog -> state moves armed -> acted,
        # approval is NOT consumed yet on dispatch!
        obs = await tools.observe()
        dlg_del = next(e for e in obs.elements if e.role == "button" and e.name == "Delete")
        await tools.click(dlg_del.ref)
        assert gate.approval_state(post_url) == "acted"
        assert gate.is_url_approved(post_url)
        assert not gate.is_url_consumed(post_url)

        # Attempting to arm an OUT-OF-SCOPE URL MUST raise ApprovalGateError.
        with pytest.raises(ApprovalGateError):
            gate.arm_approved_url("https://other.invalid/not-approved")

        # Attempting to mint a NEW approval for a target ALREADY in active scope MUST raise ApprovalGateError.
        with pytest.raises(ApprovalGateError):
            await gate.request_removal(
                [RemovalTarget(url=post_url, platform="demo", description="dup")]
            )

        # Wave 1.5: non-removed verdict DROPS the URL from the approved set + records evidence!
        gate.record_verification(post_url, verdict="still_visible", evidence="Row still visible on reload")
        assert not gate.is_url_approved(post_url)
        assert gate.approval_state(post_url) is None
        assert gate.last_verification_evidence(post_url) == "Row still visible on reload"


# --- ITEM 3 ---
@pytest.mark.asyncio
async def test_item3_verifier_proves_removed_still_visible_and_unknown_without_12th_tool(tmp_path) -> None:
    from backend.agents.verifier import verify_targets

    assert len(TOOL_NAMES) == 11

    # Case A: target permalink still renders post content -> still_visible
    still_page = tmp_path / "post_alive.html"
    still_page.write_text("<html><body><article>Still here</article></body></html>", encoding="utf-8")

    # Case B: permalink redirects/404s AND profile count matches rendered anchors and target absent -> removed
    gone_page = tmp_path / "post_gone.html"
    gone_page.write_text("<html><body><h1>Page not found</h1><p>This post was deleted</p></body></html>", encoding="utf-8")
    profile_exact = tmp_path / "profile_exact.html"
    profile_exact.write_text(
        """<html><body>
          <div data-post-count="2">2 posts</div>
          <a data-post-anchor href="https://example.invalid/p/a">A</a>
          <a data-post-anchor href="https://example.invalid/p/b">B</a>
        </body></html>""",
        encoding="utf-8",
    )

    # Case C: profile grid is partial (stated count 5, rendered anchors 2) -> MUST be unknown!
    profile_partial = tmp_path / "profile_partial.html"
    profile_partial.write_text(
        """<html><body>
          <div data-post-count="5">5 posts</div>
          <a data-post-anchor href="https://example.invalid/p/a">A</a>
          <a data-post-anchor href="https://example.invalid/p/b">B</a>
        </body></html>""",
        encoding="utf-8",
    )

    # Case D: profile has zero count -> MUST be unknown!
    profile_zero = tmp_path / "profile_zero.html"
    profile_zero.write_text("<html><body><div data-post-count='0'>0 posts</div></body></html>", encoding="utf-8")

    repo = MemoryRunRepository()
    run = repo.create_run(RunRecord(framework="adk", model_version="test", objective="verify"))

    async with BrowserSession(headless=True) as session:
        res_still = await verify_targets(
            session=session,
            repo=repo,
            run_id=run.id,
            targets=[{"url": still_page.as_uri(), "platform": "demo", "profile_url": profile_exact.as_uri()}],
        )
        assert res_still[0].verdict == "still_visible"
        assert res_still[0].verified_by == "verifier"

        res_removed = await verify_targets(
            session=session,
            repo=repo,
            run_id=run.id,
            targets=[{"url": gone_page.as_uri(), "platform": "demo", "profile_url": profile_exact.as_uri()}],
        )
        assert res_removed[0].verdict == "removed"
        assert res_removed[0].verified_by == "verifier"
        assert res_removed[0].evidence

        res_partial = await verify_targets(
            session=session,
            repo=repo,
            run_id=run.id,
            targets=[{"url": gone_page.as_uri(), "platform": "demo", "profile_url": profile_partial.as_uri()}],
        )
        assert res_partial[0].verdict == "unknown"
        assert res_partial[0].verified_by == "verifier"

        res_zero = await verify_targets(
            session=session,
            repo=repo,
            run_id=run.id,
            targets=[{"url": gone_page.as_uri(), "platform": "demo", "profile_url": profile_zero.as_uri()}],
        )
        assert res_zero[0].verdict == "unknown"
        assert res_zero[0].verified_by == "verifier"


@pytest.mark.asyncio
async def test_item3_verifier_returns_unknown_on_fixture_profile_page(
    tmp_path, local_fixture_url: str
) -> None:
    """Wave 6 (6.4): fixture test_page.html lacks data-post-count/data-post-anchor, so verifier MUST say unknown."""
    from backend.agents.verifier import verify_targets

    gone_page = tmp_path / "post_gone_fixture.html"
    gone_page.write_text("<html><body><h1>Page not found</h1><p>This post was deleted</p></body></html>", encoding="utf-8")

    repo = MemoryRunRepository()
    run = repo.create_run(RunRecord(framework="adk", model_version="test", objective="verify-fixture"))

    async with BrowserSession(headless=True) as session:
        res = await verify_targets(
            session=session,
            repo=repo,
            run_id=run.id,
            targets=[{"url": gone_page.as_uri(), "platform": "demo", "profile_url": local_fixture_url}],
        )
    assert res[0].verdict == "unknown"
    assert res[0].verified_by == "verifier"
    assert "data-post-count" in (res[0].evidence or "")
