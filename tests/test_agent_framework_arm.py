"""Tests for the native Microsoft Agent Framework arm (agent-framework-core + gemini)."""

from __future__ import annotations

import pytest

from backend.agents.agent_framework_agent import AgentFrameworkRunner, build_agent_framework_tools
from backend.agents.events import RunEventBus
from backend.agents.instrumented_tools import InstrumentedToolSurface
from backend.agents.tool_descriptions import TOOL_DESCRIPTIONS
from backend.db.models import RunRecord
from backend.db.repository import MemoryRunRepository
from backend.tools import TOOL_NAMES
from backend.tools.browser import BrowserSession
from backend.tools.surface import UniversalToolSurface


@pytest.mark.asyncio
async def test_agent_framework_sdk_and_exact_11_tools(local_fixture_url: str) -> None:
    # MUST fail loudly (never skip) if SDK is absent.
    import agent_framework  # noqa: F401
    import agent_framework_gemini  # noqa: F401

    repo = MemoryRunRepository()
    run = repo.create_run(RunRecord(framework="agent_framework", model_version="test", objective="tools"))
    async with BrowserSession(headless=True) as session:
        instrumented = InstrumentedToolSurface(
            UniversalToolSurface(session), run_id=run.id, repo=repo, event_bus=RunEventBus()
        )
        af_tools = build_agent_framework_tools(instrumented)
        names = [t.name for t in af_tools]
        assert sorted(names) == sorted(TOOL_NAMES)
        assert len(names) == 11
        forbidden = {"delete", "delete_post", "approve", "approve_removal", "mint_approval"}
        assert forbidden.isdisjoint(names)
        for t in af_tools:
            assert t.description == TOOL_DESCRIPTIONS[t.name]


@pytest.mark.asyncio
async def test_agent_framework_runner_fails_loudly_without_gemini_key(
    monkeypatch, local_fixture_url: str
) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    repo = MemoryRunRepository()
    run = repo.create_run(RunRecord(framework="agent_framework", model_version="test", objective="x"))
    runner = AgentFrameworkRunner()

    async def noop(_msg: str) -> None:
        return None

    async with BrowserSession(headless=True) as session:
        instrumented = InstrumentedToolSurface(
            UniversalToolSurface(session), run_id=run.id, repo=repo, event_bus=RunEventBus()
        )
        with pytest.raises(RuntimeError, match="GEMINI_API_KEY"):
            await runner.run(objective="test", tools=instrumented, emit_message=noop)
