"""Step-recording wrapper around UniversalToolSurface.

Every single tool call goes through InstrumentedToolSurface so:
- It gets a sequential step_index.
- Its latency, args, ref_or_url, outcome, and detail are persisted to run_steps.
- A live SSE event is broadcast immediately so the UI shows every step in real time.
- Errors are recorded and re-raised loudly — never swallowed.
"""

from __future__ import annotations

import re
import time
from typing import Any, Awaitable, Callable, Literal

_SECRET_FIELD_RE = re.compile(
    r"\b(password|passcode|secret|token|api[_\s-]?key|otp|pin|ssn|cvv|auth|credential)\b",
    re.IGNORECASE,
)


def _redact_observe_result(obs: ObserveResult) -> str:
    """Wave 3 (3.2): redact value and mirrored child text for password/secret controls before persistence."""
    secret_values: set[str] = set()
    lines = [
        f"URL: {obs.url}",
        f"Title: {obs.title}",
        f"Snapshot: {obs.snapshot_hash} ({obs.element_count} elements)",
        "",
    ]
    for el in obs.elements:
        if el.role in ("textbox", "searchbox", "combobox") and _SECRET_FIELD_RE.search(el.name or ""):
            val = el.state.get("value")
            if isinstance(val, str) and val:
                secret_values.add(val)
                redacted_state = {**el.state, "value": "[REDACTED]"}
                lines.append(el.model_copy(update={"state": redacted_state}).format_line())
                continue
        if el.role == "text" and el.name in secret_values:
            lines.append(el.model_copy(update={"name": "[REDACTED]"}).format_line())
            continue
        lines.append(el.format_line())
    return "\n".join(lines)

from backend.agents.events import RunEventBus
from backend.db.models import RunStepRecord, StepOutcome
from backend.db.repository import RunRepository
from backend.tools.models import (
    ActionResult,
    ExtractResult,
    ObserveResult,
    RemovalGateResult,
    RemovalTarget,
    ScreenshotResult,
)
from backend.tools.surface import TOOL_NAMES, UniversalToolSurface


class StepBudgetExceededError(RuntimeError):
    """Raised when a run exceeds its configured step budget."""


