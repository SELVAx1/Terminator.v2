"""Phase 2 fake agent: deterministically calls goto() and observe() only.

Exists solely to prove the chat UI, run record, step log, and SSE streaming
end-to-end before wiring real LLM agent runtimes in Phases 3 and 4.
"""

from __future__ import annotations

import re

from backend.agents.base import AgentRunner, AgentRunResult, EmitMessageFn
from backend.agents.instrumented_tools import InstrumentedToolSurface

_URL_RE = re.compile(r"https?://[^\s'\"<>]+")


class FakeGotoObserveAgent(AgentRunner):
    """Calls goto(url) and observe(), then summarizes element count."""

    framework = "fake"
    model_version = "fake-goto-observe-v1"

    def __init__(self, *, default_url: str) -> None:
        self._default_url = default_url

    async def run(
        self,
        *,
        objective: str,
        tools: InstrumentedToolSurface,
        emit_message: EmitMessageFn,
    ) -> AgentRunResult:
        match = _URL_RE.search(objective)
        target_url = match.group(0) if match else self._default_url

        await emit_message(f"Fake agent (Phase 2 demo): navigating to {target_url} and observing the page.")
        await tools.goto(target_url)
        obs = await tools.observe()

        interactive = sum(
            1
            for el in obs.elements
            if el.role in {
                "button", "link", "textbox", "searchbox", "combobox",
                "checkbox", "radio", "switch", "option", "tab", "menuitem",
            }
        )
        summary = (
            f"Observed {obs.element_count} pruned elements ({interactive} interactive) "
            f"on \"{obs.title}\" ({obs.url}). Snapshot hash: {obs.snapshot_hash}."
        )
        await emit_message(summary)
        return AgentRunResult(summary=summary, tokens_in=0, tokens_out=0)
