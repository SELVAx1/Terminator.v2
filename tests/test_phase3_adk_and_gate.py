"""Phase 3 tests: Google ADK tool surface + live approval gate end-to-end.

Tests MUST fail, not skip, when google-adk is absent.
"""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from backend.agents.adk_agent import AdkAgentRunner, build_adk_tools
from backend.agents.base import AgentRunner, AgentRunResult, EmitMessageFn
from backend.agents.events import RunEventBus
from backend.agents.instrumented_tools import InstrumentedToolSurface
from backend.agents.tool_descriptions import TOOL_DESCRIPTIONS
from backend.api.app import create_app
from backend.db.models import RunRecord
from backend.db.repository import MemoryRunRepository
from backend.tools import TOOL_NAMES
from backend.tools.browser import BrowserSession
from backend.tools.surface import UniversalToolSurface


class _ProposingTestAgent(AgentRunner):
    """Deterministic harness agent proving LiveApprovalGate suspend/approve/reject/replay safety."""

    framework = "adk"
    model_version = "gate-harness-v1"

    def __init__(self, target_url: str, *, propose_narrower_on_reject: bool = False) -> None:
        self._target_url = target_url
        self._propose_narrower_on_reject = propose_narrower_on_reject
        self.observed_gate_messages: list[str] = []

    async def run(
        self,
        *,
        objective: str,
        tools: InstrumentedToolSurface,
        emit_message: EmitMessageFn,
    ) -> AgentRunResult:
        await tools.goto(self._target_url)
        await tools.observe()
        res = await tools.request_removal(
            [
                {
                    "url": "https://example.invalid/posts/p1",
                    "platform": "demo",
                    "description": "Post Alpha mentioning phone 555-0100",
                }
            ]
        )
        self.observed_gate_messages.append(res.message)
        await emit_message(f"Gate returned status={res.status}: {res.message}")
        return AgentRunResult(summary=res.message)


@pytest.mark.asyncio
async def test_adk_sdk_installed_and_exact_11_function_tools(local_fixture_url: str) -> None:
    # MUST fail loudly (never pytest.skip) if google-adk is absent.
    import google.adk  # noqa: F401
    from google.adk.tools import FunctionTool

    repo = MemoryRunRepository()
    run = repo.create_run(RunRecord(framework="adk", model_version="test", objective="check tools"))
    async with BrowserSession(headless=True) as session:
        surface = UniversalToolSurface(session)
        instrumented = InstrumentedToolSurface(
            surface, run_id=run.id, repo=repo, event_bus=RunEventBus()
        )
        adk_tools = build_adk_tools(instrumented)
        assert all(isinstance(t, FunctionTool) for t in adk_tools)
        names = [t.name for t in adk_tools]
        assert sorted(names) == sorted(TOOL_NAMES)
        assert len(names) == 11
        # Confirm zero approval-bypass or destructive tools exist.
        forbidden = {"delete", "delete_post", "approve", "approve_removal", "mint_approval"}
        assert forbidden.isdisjoint(names)
        # Confirm shared canonical descriptions are attached verbatim.
        for t in adk_tools:
            assert t.description == TOOL_DESCRIPTIONS[t.name]


@pytest.mark.asyncio
async def test_adk_runner_fails_loudly_without_gemini_key(monkeypatch, local_fixture_url: str) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    repo = MemoryRunRepository()
    run = repo.create_run(RunRecord(framework="adk", model_version="gemini-3.5-flash-lite", objective="x"))
    runner = AdkAgentRunner()

    async def noop_emit(_text: str) -> None:
        return None

    async with BrowserSession(headless=True) as session:
        instrumented = InstrumentedToolSurface(
            UniversalToolSurface(session),
            run_id=run.id,
            repo=repo,
            event_bus=RunEventBus(),
        )
        with pytest.raises(RuntimeError, match="GEMINI_API_KEY"):
            await runner.run(objective="test", tools=instrumented, emit_message=noop_emit)


