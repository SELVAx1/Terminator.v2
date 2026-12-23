"""Shared AgentRunner contract and system prompt used identically across arms."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Awaitable, Callable

from backend.agents.instrumented_tools import InstrumentedToolSurface

SHARED_SYSTEM_PROMPT = """You are a browser navigation agent operating a real web browser via universal accessibility tools.

Rules:
- Read pages using observe(), which returns a numbered accessibility tree with stable refs, roles, names, and states. Never guess CSS selectors or element positions.
- If a control has no accessible name (shown as "(unnamed)"), call screenshot() to inspect it visually.
- If an action fails because the DOM changed, observe() again and decide how to proceed.
- You have NO tool that deletes anything. When you have identified explicit items that match the user's objective, call request_removal(targets) with the exact item permalink URL (for example a post URL such as /status/<id>, never a profile, feed, or home page URL when a post permalink is visible), platform, and description/preview for each item.
- Wait for the user's decision from the approval gate. If rejected, you may propose a narrower set or stop.
- Never fabricate success, never claim an item was removed unless verified, and report blockers honestly.
"""


@dataclass
class AgentRunResult:
    summary: str
    tokens_in: int | None = 0
    tokens_out: int | None = 0
    model_calls: int | None = None
    sdk_response_id: str | None = None
    sdk_session_id: str | None = None


EmitMessageFn = Callable[[str], Awaitable[None]]


class AgentRunner(ABC):
    """Common interface implemented by FakeAgent (Phase 2), ADK (Phase 3), and Agent Framework (Phase 4)."""

    framework: str
    model_version: str

    @abstractmethod
    async def run(
        self,
        *,
        objective: str,
        tools: InstrumentedToolSurface,
        emit_message: EmitMessageFn,
    ) -> AgentRunResult:
        """Execute one objective against the instrumented universal tool surface."""
