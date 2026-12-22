"""Deterministic 5-stage baseline control arm (lifted from v1 behind AgentRunner).

Stages:
  1. Navigate (goto)
  2. Observe page (observe)
  3. Match target candidate using keywords derived from the objective (targets item permalink)
  4. Gate approval (request_removal)
  5. Execute two-step removal (no silent retry on StaleRefError once armed/acted)

Zero LLM calls (tokens_in=0, tokens_out=0, model_calls=0). Exists as the control
so comparison tables show whether either LLM framework beats plain code.
"""

from __future__ import annotations

import re

from backend.agents.base import AgentRunner, AgentRunResult, EmitMessageFn
from backend.agents.instrumented_tools import InstrumentedToolSurface
from backend.tools.models import StaleRefError

_URL_RE = re.compile(r"https?://[^\s'\"<>]+")
_QUOTED_RE = re.compile(r'["\']([^"\']{2,})["\']')
_PHONE_RE = re.compile(r"\b\d{3}[-.\s]\d{4}\b")
_STOP_WORDS = frozenset(
    {
        "the", "and", "for", "that", "this", "with", "from", "open", "find",
        "post", "posts", "mention", "mentioning", "mentions", "delete", "remove",
        "propose", "request", "removal", "after", "approval", "options", "menu",
        "click", "dialog", "confirm", "user", "decision", "respect", "check",
        "any", "none", "exists", "report", "already", "gone", "observe", "again",
        "your", "about", "into", "when", "then", "also", "without", "guessing",
        "inspect", "accurately", "what", "you", "http", "https",
    }
)


def _extract_match_terms(objective: str, fallback: str | None) -> list[str]:
    """Derive target match terms strictly from the objective text (4.5)."""
    quoted = [q.strip().lower() for q in _QUOTED_RE.findall(objective) if q.strip()]
    if quoted:
        return quoted
    phones = [p.lower() for p in _PHONE_RE.findall(objective)]
    if phones:
        return phones
    cleaned = _URL_RE.sub(" ", objective)
    tokens = [
        t.lower()
        for t in re.findall(r"[A-Za-z0-9_-]{3,}", cleaned)
        if t.lower() not in _STOP_WORDS
    ]
    if tokens:
        return tokens
    return [fallback.lower()] if fallback else []


class DeterministicBaselineAgent(AgentRunner):
    """Hand-written 5-stage deterministic pipeline matching the universal 11-tool contract."""

    framework = "baseline"
    model_version = "deterministic-baseline-v1"

    def __init__(self, *, default_url: str | None = None, match_keyword: str | None = None) -> None:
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

        # Stage 3: Match candidate item using objective-derived terms & collect its permalink URL.
        terms = _extract_match_terms(objective, self._match_keyword)
        target_heading: str | None = None
        target_permalink: str | None = None
        current_heading: str | None = None
        current_link: str | None = None
        matched_article = False

        for el in obs.elements:
            if el.role == "article":
                if matched_article:
                    break
                current_heading = None
                current_link = None
            elif el.role == "heading" and current_heading is None:
                current_heading = el.name
            elif el.role == "link" and current_link is None:
                if el.name.startswith("http://") or el.name.startswith("https://"):
                    current_link = el.name
            elif el.role == "text" and terms:
                text_l = el.name.lower()
                if any(term in text_l for term in terms):
                    matched_article = True
                    target_heading = current_heading or el.name[:40]
                    target_permalink = current_link

        if not matched_article or not target_heading:
            msg = "Baseline: no matching target found on page; taking no destructive action."
            await emit_message(msg)
            return AgentRunResult(summary=msg, tokens_in=0, tokens_out=0, model_calls=0)

        target_url = target_permalink or obs.url

        # Stage 4: Approval gate (never bypasses request_removal).
        gate_res = await tools.request_removal(
            [
                {
                    "url": target_url,
                    "platform": "demo",
                    "description": f"{target_heading} (matched by deterministic baseline)",
                }
            ]
        )
        if gate_res.status != "approved":
            msg = f"Baseline: approval gate returned {gate_res.status} ({gate_res.message}); stopping."
            await emit_message(msg)
            return AgentRunResult(summary=msg, tokens_in=0, tokens_out=0, model_calls=0)

        # Stage 5: Two-step execute. Wave 2 (2.5): never silently retry from the options button
        # after StaleRefError once approval may be armed or acted.
        obs = await tools.observe()
        opt_btn = next(
            (e for e in obs.elements if e.role == "button" and target_heading.lower() in e.name.lower() and "option" in e.name.lower()),
            None,
        )
        if opt_btn is None:
            msg = f"Baseline: target options control for '{target_heading}' not found."
            await emit_message(msg)
            return AgentRunResult(summary=msg, tokens_in=0, tokens_out=0, model_calls=0)
        try:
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
        except StaleRefError as exc:
            await emit_message(
                f"Baseline: StaleRefError during removal ({exc}); fresh approval required before retrying."
            )
            raise
