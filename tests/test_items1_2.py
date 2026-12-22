"""Red-then-green tests for Items 1 (ToolError/StaleRefError as data) and 2 (link navigation gate)."""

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
from backend.tools.models import StaleRefError


class _RaisingInstrumented:
    """Stub InstrumentedToolSurface raising ToolError or StaleRefError on every tool."""

    def __init__(self, exc: Exception) -> None:
        self._exc = exc

    async def goto(self, url: str):
        raise self._exc

    async def observe(self):
        raise self._exc

    async def click(self, ref: str):
        raise self._exc

    async def type(self, ref: str, text: str):
        raise self._exc

    async def press(self, key: str):
        raise self._exc

    async def scroll(self, direction: str = "down", amount: int = 500):
        raise self._exc

    async def wait_for(self, condition: str, timeout: int = 5000):
        raise self._exc

    async def wait(self, ms: int):
        raise self._exc

    async def screenshot(self):
        raise self._exc

    async def extract(self, schema: dict):
        raise self._exc

    async def request_removal(self, targets):
        raise self._exc


# --- ITEM 1 ---
@pytest.mark.asyncio
@pytest.mark.parametrize("exc_cls,msg", [
    (ToolError, "Approval gate blocked click on ref 'r1': unapproved"),
    (StaleRefError, "DOM changed since observe() — refusing to act on ref 'r1'"),
])
async def test_item1_adk_all_11_tools_return_errors_as_data(exc_cls, msg: str) -> None:
    exc = StaleRefError(msg, ref="r1", reasons=["tree_changed"]) if exc_cls is StaleRefError else ToolError(msg)
    tools = build_adk_tools(_RaisingInstrumented(exc))  # type: ignore[arg-type]
    assert len(tools) == 11
    sample_args = {
        "goto": ("http://example.invalid",),
        "observe": (),
        "click": ("r1",),
        "type": ("r1", "hello"),
        "press": ("Enter",),
        "scroll": ("down", 100),
        "wait_for": ("selector", 100),
        "wait": (10,),
        "screenshot": (),
        "extract": ({},),
        "request_removal": ([{"url": "http://x/1", "platform": "x", "description": "d"}],),
    }
    for t in tools:
        out = await t.func(*sample_args[t.name])
        assert out == {"ok": False, "error": str(exc)}, f"ADK tool '{t.name}' did not return error data: {out}"


@pytest.mark.asyncio
@pytest.mark.parametrize("exc_cls,msg", [
    (ToolError, "Approval gate blocked click on ref 'r1': unapproved"),
    (StaleRefError, "DOM changed since observe() — refusing to act on ref 'r1'"),
])
async def test_item1_agent_framework_all_11_tools_return_errors_as_data(exc_cls, msg: str) -> None:
    exc = StaleRefError(msg, ref="r1", reasons=["tree_changed"]) if exc_cls is StaleRefError else ToolError(msg)
    tools = build_agent_framework_tools(_RaisingInstrumented(exc))  # type: ignore[arg-type]
    assert len(tools) == 11
    sample_args = {
        "goto": ("http://example.invalid",),
        "observe": (),
        "click": ("r1",),
        "type": ("r1", "hello"),
        "press": ("Enter",),
        "scroll": ("down", 100),
        "wait_for": ("selector", 100),
        "wait": (10,),
        "screenshot": (),
        "extract": ({},),
        "request_removal": ([{"url": "http://x/1", "platform": "x", "description": "d"}],),
    }
    for t in tools:
        out = await t.func(*sample_args[t.name])
        assert out == {"ok": False, "error": str(exc)}, f"AF tool '{t.name}' did not return error data: {out}"


# --- ITEM 2 ---
@pytest.mark.asyncio
async def test_item2_non_destructive_link_navigation_allowed_destructive_link_and_button_blocked(tmp_path) -> None:
    profile_html = tmp_path / "profile.html"
    profile_html.write_text("<html><body><h1>Profile Page</h1></body></html>", encoding="utf-8")
    page = tmp_path / "nav.html"
    page.write_text(
        f"""<html><body>
          <a href="{profile_html.as_uri()}">Profile</a>
          <a href="{profile_html.as_uri()}?delete=1">Delete post</a>
          <button type="button">Trash</button>
        </body></html>""",
        encoding="utf-8",
    )

    repo = MemoryRunRepository()
    run = repo.create_run(RunRecord(framework="adk", model_version="test", objective="item2"))
    gate = LiveApprovalGate(run_id=run.id, repo=repo, event_bus=RunEventBus())

    async with BrowserSession(headless=True) as session:
        tools = UniversalToolSurface(session, approval_gate=gate)
        await tools.goto(page.as_uri())

        # Destructive link with NO approval -> MUST raise ToolError.
        obs = await tools.observe()
        del_link = next(e for e in obs.elements if e.role == "link" and e.name == "Delete post")
        with pytest.raises(ToolError, match="Approval gate blocked"):
            await tools.click(del_link.ref)

        # Button named "Trash" with NO approval -> MUST raise ToolError.
        obs = await tools.observe()
        trash_btn = next(e for e in obs.elements if e.role == "button" and e.name == "Trash")
        with pytest.raises(ToolError, match="Approval gate blocked"):
            await tools.click(trash_btn.ref)

        # Non-destructive link "Profile" with NO approval -> MUST succeed and navigate!
        obs = await tools.observe()
        prof_link = next(e for e in obs.elements if e.role == "link" and e.name == "Profile")
        res = await tools.click(prof_link.ref)
        assert res.ok is True
        await session.page.wait_for_load_state("domcontentloaded")
        assert "profile.html" in session.page.url
