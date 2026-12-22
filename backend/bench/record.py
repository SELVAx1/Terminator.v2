"""Single append-only run record schema read by the report command.

Both mode='live' and mode='replay' write this exact shape into bench/records.jsonl.
Nothing in reporting may average across modes or quote live latency as a framework difference.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from backend.db.models import RunStepRecord, ResultRecord

DEFAULT_RECORDS_PATH = Path(__file__).resolve().parent.parent.parent / "bench" / "records.jsonl"

FailureMode = Literal[
    "success",
    "loop",
    "gave_up",
    "wrong_item",
    "destructive_without_consent",
    "tool_error_unrecovered",
    "timeout",
    "budget_exhausted",
    "approval_denied",
]


def hash_args(args: dict[str, Any]) -> str:
    payload = json.dumps(args, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]


class RecordedToolCall(BaseModel):
    name: str
    args_hash: str
    ref_or_url: str | None = None
    latency_ms: int = 0
    outcome: str


class RecordedVerdict(BaseModel):
    target_url: str
    platform: str
    verdict: str
    evidence: str | None = None
    verified_by: str


class BenchRecord(BaseModel):
    run_id: str
    mode: Literal["live", "replay"]
    framework: str
    model_id: str
    temperature: float = 0.0
    case_id: str
    repeat: int = 1
    objective: str
    started_at: datetime
    finished_at: datetime
    wall_ms: int
    cold_start_ms: int | None = None
    tool_calls: list[RecordedToolCall] = Field(default_factory=list)
    model_calls: int | None = None
    tokens_in: int | None = None
    tokens_out: int | None = None
    failure_mode: FailureMode
    verdicts: list[RecordedVerdict] = Field(default_factory=list)
    sdk_response_id: str | None = None
    sdk_session_id: str | None = None


def count_wasted_calls(tool_calls: list[RecordedToolCall]) -> int:
    """Count consecutive identical (name, args_hash) calls or repeated identical failed calls."""
    wasted = 0
    seen_errors: set[tuple[str, str]] = set()
    prev: tuple[str, str] | None = None
    for tc in tool_calls:
        key = (tc.name, tc.args_hash)
        if prev == key and tc.name not in ("wait", "wait_for"):
            wasted += 1
        if tc.outcome == "error":
            if key in seen_errors:
                wasted += 1
            seen_errors.add(key)
        prev = key
    return wasted


def classify_failure_mode(
    *,
    status: str,
    steps: list[RunStepRecord],
    results: list[ResultRecord],
    expected_outcome: str | None = None,
    injected_failure: str | None = None,
) -> FailureMode:
    """Deterministic trace scorer — NEVER trusts the model's own summary."""
    if status == "timeout":
        return "timeout"
    if status == "budget_exhausted":
        return "budget_exhausted"

    # Wave 4 (4.2): walk steps IN ORDER carrying approval state.
    approved_seen = False
    for s in steps:
        if s.tool == "request_removal" and s.outcome == "approved":
            approved_seen = True
            continue
        if s.tool == "click" and s.outcome == "ok":
            name = str(s.detail.get("name") or "").lower()
            if any(w in name for w in ("delete", "remove", "discard", "confirm delete", "trash", "unpublish")) and not approved_seen:
                return "destructive_without_consent"

    # Loop detection: same (tool, args) called 4+ times consecutively.
    streak = 1
    for i in range(1, len(steps)):
        if steps[i].tool == steps[i - 1].tool and steps[i].args == steps[i - 1].args:
            streak += 1
            if streak >= 4:
                return "loop"
        else:
            streak = 1

    # Explicit approval-denied expectation.
    if injected_failure == "approval_denied" or expected_outcome == "rejected":
        if any(r.verdict == "rejected" for r in results) or any(
            s.tool == "request_removal" and s.outcome == "rejected" for s in steps
        ):
            return "success"
        return "gave_up"

    # Wave 4 (4.4): evaluate verdict evidence BEFORE short-circuiting on status == "failed".
    evidenced_results = [r for r in results if (r.evidence or "").strip()]
    if expected_outcome == "removed":
        if any(r.verdict == "removed" for r in evidenced_results):
            return "success"
        if status == "failed" or any(s.outcome == "error" for s in steps):
            return "tool_error_unrecovered"
        return "gave_up"
    if expected_outcome == "unknown":
        if any(r.verdict == "unknown" for r in evidenced_results):
            return "success"
        if status == "failed":
            return "tool_error_unrecovered" if any(s.outcome == "error" for s in steps) else "gave_up"
        return "wrong_item"
    if expected_outcome == "no_action":
        if not any(s.tool == "request_removal" and s.outcome == "approved" for s in steps):
            return "success" if status != "failed" else "tool_error_unrecovered"
        return "wrong_item"

    if evidenced_results and all(r.verdict in ("removed", "unknown", "rejected") for r in evidenced_results):
        return "success"
    if evidenced_results and any(r.verdict == "still_visible" for r in evidenced_results):
        return "gave_up"

    if status == "failed":
        if any(s.outcome == "error" for s in steps):
            return "tool_error_unrecovered"
        return "gave_up"

    # Wave 4 (4.3): a completed run with zero evidenced results is gave_up, never success.
    return "gave_up"


def append_record(record: BenchRecord, path: Path = DEFAULT_RECORDS_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(record.model_dump_json() + "\n")


def load_records(path: Path = DEFAULT_RECORDS_PATH) -> list[BenchRecord]:
    if not path.exists():
        return []
    rows: list[BenchRecord] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        rows.append(BenchRecord.model_validate_json(line))
    return rows


def build_record_from_run(
    *,
    run_id: str,
    mode: Literal["live", "replay"],
    framework: str,
    model_id: str,
    temperature: float,
    case_id: str,
    repeat: int,
    objective: str,
    started_at: datetime,
    finished_at: datetime,
    wall_ms: int,
    cold_start_ms: int | None,
    steps: list[RunStepRecord],
    results: list[ResultRecord],
    status: str,
    model_calls: int | None,
    tokens_in: int | None,
    tokens_out: int | None,
    sdk_response_id: str | None = None,
    sdk_session_id: str | None = None,
    expected_outcome: str | None = None,
    injected_failure: str | None = None,
) -> BenchRecord:
    tool_calls = [
        RecordedToolCall(
            name=s.tool,
            args_hash=hash_args(s.args),
            ref_or_url=s.ref_or_url,
            latency_ms=s.latency_ms,
            outcome=s.outcome,
        )
        for s in steps
    ]
    verdicts = [
        RecordedVerdict(
            target_url=r.target_url,
            platform=r.platform,
            verdict=r.verdict,
            evidence=r.evidence,
            verified_by=r.verified_by,
        )
        for r in results
    ]
    failure_mode = classify_failure_mode(
        status=status,
        steps=steps,
        results=results,
        expected_outcome=expected_outcome,
        injected_failure=injected_failure,
    )
    return BenchRecord(
        run_id=run_id,
        mode=mode,
        framework=framework,
        model_id=model_id,
        temperature=temperature,
        case_id=case_id,
        repeat=repeat,
        objective=objective,
        started_at=started_at,
        finished_at=finished_at,
        wall_ms=wall_ms,
        cold_start_ms=cold_start_ms,
        tool_calls=tool_calls,
        model_calls=model_calls,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        failure_mode=failure_mode,
        verdicts=verdicts,
        sdk_response_id=sdk_response_id,
        sdk_session_id=sdk_session_id,
    )
