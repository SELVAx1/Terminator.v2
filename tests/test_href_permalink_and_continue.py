"""Tests for observe() link hrefs, permalink-aware owner URL resolution, and same-run continuation."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from backend.agents.approval_gate import LiveApprovalGate
from backend.agents.base import AgentRunner, AgentRunResult, EmitMessageFn
from backend.agents.events import RunEventBus
from backend.agents.instrumented_tools import InstrumentedToolSurface
from backend.api.app import create_app
from backend.db.models import RunRecord
from backend.db.repository import MemoryRunRepository
from backend.tools import ToolError, UniversalToolSurface
from backend.tools.browser import BrowserSession


@pytest.mark.asyncio
async def test_observe_includes_link_hrefs_and_owner_prefers_item_permalink(tmp_path) -> None:
    page = tmp_path / "social_feed.html"
    real_permalink = "https://x.com/suizues/status/987654321"
    profile_link = "https://x.com/suizues"
    page.write_text(
        f"""<!doctype html><html><body>
          <article>
            <a href="{profile_link}">@suizues</a>
            <a href="{real_permalink}"><time datetime="2026-12-23T10:00:00Z">1h</time></a>
            <p>Comment: Wow</p>
            <button id="more-btn" onclick="document.body.dataset.more='opened'">More</button>
          </article>
        </body></html>""",
        encoding="utf-8",
    )
    repo = MemoryRunRepository()
    run = repo.create_run(RunRecord(framework="adk", model_version="test", objective="href-test"))
    gate = LiveApprovalGate(run_id=run.id, repo=repo, event_bus=RunEventBus())

    async with BrowserSession(headless=True) as session:
        tools = UniversalToolSurface(session, approval_gate=gate)
        await tools.goto(page.as_uri())

        obs = await tools.observe()
        # 1) observe() exposes real href on the link element AND in formatted output.
        time_link = next(e for e in obs.elements if e.role == "link" and real_permalink in (e.href or ""))
        assert time_link.href == real_permalink
        assert f"-> {real_permalink}" in obs.formatted
        assert time_link.state == {}

        # 2) Clicking "More" WITHOUT approval fails referencing the REAL post permalink, NOT profile URL!
        more_btn = next(e for e in obs.elements if e.role == "button" and e.name == "More")
        with pytest.raises(ToolError) as exc:
            await tools.click(more_btn.ref)
        assert real_permalink in str(exc.value)
        assert f"for item '{profile_link}'" not in str(exc.value)

        # 3) Approving the REAL post permalink lets clicking "More" succeed!
        gate._approved_urls.add(real_permalink)
        gate._url_states[real_permalink] = "unarmed"
        obs = await tools.observe()
        more_btn = next(e for e in obs.elements if e.role == "button" and e.name == "More")
        res = await tools.click(more_btn.ref)
        assert res.ok is True
        assert await session.page.evaluate("() => document.body.dataset.more || ''") == "opened"


@pytest.mark.asyncio
async def test_continue_run_keeps_same_run_id_messages_and_monotonic_steps(tmp_path) -> None:
    page = tmp_path / "simple.html"
    page.write_text("<html><body><p>Hello world</p></body></html>", encoding="utf-8")
    seen_objectives: list[str] = []

    class _RecordingAgent(AgentRunner):
        framework = "adk"
        model_version = "continue-test-v1"

        async def run(
            self, *, objective: str, tools: InstrumentedToolSurface, emit_message: EmitMessageFn
        ) -> AgentRunResult:
            seen_objectives.append(objective)
            await tools.goto(page.as_uri())
            await tools.observe()
            await emit_message(f"Turn {len(seen_objectives)} completed.")
            return AgentRunResult(summary="ok", tokens_in=0, tokens_out=0)

    repo = MemoryRunRepository()
    app = create_app(repo=repo, agent_factory={"adk": _RecordingAgent()})
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        created = await client.post("/api/runs", json={"objective": "check my posts", "framework": "adk"})
        assert created.status_code == 201
        run_id = created.json()["id"]

        for _ in range(80):
            d1 = (await client.get(f"/api/runs/{run_id}")).json()
            if d1["run"]["status"] == "completed":
                break
            await asyncio.sleep(0.05)
        assert d1["run"]["status"] == "completed"
        assert len(d1["steps"]) == 2

        cont = await client.post(
            f"/api/runs/{run_id}/continue",
            json={"message": "yes delete them"},
        )
        assert cont.status_code == 200
        assert cont.json()["id"] == run_id

        for _ in range(80):
            d2 = (await client.get(f"/api/runs/{run_id}")).json()
            if d2["run"]["status"] == "completed" and len(d2["steps"]) == 4:
                break
            await asyncio.sleep(0.05)

        assert d2["run"]["status"] == "completed"
        assert [s["step_index"] for s in d2["steps"]] == [1, 2, 3, 4]
        assert any(m["text"] == "yes delete them" for m in d2["messages"])
        assert "Original objective: check my posts" in seen_objectives[1]
        assert "yes delete them" in seen_objectives[1]
