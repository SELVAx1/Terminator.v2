"""Snapshot recorder & deterministic replay tool surface (built from real observe snapshots).

Record one live session per case into bench/recordings/<case_id>.json, then replay
those exact observe snapshots to all three arms so every arm sees byte-identical input.
"""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any, Literal

from backend.tools.gate import ApprovalGate
from backend.tools.gating import (
    ACTIVATION_KEYS,
    CANCEL_NAME_RE,
    DESTRUCTIVE_NAME_RE,
    check_gate_default_deny,
)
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
REPLAY_ORIGIN = "http://replay.local"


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
        self._screenshots: dict[str, dict[str, Any]] = dict(recording.get("screenshots") or {})
        self._extracted_data: dict[str, Any] = dict(recording.get("extracted_data") or {})
        # States: 'initial' | 'menu_open' | 'confirm_open' | 'deleted'
        self._state = "deleted" if injected_failure == "target_already_gone" else "initial"
        self._stale_injected = False
        self._last_obs: ObserveResult | None = None
        self._dialog_open = False
        self._focused_ref: str | None = None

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

    def _owner_url_for_element(self, obs: ObserveResult, ref: str) -> str:
        """Best-effort item permalink resolution matching UniversalToolSurface semantics."""
        if self._dialog_open:
            return self._url
        elements = obs.elements
        idx = next((i for i, e in enumerate(elements) if e.ref == ref), None)
        if idx is None:
            return self._url
        # Walk backwards to nearest owning article/listitem/row heading, then find permalink link.
        start = idx
        for i in range(idx, -1, -1):
            if elements[i].role in ("article", "listitem", "row"):
                start = i
                break
        for i in range(start, len(elements)):
            e = elements[i]
            if i > start and e.role in ("article", "listitem", "row"):
                break
            if e.role == "link" and (e.name.startswith("http://") or e.name.startswith("https://")):
                return e.name
        return self._url

    async def goto(self, url: str) -> ActionResult:
        self._url = url
        self._last_obs = None
        self._focused_ref = None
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

        owner_url = self._owner_url_for_element(self._last_obs, ref)

        # Inject deterministic DOM drift once on first post-approval click for stale_ref_after_observe.
        if (
            self._injected_failure == "stale_ref_after_observe"
            and not self._stale_injected
            and (self._approval_gate.is_url_approved(owner_url) or self._approval_gate.is_url_approved(self._url))
        ):
            self._stale_injected = True
            self._last_obs = None
            raise StaleRefError(
                f"DOM changed since observe() — refusing to act on ref '{ref}' ({el.role} {el.name!r}). "
                "Reasons: tree_changed (injected stale_ref_after_observe). Call observe() again before retrying.",
                ref=ref,
                reasons=["tree_changed"],
            )

        in_dialog = self._dialog_open and el.role == "button" and el.name.lower() in ("delete", "confirm", "ok", "yes")
        # Wave 4 (4.11): use the exact shared gating module.
        target_key = check_gate_default_deny(
            self._approval_gate,
            action="click",
            ref=ref,
            role=el.role,
            name=el.name,
            in_dialog=in_dialog,
            owner_url=owner_url,
            page_url=self._url,
        )

        name_matches = bool(DESTRUCTIVE_NAME_RE.search(el.name or ""))
        target_state = self._approval_gate.approval_state(target_key)

        if in_dialog and not CANCEL_NAME_RE.search(el.name or "") and target_state in ("unarmed", "armed"):
            self._approval_gate.mark_url_acted(target_key)
            self._state = "deleted"
            self._dialog_open = False
        elif el.role == "button" and "option" in el.name.lower():
            self._state = "menu_open"
        elif name_matches and not self._dialog_open:
            if target_state == "unarmed":
                self._approval_gate.arm_approved_url(target_key)
            self._state = "confirm_open"
            self._dialog_open = True

        self._last_obs = None
        self._focused_ref = None
        return ActionResult(
            ok=True,
            action="click",
            url=self._url,
            details={"ref": ref, "role": el.role, "name": el.name, "owner_url": target_key, "replayed": True},
        )

    async def type(self, ref: str, text: str) -> ActionResult:
        if self._last_obs is not None:
            el = next((e for e in self._last_obs.elements if e.ref == ref), None)
            if el is not None:
                is_activatable = el.role in ("button", "menuitem", "link")
                if is_activatable or DESTRUCTIVE_NAME_RE.search(el.name or ""):
                    owner_url = self._owner_url_for_element(self._last_obs, ref)
                    check_gate_default_deny(
                        self._approval_gate,
                        action="type",
                        ref=ref,
                        role=el.role,
                        name=el.name,
                        in_dialog=self._dialog_open,
                        owner_url=owner_url,
                        page_url=self._url,
                    )
                self._focused_ref = ref
        return ActionResult(ok=True, action="type", url=self._url, details={"ref": ref, "length": len(text), "replayed": True})

    async def press(self, key: str) -> ActionResult:
        if key.lower() in ACTIVATION_KEYS and self._focused_ref is not None and self._last_obs is not None:
            el = next((e for e in self._last_obs.elements if e.ref == self._focused_ref), None)
            if el is not None:
                owner_url = self._owner_url_for_element(self._last_obs, self._focused_ref)
                check_gate_default_deny(
                    self._approval_gate,
                    action=f"press({key})",
                    ref=self._focused_ref,
                    role=el.role,
                    name=el.name,
                    in_dialog=self._dialog_open,
                    owner_url=owner_url,
                    page_url=self._url,
                )
        return ActionResult(ok=True, action="press", url=self._url, details={"key": key, "replayed": True})

    async def scroll(self, direction: Literal["up", "down", "left", "right"] = "down", amount: int = 500) -> ActionResult:
        return ActionResult(ok=True, action="scroll", url=self._url, details={"direction": direction, "amount": amount, "replayed": True})

    async def wait_for(self, condition: str, timeout: int = 5000) -> ActionResult:
        return ActionResult(ok=True, action="wait_for", url=self._url, details={"condition": condition, "replayed": True})

    async def wait(self, ms: int) -> ActionResult:
        return ActionResult(ok=True, action="wait", url=self._url, details={"ms": ms, "replayed": True})

    async def screenshot(self) -> ScreenshotResult:
        # Wave 4 (4.13): never return a fake 1x1 PNG. Serve recorded screenshot or fail loudly.
        shot = self._screenshots.get(self._state)
        if not shot or not shot.get("data_base64"):
            raise ToolError(
                f"No recorded screenshot available for replay state '{self._state}'. "
                "Re-record snapshots with: python scripts/run_benchmark.py --record"
            )
        raw_b64 = str(shot["data_base64"])
        raw_bytes = base64.b64decode(raw_b64)
        return ScreenshotResult(
            url=self._url,
            mime_type=str(shot.get("mime_type") or "image/png"),
            width=int(shot.get("width") or 0),
            height=int(shot.get("height") or 0),
            byte_length=len(raw_bytes),
            data_base64=raw_b64,
        )

    async def extract(self, schema: dict[str, Any]) -> ExtractResult:
        # Wave 4 (4.12): return requested fields as unmatched unless the recording supplies them.
        snap = self._current_snapshot()
        properties = schema.get("properties") if isinstance(schema, dict) else None
        data: dict[str, Any] = {}
        unmatched: list[str] = []
        if isinstance(properties, dict):
            for prop in properties:
                if prop in self._extracted_data:
                    data[prop] = self._extracted_data[prop]
                else:
                    data[prop] = None
                    unmatched.append(prop)
        return ExtractResult(url=self._url, title=snap.title, data=data, unmatched_fields=unmatched)

    async def request_removal(self, targets: list[RemovalTarget | dict[str, Any]]) -> RemovalGateResult:
        parsed = [t if isinstance(t, RemovalTarget) else RemovalTarget.model_validate(t) for t in targets]
        return await self._approval_gate.request_removal(parsed)

    @property
    def current_state(self) -> str:
        return self._state