class InstrumentedToolSurface:
    """Wraps UniversalToolSurface to persist every call to run_steps and stream SSE."""

    def __init__(
        self,
        surface: UniversalToolSurface,
        *,
        run_id: str,
        repo: RunRepository,
        event_bus: RunEventBus,
        step_budget: int = 40,
    ) -> None:
        self._surface = surface
        self._run_id = run_id
        self._repo = repo
        self._event_bus = event_bus
        self._step_budget = step_budget
        self._step_index = len(repo.list_steps(run_id))

    @property
    def step_count(self) -> int:
        return self._step_index

    def tool_names(self) -> tuple[str, ...]:
        return TOOL_NAMES

    async def _run_step(
        self,
        tool: str,
        args: dict[str, Any],
        ref_or_url: str | None,
        fn: Callable[[], Awaitable[Any]],
        summarize: Callable[[Any], dict[str, Any]],
        outcome_fn: Callable[[Any], StepOutcome] | None = None,
    ) -> Any:
        if self._step_index >= self._step_budget:
            raise StepBudgetExceededError(
                f"Step budget exhausted ({self._step_budget} steps) before calling {tool}."
            )
        self._step_index += 1
        idx = self._step_index
        started = time.perf_counter()

        try:
            result = await fn()
            latency_ms = int((time.perf_counter() - started) * 1000)
            outcome: StepOutcome = outcome_fn(result) if outcome_fn else "ok"
            detail = summarize(result)
            step = self._repo.append_step(
                RunStepRecord(
                    run_id=self._run_id,
                    step_index=idx,
                    tool=tool,
                    args=args,
                    ref_or_url=ref_or_url,
                    latency_ms=latency_ms,
                    outcome=outcome,
                    detail=detail,
                )
            )
            await self._event_bus.publish(self._run_id, "step", step.model_dump(mode="json"))
            return result
        except Exception as exc:
            latency_ms = int((time.perf_counter() - started) * 1000)
            step = self._repo.append_step(
                RunStepRecord(
                    run_id=self._run_id,
                    step_index=idx,
                    tool=tool,
                    args=args,
                    ref_or_url=ref_or_url,
                    latency_ms=latency_ms,
                    outcome="error",
                    detail={"error_type": type(exc).__name__, "error": str(exc)},
                )
            )
            await self._event_bus.publish(self._run_id, "step", step.model_dump(mode="json"))
            raise

    async def goto(self, url: str) -> ActionResult:
        return await self._run_step(
            "goto",
            {"url": url},
            url,
            lambda: self._surface.goto(url),
            lambda r: {"url": r.url, "status": r.details.get("status"), "title": r.details.get("title")},
        )

    async def observe(self) -> ObserveResult:
        return await self._run_step(
            "observe",
            {},
            None,
            lambda: self._surface.observe(),
            lambda r: {
                "url": r.url,
                "title": r.title,
                "snapshot_hash": r.snapshot_hash,
                "element_count": r.element_count,
                "formatted": _redact_observe_result(r),
            },
        )

    async def click(self, ref: str) -> ActionResult:
        return await self._run_step(
            "click",
            {"ref": ref},
            ref,
            lambda: self._surface.click(ref),
            lambda r: {"url": r.url, **r.details},
        )

    async def type(self, ref: str, text: str) -> ActionResult:
        # Wave 3 (3.1): persist length and redaction marker only — NEVER raw typed text.
        return await self._run_step(
            "type",
            {"ref": ref, "text": "[REDACTED]", "length": len(text)},
            ref,
            lambda: self._surface.type(ref, text),
            lambda r: {"url": r.url, **r.details},
        )

    async def press(self, key: str) -> ActionResult:
        return await self._run_step(
            "press",
            {"key": key},
            None,
            lambda: self._surface.press(key),
            lambda r: {"url": r.url, **r.details},
        )

    async def scroll(
        self,
        direction: Literal["up", "down", "left", "right"] = "down",
        amount: int = 500,
    ) -> ActionResult:
        return await self._run_step(
            "scroll",
            {"direction": direction, "amount": amount},
            None,
            lambda: self._surface.scroll(direction, amount),
            lambda r: {"url": r.url, **r.details},
        )

    async def wait_for(self, condition: str, timeout: int = 5000) -> ActionResult:
        return await self._run_step(
            "wait_for",
            {"condition": condition, "timeout": timeout},
            None,
            lambda: self._surface.wait_for(condition, timeout),
            lambda r: {"url": r.url, **r.details},
        )

    async def wait(self, ms: int) -> ActionResult:
        return await self._run_step(
            "wait",
            {"ms": ms},
            None,
            lambda: self._surface.wait(ms),
            lambda r: {"url": r.url, **r.details},
        )

    async def screenshot(self) -> ScreenshotResult:
        return await self._run_step(
            "screenshot",
            {},
            None,
            lambda: self._surface.screenshot(),
            lambda r: {
                "url": r.url,
                "width": r.width,
                "height": r.height,
                "byte_length": r.byte_length,
            },
        )

    async def extract(self, schema: dict[str, Any]) -> ExtractResult:
        return await self._run_step(
            "extract",
            {"schema": schema},
            None,
            lambda: self._surface.extract(schema),
            lambda r: {
                "url": r.url,
                "title": r.title,
                "data": r.data,
                "unmatched_fields": r.unmatched_fields,
            },
        )

    async def request_removal(self, targets: list[RemovalTarget | dict[str, Any]]) -> RemovalGateResult:
        target_dicts = [
            t.model_dump() if isinstance(t, RemovalTarget) else dict(t)
            for t in targets
        ]
        first_url = target_dicts[0].get("url") if target_dicts else None
        return await self._run_step(
            "request_removal",
            {"targets": target_dicts},
            first_url,
            lambda: self._surface.request_removal(targets),
            lambda r: r.model_dump(),
            outcome_fn=lambda r: (
                "approved" if r.status == "approved" else ("rejected" if r.status == "rejected" else "error")
            ),
        )
