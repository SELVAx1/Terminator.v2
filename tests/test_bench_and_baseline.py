"""Tests for unified BenchRecord schema, baseline arm, replay isolation, and report grouping."""

from __future__ import annotations

from datetime import datetime, timezone

from backend.bench.record import (
    BenchRecord,
    RecordedToolCall,
    RecordedVerdict,
    build_record_from_run,
    count_wasted_calls,
    hash_args,
)
from backend.bench.report import generate_markdown_report
from backend.db.models import ResultRecord, RunStepRecord


def test_record_schema_wasted_calls_and_mode_grouped_report() -> None:
    now = datetime.now(timezone.utc)
    steps = [
        RunStepRecord(run_id="r1", step_index=1, tool="goto", args={"url": "http://x"}, outcome="ok", latency_ms=10),
        RunStepRecord(run_id="r1", step_index=2, tool="observe", args={}, outcome="ok", latency_ms=20),
        RunStepRecord(run_id="r1", step_index=3, tool="observe", args={}, outcome="ok", latency_ms=20),
    ]
    results = [
        ResultRecord(run_id="r1", target_url="http://x", platform="demo", verdict="removed", evidence="ok", verified_by="verifier")
    ]
    replay_rec = build_record_from_run(
        run_id="r1",
        mode="replay",
        framework="baseline",
        model_id="deterministic-baseline-v1",
        temperature=0.0,
        case_id="happy_path",
        repeat=1,
        objective="obj",
        started_at=now,
        finished_at=now,
        wall_ms=50,
        cold_start_ms=5,
        steps=steps,
        results=results,
        status="completed",
        model_calls=0,
        tokens_in=0,
        tokens_out=0,
        expected_outcome="removed",
    )
    assert replay_rec.failure_mode == "success"
    assert count_wasted_calls(replay_rec.tool_calls) == 1
    assert len(hash_args({"a": 1})) == 12

    live_rec = replay_rec.model_copy(update={"run_id": "r2", "mode": "live", "framework": "adk", "model_id": "gemini-3.5-flash-lite"})
    md = generate_markdown_report([replay_rec, live_rec])
    assert "## Mode: `replay`" in md
    assert "## Mode: `live`" in md
    assert "Latency p50/p95 ms" in md
    assert "Live mode note" in md
    assert "n=1 pass/case" in md


def test_report_latency_and_cold_start_appear_only_in_replay_mode() -> None:
    """Wave 6 (6.5): assert timing columns are strictly absent from live mode output."""
    now = datetime.now(timezone.utc)
    replay_rec = build_record_from_run(
        run_id="rr1",
        mode="replay",
        framework="baseline",
        model_id="deterministic-baseline-v1",
        temperature=0.0,
        case_id="happy_path",
        repeat=1,
        objective="obj",
        started_at=now,
        finished_at=now,
        wall_ms=50,
        cold_start_ms=5,
        steps=[RunStepRecord(run_id="rr1", step_index=1, tool="goto", args={"url": "http://x"}, outcome="ok", latency_ms=12)],
        results=[ResultRecord(run_id="rr1", target_url="http://x", platform="demo", verdict="removed", evidence="ok", verified_by="replay")],
        status="completed",
        model_calls=0,
        tokens_in=0,
        tokens_out=0,
        expected_outcome="removed",
    )
    live_rec = replay_rec.model_copy(update={"run_id": "rl1", "mode": "live", "framework": "adk", "model_id": "gemini-3.5-flash-lite"})
    md = generate_markdown_report([replay_rec, live_rec])
    replay_section, live_section = md.split("## Mode: `live`", 1)
    assert "Latency p50/p95 ms" in replay_section
    assert "Cold start med ms" in replay_section
    assert "Latency p50/p95 ms" not in live_section
    assert "Cold start med ms" not in live_section
    assert "Wall ms" not in live_section
