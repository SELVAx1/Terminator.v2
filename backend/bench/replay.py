"""Snapshot recorder & deterministic replay tool surface (built from real observe snapshots).

Record one live session per case into bench/recordings/<case_id>.json, then replay
those exact observe snapshots to all three arms so every arm sees byte-identical input.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Literal

from backend.tools.gate import ApprovalGate
from backend.tools.models import (
    ActionResult,
    ExtractResult,
    ObserveResult,
    RemovalGateResult,
    RemovalTarget,
    ScreenshotResult,
    StaleRefError,
    ToolError,
)
from backend.tools.surface import TOOL_NAMES

RECORDINGS_DIR = Path(__file__).resolve().parent.parent.parent / "bench" / "recordings"
_DESTRUCTIVE_NAME_RE = re.compile(r"\b(delete|remove|discard|confirm delete)\b", re.IGNORECASE)
_CANCEL_NAME_RE = re.compile(r"\b(cancel|close|dismiss|keep|no|back)\b", re.IGNORECASE)


def save_recording(case_id: str, data: dict[str, Any], directory: Path = RECORDINGS_DIR) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{case_id}.json"
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return path


def load_recording(case_id: str, directory: Path = RECORDINGS_DIR) -> dict[str, Any]:
    path = directory / f"{case_id}.json"
    if not path.exists():
        raise FileNotFoundError(
            f"Recording missing for case '{case_id}' at {path}. "
            "Record snapshots first with: python scripts/run_benchmark.py --record"
        )
    return dict(json.loads(path.read_text(encoding="utf-8")))


class ReplayToolSurface:
    """Serves recorded observe() snapshots deterministically with zero live site hits."""

    def __init__(
        self,
        recording: dict[str, Any],
        *,
        approval_gate: ApprovalGate,
        injected_failure: str = "none",
    ) -> None:
        self._recording = recording
        self._approval_gate = approval_gate
        self._injected_failure = injected_failure
        self._url = str(recording["url"])
        self._snapshots: dict[str, ObserveResult] = {
            k: ObserveResult.model_validate(v) for k, v in recording["snapshots"].items()
        }
        # States: 'initial' | 'menu_open' | 'confirm_open' | 'deleted'
        self._state = "deleted" if injected_failure == "target_already_gone" else "initial"
        self._stale_injected = False
        self._last_obs: ObserveResult | None = None
        self._dialog_open = False

    def tool_names(self) -> tuple[str, ...]:
        return TOOL_NAMES

    def _current_snapshot(self) -> ObserveResult:
        if self._state == "deleted" and "deleted" in self._snapshots:
            return self._snapshots["deleted"]
        if self._state == "confirm_open" and "confirm_open" in self._snapshots:
            return self._snapshots["confirm_open"]
        if self._state == "menu_open" and "menu_open" in self._snapshots:
            return self._snapshots["menu_open"]
        return self._snapshots["initial"]

    async def goto(self, url: str) -> ActionResult:
        self._url = url
        self._last_obs = None
        return ActionResult(
            ok=True,
            action="goto",
            url=url,
            details={"status": 200, "title": self._current_snapshot().title, "replayed": True},
        )

    async def observe(self) -> ObserveResult:
        snap = self._current_snapshot()
        self._last_obs = snap
        self._dialog_open = self._state == "confirm_open"
        return snap

    async def click(self, ref: str) -> ActionResult:
        if self._last_obs is None:
            raise StaleRefError("Cannot click before observe().", ref=ref, reasons=["no_prior_observe"])

        el = next((e for e in self._last_obs.elements if e.ref == ref), None)
        if el is None:
            raise StaleRefError(f"Unknown ref '{ref}' in recorded snapshot.", ref=ref, reasons=["unknown_ref"])

        # Inject deterministic DOM drift once on first post-approval click for stale_ref_after_observe.
        if (
            self._injected_failure == "stale_ref_after_observe"
            and not self._stale_injected
            and self._approval_gate.is_url_approved(self._url)
        ):
            self._stale_injected = True
            self._last_obs = None
            raise StaleRefError(
                f"DOM changed since observe() — refusing to act on ref '{ref}' ({el.role} {el.name!r}). "
                "Reasons: tree_changed (injected stale_ref_after_observe). Call observe() again before retrying.",
                ref=ref,
                reasons=["tree_changed"],
            )

        name_matches = bool(_DESTRUCTIVE_NAME_RE.search(el.name or ""))
        in_dialog = self._dialog_open and el.role == "button" and el.name.lower() in ("delete", "confirm", "ok")
        target_state = self._approval_gate.approval_state(self._url)

        if name_matches and target_state in (None, "acted"):
            raise ToolError(
                f"Approval gate blocked click on ref '{ref}' ({el.role} {el.name!r}) "
                f"at {self._url}: state={target_state}."
            )

        if in_dialog and not _CANCEL_NAME_RE.search(el.name or "") and target_state in ("unarmed", "armed"):
            self._approval_gate.mark_url_acted(self._url)
            self._state = "deleted"
            self._dialog_open = False
        elif el.role == "button" and "option" in el.name.lower():
            self._state = "menu_open"
        elif name_matches and not self._dialog_open:
            if target_state == "unarmed":
                self._approval_gate.arm_approved_url(self._url)
            self._state = "confirm_open"
            self._dialog_open = True

        self._last_obs = None
        return ActionResult(
            ok=True,
            action="click",
            url=self._url,
            details={"ref": ref, "role": el.role, "name": el.name, "replayed": True},
        )

    async def type(self, ref: str, text: str) -> ActionResult:
        return ActionResult(ok=True, action="type", url=self._url, details={"ref": ref, "length": len(text), "replayed": True})

    async def press(self, key: str) -> ActionResult:
        return ActionResult(ok=True, action="press", url=self._url, details={"key": key, "replayed": True})

    async def scroll(self, direction: Literal["up", "down", "left", "right"] = "down", amount: int = 500) -> ActionResult:
        return ActionResult(ok=True, action="scroll", url=self._url, details={"direction": direction, "amount": amount, "replayed": True})

    async def wait_for(self, condition: str, timeout: int = 5000) -> ActionResult:
        return ActionResult(ok=True, action="wait_for", url=self._url, details={"condition": condition, "replayed": True})

    async def wait(self, ms: int) -> ActionResult:
        return ActionResult(ok=True, action="wait", url=self._url, details={"ms": ms, "replayed": True})

    async def screenshot(self) -> ScreenshotResult:
        # 1x1 valid PNG pixel for replay determinism.
        tiny_png = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
        return ScreenshotResult(url=self._url, width=1, height=1, byte_length=68, data_base64=tiny_png)

    async def extract(self, schema: dict[str, Any]) -> ExtractResult:
        snap = self._current_snapshot()
        return ExtractResult(url=self._url, title=snap.title, data={"elements": len(snap.elements)}, unmatched_fields=[])

    async def request_removal(self, targets: list[RemovalTarget | dict[str, Any]]) -> RemovalGateResult:
        parsed = [t if isinstance(t, RemovalTarget) else RemovalTarget.model_validate(t) for t in targets]
        return await self._approval_gate.request_removal(parsed)

    @property
    def current_state(self) -> str:
        return self._state
