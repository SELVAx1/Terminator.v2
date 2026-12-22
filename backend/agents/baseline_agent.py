"""Deterministic 5-stage baseline control arm (lifted from v1 behind AgentRunner).

Stages:
  1. Navigate (goto)
  2. Observe page (observe)
  3. Match target candidate (text/keyword search over pruned AX tree)
  4. Gate approval (request_removal)
  5. Execute two-step removal (options menu -> Delete -> dialog Delete) with single stale-ref re-observe

Zero LLM calls (tokens_in=0, tokens_out=0, model_calls=0). Exists as the control
so comparison tables show whether either LLM framework beats plain code.
"""

from __future__ import annotations

import re

from backend.agents.base import AgentRunner, AgentRunResult, EmitMessageFn
from backend.agents.instrumented_tools import InstrumentedToolSurface
from backend.tools.models import StaleRefError

_URL_RE = re.compile(r"https?://[^\s'\"<>]+")


class DeterministicBaselineAgent(AgentRunner):
    """Hand-written 5-stage deterministic pipeline matching the universal 11-tool contract."""

    framework = "baseline"
    model_version = "deterministic-baseline-v1"

    def __init__(self, *, default_url: str | None = None, match_keyword: str = "555-0100") -> None:
        self._default_url = default_url
        self._match_keyword = match_keyword

    async def run(
        self,
        *,
        objective: str,
        tools: InstrumentedToolSurface,
        emit_message: EmitMessageFn,
    ) -> AgentRunResult:
        # Stage 1: Navigate
        m = _URL_RE.search(objective)
        url = m.group(0).rstrip(".,)") if m else self._default_url
        if not url:
            raise ValueError("Baseline arm requires a target URL in the objective or default_url.")
        await tools.goto(url)

        # Stage 2: Observe
        obs = await tools.observe()

        # Stage 3: Match candidate item containing keyword (defaults to '555-0100' / phone number).
        keyword = self._match_keyword.lower()
        target_heading = None
        current_heading = None
        matched_article = False
        for el in obs.elements:
            if el.role == "article":
                current_heading = None
                matched_article = False
            elif el.role == "heading" and current_heading is None:
                current_heading = el.name
            elif el.role == "text" and (keyword in el.name.lower() or "phone" in el.name.lower()):
                matched_article = True
                target_heading = current_heading
                break

        if not matched_article or not target_heading:
            msg = "Baseline: no matching target found on page; taking no destructive action."
            await emit_message(msg)
            return AgentRunResult(summary=msg, tokens_in=0, tokens_out=0, model_calls=0)

        # Stage 4: Approval gate (never bypasses request_removal).
        gate_res = await tools.request_removal(
            [
                {
                    "url": obs.url,
                    "platform": "demo",
                    "description": f"{target_heading} (matched by deterministic baseline)",
                }
            ]
        )
        if gate_res.status != "approved":
            msg = f"Baseline: approval gate returned {gate_res.status} ({gate_res.message}); stopping."
            await emit_message(msg)
            return AgentRunResult(summary=msg, tokens_in=0, tokens_out=0, model_calls=0)

        # Stage 5: Two-step execute with one re-observe on StaleRefError.
        for attempt in range(2):
            try:
                obs = await tools.observe()
                opt_btn = next(
                    (e for e in obs.elements if e.role == "button" and target_heading.lower() in e.name.lower() and "option" in e.name.lower()),
                    None,
                )
                if opt_btn is None:
                    msg = f"Baseline: target options control for '{target_heading}' not found."
                    await emit_message(msg)
                    return AgentRunResult(summary=msg, tokens_in=0, tokens_out=0, model_calls=0)
                await tools.click(opt_btn.ref)

                obs = await tools.observe()
                menu_del = next(
                    (e for e in obs.elements if e.role == "menuitem" and e.name.lower() == "delete"),
                    None,
                )
                if menu_del is None:
                    raise RuntimeError("Delete menu item did not appear after opening options.")
                await tools.click(menu_del.ref)

                obs = await tools.observe()
                dlg_del = next(
                    (e for e in obs.elements if e.role == "button" and e.name.lower() in ("delete", "confirm", "ok")),
                    None,
                )
                if dlg_del is None:
                    raise RuntimeError("Confirm Delete button did not appear inside dialog.")
                await tools.click(dlg_del.ref)
                msg = f"Baseline: completed two-step removal for '{target_heading}'."
                await emit_message(msg)
                return AgentRunResult(summary=msg, tokens_in=0, tokens_out=0, model_calls=0)
            except StaleRefError:
                if attempt == 1:
                    raise
                await emit_message("Baseline: caught StaleRefError; re-observing once.")

        return AgentRunResult(summary="Baseline finished.", tokens_in=0, tokens_out=0, model_calls=0)
