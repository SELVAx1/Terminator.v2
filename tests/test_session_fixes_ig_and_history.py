"""Regression tests for Instagram 2-dialog delete, 'Not Now' dismiss, checkpoint resume,
past run history loading, and step count header without denominator.
"""

from __future__ import annotations

import asyncio
import socket
from pathlib import Path

import httpx
import pytest
import uvicorn
from playwright.async_api import async_playwright

from backend.agents.approval_gate import LiveApprovalGate
from backend.agents.base import AgentRunner, AgentRunResult, EmitMessageFn
from backend.agents.events import RunEventBus
from backend.agents.instrumented_tools import InstrumentedToolSurface
from backend.api.app import create_app
from backend.db.models import ApprovalRecord, ResultRecord, RunRecord, RunStepRecord, utc_now
from backend.db.repository import MemoryRunRepository
from backend.tools import ToolError, UniversalToolSurface
from backend.tools.browser import BrowserSession
from backend.tools.models import RemovalTarget

_FRONTEND_INDEX = Path(__file__).resolve().parent.parent / "frontend" / "dist" / "index.html"


def _make_gate(repo: MemoryRunRepository) -> LiveApprovalGate:
    run = repo.create_run(RunRecord(framework="adk", model_version="test", objective="ig-fix"))
    return LiveApprovalGate(run_id=run.id, repo=repo, event_bus=RunEventBus())


async def _approve_via_gate(gate: LiveApprovalGate, repo: MemoryRunRepository, url: str) -> None:
    task = asyncio.create_task(
        gate.request_removal([RemovalTarget(url=url, platform="instagram", description="ig post")])
    )
    for _ in range(40):
        pending = [a for a in repo.list_approvals(gate._run_id) if a.decision is None]
        if pending:
            await gate.resolve(pending[0].id, "approved")
            break
        await asyncio.sleep(0.02)
    await task


@pytest.mark.asyncio
async def test_dialog_not_now_dismiss_allowed_without_approval_while_destructive_stays_blocked(
    tmp_path,
) -> None:
    page = tmp_path / "ig_notif.html"
    page.write_text(
        """<!doctype html><html><body>
          <main><p>Instagram Home</p></main>
          <div id="notif-dlg" role="dialog" aria-modal="true">
            <h2>Turn on Notifications</h2>
            <button id="not-now" onclick="document.getElementById('notif-dlg').hidden=true">Not Now</button>
            <button id="no-delete" onclick="window.__deleted=true">No, delete it</button>
            <button id="del" onclick="window.__deleted=true">Delete</button>
          </div>
        </body></html>""",
        encoding="utf-8",
    )
    repo = MemoryRunRepository()
    gate = _make_gate(repo)

    async with BrowserSession(headless=True) as session:
        tools = UniversalToolSurface(session, approval_gate=gate)
        await tools.goto(page.as_uri())

        obs = await tools.observe()
        no_del = next(e for e in obs.elements if e.role == "button" and e.name == "No, delete it")
        del_btn = next(e for e in obs.elements if e.role == "button" and e.name == "Delete")
        with pytest.raises(ToolError, match="Approval gate blocked"):
            await tools.click(no_del.ref)
        with pytest.raises(ToolError, match="Approval gate blocked"):
            await tools.click(del_btn.ref)

        # Harmless "Not Now" dismiss button succeeds without approval.
        not_now = next(e for e in obs.elements if e.role == "button" and e.name == "Not Now")
        res = await tools.click(not_now.ref)
        assert res.ok is True
        assert await session.page.locator("#notif-dlg").is_hidden()


@pytest.mark.asyncio
async def test_instagram_two_dialog_delete_arms_on_first_dialog_and_acts_on_confirm(
    tmp_path,
) -> None:
    post_url = "https://www.instagram.com/inzone582026/p/DhSdBMoOPfB/"
    page = tmp_path / "ig_two_dialogs.html"
    page.write_text(
        f"""<!doctype html><html><body>
          <article id="ig-post" data-item-url="{post_url}">
            <p>Sample post</p>
            <button id="more" onclick="document.getElementById('opts-dlg').hidden=false">More options</button>
          </article>
          <!-- Options menu rendered as role="dialog" (just like Instagram) -->
          <div id="opts-dlg" role="dialog" hidden>
            <button onclick="document.getElementById('opts-dlg').hidden=true; document.getElementById('confirm-dlg').hidden=false">Delete</button>
            <button onclick="document.getElementById('opts-dlg').hidden=true">Cancel</button>
          </div>
          <!-- Confirmation popup rendered as a second role="dialog" -->
          <div id="confirm-dlg" role="dialog" hidden>
            <button onclick="document.getElementById('ig-post').remove(); document.getElementById('confirm-dlg').hidden=true">Delete</button>
            <button onclick="document.getElementById('confirm-dlg').hidden=true">Cancel</button>
          </div>
          <article data-item-url="{post_url}">
            <button id="retry-btn">Retry delete</button>
          </article>
        </body></html>""",
        encoding="utf-8",
    )
    repo = MemoryRunRepository()
    gate = _make_gate(repo)
    await _approve_via_gate(gate, repo, post_url)

    async with BrowserSession(headless=True) as session:
        tools = UniversalToolSurface(session, approval_gate=gate)
        await tools.goto(page.as_uri())

        # Step 1: open More options (state stays unarmed).
        obs = await tools.observe()
        more = next(e for e in obs.elements if e.role == "button" and e.name == "More options")
        assert (await tools.click(more.ref)).ok is True
        assert gate.approval_state(post_url) == "unarmed"

        # Step 2: click Delete inside options role="dialog" -> MUST arm, NOT act!
        obs = await tools.observe()
        opts_del = next(e for e in obs.elements if e.role == "button" and e.name == "Delete")
        assert (await tools.click(opts_del.ref)).ok is True
        assert gate.approval_state(post_url) == "armed"
        assert await session.page.locator("#ig-post").count() == 1
        assert await session.page.locator("#confirm-dlg").is_visible()

        # Step 3: click Delete inside confirmation role="dialog" -> NOW transitions armed -> acted!
        obs = await tools.observe()
        confirm_del = next(e for e in obs.elements if e.role == "button" and e.name == "Delete")
        assert (await tools.click(confirm_del.ref)).ok is True
        assert gate.approval_state(post_url) == "acted"
        assert await session.page.locator("#ig-post").count() == 0

        # Step 4: second click on same item after observe() is blocked by the gate as already acted.
        obs = await tools.observe()
        retry_btn = next(e for e in obs.elements if e.role == "button" and e.name == "Retry delete")
        with pytest.raises(ToolError, match="already acted"):
            await tools.click(retry_btn.ref)