@pytest.mark.asyncio
async def test_live_approval_gate_suspends_approves_and_prevents_reuse(local_fixture_url: str) -> None:
    repo = MemoryRunRepository()
    agent = _ProposingTestAgent(local_fixture_url)
    app = create_app(repo=repo, agent_factory={"adk": agent})

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # Unknown framework is rejected loudly (422).
        bad_res = await client.post("/api/runs", json={"objective": "test", "framework": "unknown_arm"})
        assert bad_res.status_code == 422

        created = await client.post(
            "/api/runs",
            json={"objective": "Delete post mentioning my phone number", "framework": "adk"},
        )
        assert created.status_code == 201
        run_id = created.json()["id"]
        approval_token = created.json()["approval_token"]

        # Wait until the agent suspends at awaiting_approval and mints an approval record.
        approval_id = None
        for _ in range(100):
            detail = (await client.get(f"/api/runs/{run_id}")).json()
            if detail["approvals"]:
                assert detail["run"]["status"] == "awaiting_approval"
                approval_id = detail["approvals"][0]["id"]
                assert detail["approvals"][0]["targets"][0]["url"] == "https://example.invalid/posts/p1"
                assert detail["approvals"][0]["decision"] is None
                break
            await asyncio.sleep(0.05)
        assert approval_id is not None

        # Approve atomically with the per-run token (Wave 2.1).
        decided = await client.post(
            f"/api/approvals/{approval_id}/decision",
            json={"decision": "approved"},
            headers={"X-Run-Approval-Token": approval_token},
        )
        assert decided.status_code == 200
        assert decided.json()["approval"]["decision"] == "approved"
        assert decided.json()["approval"]["consumed_at"] is not None

        # Attempt to reuse the same approval -> MUST fail with 409 Conflict!
        replay = await client.post(
            f"/api/approvals/{approval_id}/decision",
            json={"decision": "approved"},
            headers={"X-Run-Approval-Token": approval_token},
        )
        assert replay.status_code == 409

        # Wait for run completion.
        for _ in range(100):
            detail = (await client.get(f"/api/runs/{run_id}")).json()
            if detail["run"]["status"] == "completed":
                break
            await asyncio.sleep(0.05)

        assert detail["run"]["status"] == "completed"
        assert any("approved by the user" in m for m in agent.observed_gate_messages)
        assert [s["tool"] for s in detail["steps"]] == ["goto", "observe", "request_removal"]
        assert detail["steps"][2]["outcome"] == "approved"


@pytest.mark.asyncio
async def test_live_approval_gate_rejection_returns_message_and_records_result(local_fixture_url: str) -> None:
    repo = MemoryRunRepository()
    agent = _ProposingTestAgent(local_fixture_url)
    app = create_app(repo=repo, agent_factory={"adk": agent})

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        created = await client.post(
            "/api/runs",
            json={"objective": "Delete post", "framework": "adk"},
        )
        run_id = created.json()["id"]
        approval_token = created.json()["approval_token"]

        approval_id = None
        for _ in range(100):
            detail = (await client.get(f"/api/runs/{run_id}")).json()
            if detail["approvals"]:
                approval_id = detail["approvals"][0]["id"]
                break
            await asyncio.sleep(0.05)
        assert approval_id is not None

        rejected = await client.post(
            f"/api/approvals/{approval_id}/decision",
            json={"decision": "rejected"},
            headers={"X-Run-Approval-Token": approval_token},
        )
        assert rejected.status_code == 200
        assert rejected.json()["approval"]["decision"] == "rejected"

        for _ in range(100):
            detail = (await client.get(f"/api/runs/{run_id}")).json()
            if detail["run"]["status"] == "completed":
                break
            await asyncio.sleep(0.05)

        assert detail["run"]["status"] == "completed"
        assert agent.observed_gate_messages == ["rejected by the user"]
        assert detail["steps"][2]["outcome"] == "rejected"
        assert len(detail["results"]) == 1
        assert detail["results"][0]["verdict"] == "rejected"

        # Check SSE replay includes approval_requested and approval_decided.
        events: list[str] = []
        async with client.stream("GET", f"/api/runs/{run_id}/events") as resp:
            async for line in resp.aiter_lines():
                if line.startswith("event: "):
                    ev = line[7:].strip()
                    events.append(ev)
                    if ev == "done":
                        break
        assert "approval_requested" in events
        assert "approval_decided" in events