@pytest.mark.asyncio
async def test_continue_run_includes_checkpoint_from_persisted_steps_and_approvals() -> None:
    captured_objectives: list[str] = []

    class _CaptureAgent(AgentRunner):
        framework = "adk"
        model_version = "checkpoint-test"

        async def run(
            self, *, objective: str, tools: InstrumentedToolSurface, emit_message: EmitMessageFn
        ) -> AgentRunResult:
            captured_objectives.append(objective)
            return AgentRunResult(summary="ok", tokens_in=0, tokens_out=0)

    repo = MemoryRunRepository()
    run = repo.create_run(
        RunRecord(
            framework="adk",
            model_version="checkpoint-test",
            objective="delete my posts on instagram",
            status="failed",
            error_message="429 RESOURCE_EXHAUSTED",
        )
    )
    repo.append_step(
        RunStepRecord(
            run_id=run.id,
            step_index=1,
            tool="goto",
            args={"url": "https://www.instagram.com/inzone582026/"},
            ref_or_url="https://www.instagram.com/inzone582026/",
            outcome="ok",
            detail={"url": "https://www.instagram.com/inzone582026/"},
        )
    )
    repo.append_step(
        RunStepRecord(
            run_id=run.id,
            step_index=2,
            tool="click",
            args={"ref": "r1"},
            ref_or_url="r1",
            outcome="ok",
            detail={"url": "https://www.instagram.com/inzone582026/p/DhSdBMoOPfB/", "role": "button", "name": "More options"},
        )
    )
    repo.create_approval(
        ApprovalRecord(
            run_id=run.id,
            targets=[{"url": "https://www.instagram.com/inzone582026/p/DhSdBMoOPfB/", "platform": "instagram", "description": "post 1"}],
            expires_at=utc_now(),
            decision="approved",
        )
    )
    repo.record_result(
        ResultRecord(
            run_id=run.id,
            target_url="https://www.instagram.com/inzone582026/p/DhSdBMoOPfB/",
            platform="instagram",
            verdict="removed",
            evidence="gone",
        )
    )

    app = create_app(repo=repo, agent_factory={"adk": _CaptureAgent()})
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        # GET /api/runs/{id} synthesizes initial user message even when run_messages is empty (after restart).
        detail = (await client.get(f"/api/runs/{run.id}")).json()
        assert detail["messages"][0]["role"] == "user"
        assert detail["messages"][0]["text"] == "delete my posts on instagram"

        cont = await client.post(f"/api/runs/{run.id}/continue", json={"message": "continue"})
        assert cont.status_code == 200
        for _ in range(40):
            if captured_objectives:
                break
            await asyncio.sleep(0.05)

    assert captured_objectives
    prompt = captured_objectives[0]
    assert "https://www.instagram.com/inzone582026/p/DhSdBMoOPfB/" in prompt
    assert "1. goto(" in prompt
    assert "2. click(r1)" in prompt
    assert "verified: removed" in prompt
    assert "do NOT restart from the home page" in prompt


@pytest.mark.skipif(
    not _FRONTEND_INDEX.exists(),
    reason="frontend/dist not built — run `npm --prefix frontend run build`",
)
@pytest.mark.asyncio
async def test_ui_history_click_loads_past_run_and_header_omits_budget_denominator() -> None:
    repo = MemoryRunRepository()
    run = repo.create_run(
        RunRecord(
            framework="adk",
            model_version="ui-hist",
            objective="cleanup old demo posts",
            step_budget=40,
            status="completed",
            finished_at=utc_now(),
        )
    )
    repo.append_step(
        RunStepRecord(
            run_id=run.id,
            step_index=1,
            tool="goto",
            args={"url": "https://example.invalid/profile"},
            ref_or_url="https://example.invalid/profile",
            latency_ms=120,
            outcome="ok",
            detail={"url": "https://example.invalid/profile"},
        )
    )
    repo.append_step(
        RunStepRecord(
            run_id=run.id,
            step_index=2,
            tool="observe",
            args={},
            ref_or_url=None,
            latency_ms=45,
            outcome="ok",
            detail={"element_count": 12},
        )
    )

    app = create_app(repo=repo)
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

            row = page.locator(".run-history-row", has_text="cleanup old demo posts")
            await row.wait_for(timeout=5000)
            await row.click()

            await page.locator(".step-line").first.wait_for(timeout=5000)
            assert await page.locator(".step-line").count() == 2
            assert await page.locator(".chat-bubble.user", has_text="cleanup old demo posts").count() == 1

            metrics_text = (await page.locator(".header-metrics").text_content()) or ""
            assert "steps 2" in metrics_text
            assert "/40" not in metrics_text
            await browser.close()
    finally:
        server.should_exit = True
        await srv_task
