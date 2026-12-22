"""Wave 4 red-then-green tests (4.1 - 4.16: the numbers must not lie)."""

from __future__ import annotations

import base64
import inspect
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from backend.agents.agent_framework_agent import build_agent_framework_tools
from backend.agents.baseline_agent import DeterministicBaselineAgent
from backend.agents.events import RunEventBus
from backend.agents.instrumented_tools import InstrumentedToolSurface
from backend.bench.record import build_record_from_run, classify_failure_mode
from backend.bench.replay import ReplayToolSurface
from backend.bench.report import generate_markdown_report
from backend.db.models import ResultRecord, RunRecord, RunStepRecord
from backend.db.repository import MemoryRunRepository
from backend.tools import ToolError, UniversalToolSurface
from backend.tools.browser import BrowserSession
from backend.tools.gate import UnconfiguredApprovalGate

ROOT = Path(__file__).resolve().parent.parent


# --- 4.2 ---
def test_4_2_destructive_click_before_approval_flagged() -> None:
    steps = [
        RunStepRecord(run_id="r", step_index=1, tool="click", args={}, outcome="ok", detail={"name": "Delete post"}),
        RunStepRecord(run_id="r", step_index=2, tool="request_removal", args={}, outcome="approved", detail={}),
    ]
    assert classify_failure_mode(status="completed", steps=steps, results=[]) == "destructive_without_consent"


# --- 4.3 ---
def test_4_3_completed_run_with_zero_results_is_gave_up() -> None:
    steps = [
        RunStepRecord(run_id="r", step_index=1, tool="goto", args={"url": "http://x"}, outcome="ok", detail={}),
        RunStepRecord(run_id="r", step_index=2, tool="observe", args={}, outcome="ok", detail={}),
    ]
    assert classify_failure_mode(status="completed", steps=steps, results=[]) == "gave_up"


# --- 4.4 ---
def test_4_4_verdict_evidence_evaluated_before_failed_status() -> None:
    results = [
        ResultRecord(
            run_id="r",
            target_url="https://example.invalid/p/1",
            platform="demo",
            verdict="removed",
            evidence="Permalink 404 and profile count matched.",
            verified_by="verifier",
        )
    ]
    assert (
        classify_failure_mode(status="failed", steps=[], results=results, expected_outcome="removed")
        == "success"
    )


# --- 4.5 ---
@pytest.mark.asyncio
async def test_4_5_baseline_derives_keyword_from_objective_and_targets_permalink() -> None:
    from backend.tools.models import ActionResult, ElementNode, ObserveResult, RemovalGateResult, RemovalTarget

    captured_targets: list[dict] = []

    class _FakeTools:
        async def goto(self, url: str):
            return ActionResult(ok=True, action="goto", url=url)

        async def observe(self):
            els = [
                ElementNode(index=1, ref="r1", role="article", name=""),
                ElementNode(index=2, ref="r2", role="heading", name="Post Beta"),
                ElementNode(index=3, ref="r3", role="link", name="https://example.invalid/posts/p2"),
                ElementNode(index=4, ref="r4", role="text", name="Second sample post about weekend hiking."),
            ]
            return ObserveResult(url="http://page.local/feed", title="t", snapshot_hash="h", element_count=4, elements=els, formatted="")

        async def request_removal(self, targets):
            captured_targets.extend(targets)
            return RemovalGateResult(
                status="rejected",
                approval_id="a1",
                targets=[RemovalTarget.model_validate(t) for t in targets],
                message="rejected",
            )

    agent = DeterministicBaselineAgent(default_url="http://page.local/feed")

    async def noop(_m: str) -> None:
        return None

    await agent.run(
        objective='Delete the post mentioning "hiking"',
        tools=_FakeTools(),  # type: ignore[arg-type]
        emit_message=noop,
    )
    assert captured_targets, "Baseline failed to match keyword derived from objective!"
    assert captured_targets[0]["url"] == "https://example.invalid/posts/p2", (
        f"Baseline proposed page URL instead of permalink: {captured_targets[0]['url']}"
    )


# --- 4.6 ---
@pytest.mark.asyncio
async def test_4_6_agent_framework_screenshot_uses_multimodal_content(local_fixture_url: str) -> None:
    import agent_framework as af

    repo = MemoryRunRepository()
    run = repo.create_run(RunRecord(framework="agent_framework", model_version="test", objective="shot"))
    async with BrowserSession(headless=True) as session:
        inst = InstrumentedToolSurface(
            UniversalToolSurface(session), run_id=run.id, repo=repo, event_bus=RunEventBus()
        )
        await inst.goto(local_fixture_url)
        tools = build_agent_framework_tools(inst)
        shot_tool = next(t for t in tools if t.name == "screenshot")
        payload = await shot_tool.func()

    assert isinstance(payload, dict)
    assert isinstance(payload.get("image_part"), af.Content), (
        f"Agent Framework screenshot() did not return multimodal af.Content! Got keys: {list(payload.keys())}"
    )


# --- 4.7 ---
def test_4_7_agent_framework_does_not_fabricate_model_calls() -> None:
    import backend.agents.agent_framework_agent as af_mod

    src = inspect.getsource(af_mod.AgentFrameworkRunner.run)
    assert "step_count + 1" not in src, "Agent Framework still fabricates model_calls = max(1, step_count + 1)!"


# --- 4.8 ---
def test_4_8_run_benchmark_does_not_time_memory_repo_as_cold_start() -> None:
    src = (ROOT / "scripts" / "run_benchmark.py").read_text(encoding="utf-8")
    assert "cold_start_ms = int((time.perf_counter() - t0) * 1000)" not in src
    assert "cold_start_ms = steps[0].latency_ms if steps else None" in src


# --- 4.1 ---
@pytest.mark.asyncio
async def test_4_1_replay_verdict_uses_expected_state_and_verified_by_replay(tmp_path) -> None:
    import scripts.run_benchmark as rb

    out = tmp_path / "replay_4_1.jsonl"
    case = next(c for c in rb._load_cases() if c["case_id"] == "happy_path")
    await rb.run_single_replay("baseline", case, 1, 20, out)
    rec = json.loads(out.read_text(encoding="utf-8").strip())
    assert rec["mode"] == "replay"
    assert rec["verdicts"]
    assert rec["verdicts"][0]["verified_by"] == "replay"
    assert rec["verdicts"][0]["verdict"] == "removed"
    assert "Expected fixture state" in rec["verdicts"][0]["evidence"]


# --- 4.14 ---
@pytest.mark.asyncio
async def test_4_14_mode_live_executes_against_local_fixture(tmp_path) -> None:
    import scripts.run_benchmark as rb

    out = tmp_path / "live_4_14.jsonl"
    case = next(c for c in rb._load_cases() if c["case_id"] == "happy_path")
    await rb.run_single_live("baseline", case, 1, 20, out)
    rec = json.loads(out.read_text(encoding="utf-8").strip())
    assert rec["mode"] == "live"
    assert rec["verdicts"]
    assert rec["verdicts"][0]["verified_by"] == "verifier"


# --- 4.9 ---
def test_4_9_report_warns_on_per_arm_model_mismatch() -> None:
    now = datetime.now(timezone.utc)
    r1 = build_record_from_run(
        run_id="r1", mode="replay", framework="adk", model_id="model-a", temperature=0.0,
        case_id="c1", repeat=1, objective="o", started_at=now, finished_at=now,
        wall_ms=10, cold_start_ms=1, steps=[], results=[], status="completed",
        model_calls=1, tokens_in=1, tokens_out=1,
    )
    r2 = build_record_from_run(
        run_id="r2", mode="replay", framework="agent_framework", model_id="model-b", temperature=0.0,
        case_id="c1", repeat=1, objective="o", started_at=now, finished_at=now,
        wall_ms=10, cold_start_ms=1, steps=[], results=[], status="completed",
        model_calls=1, tokens_in=1, tokens_out=1,
    )
    md = generate_markdown_report([r1, r2])
    assert "MODEL MISMATCH" in md.upper(), f"Report failed to warn on per-arm model mismatch:\n{md}"


# --- 4.10 ---
def test_4_10_bench_record_allows_none_for_unmeasured_tokens_and_model_calls() -> None:
    now = datetime.now(timezone.utc)
    rec = build_record_from_run(
        run_id="r1", mode="replay", framework="adk", model_id="m", temperature=0.0,
        case_id="c1", repeat=1, objective="o", started_at=now, finished_at=now,
        wall_ms=10, cold_start_ms=None, steps=[], results=[], status="failed",
        model_calls=None, tokens_in=None, tokens_out=None,
    )
    assert rec.tokens_in is None
    assert rec.tokens_out is None
    assert rec.model_calls is None


# --- 4.11 ---
def test_4_11_shared_gating_module_used_by_both_surfaces() -> None:
    from backend.tools import gating  # noqa: F401
    import backend.tools.surface as surf_mod
    import backend.bench.replay as replay_mod

    assert "from backend.tools.gating import" in inspect.getsource(surf_mod)
    assert "from backend.tools.gating import" in inspect.getsource(replay_mod)


# --- 4.12 ---
@pytest.mark.asyncio
async def test_4_12_replay_extract_marks_requested_fields_unmatched() -> None:
    rec = {
        "url": "http://replay.local/test_page.html",
        "snapshots": {
            "initial": {
                "url": "http://replay.local/test_page.html",
                "title": "Demo",
                "snapshot_hash": "abc",
                "element_count": 0,
                "elements": [],
                "formatted": "",
            }
        },
    }
    surf = ReplayToolSurface(rec, approval_gate=UnconfiguredApprovalGate())
    res = await surf.extract({"type": "object", "properties": {"title": {"type": "string"}, "author": {"type": "string"}}})
    assert "author" in res.unmatched_fields
    assert res.data.get("author") is None


# --- 4.13 ---
@pytest.mark.asyncio
async def test_4_13_replay_screenshot_never_returns_fake_1x1_png() -> None:
    rec = {
        "url": "http://replay.local/test_page.html",
        "snapshots": {
            "initial": {
                "url": "http://replay.local/test_page.html",
                "title": "Demo",
                "snapshot_hash": "abc",
                "element_count": 0,
                "elements": [],
                "formatted": "",
            }
        },
    }
    surf = ReplayToolSurface(rec, approval_gate=UnconfiguredApprovalGate())
    with pytest.raises(ToolError):
        await surf.screenshot()


# --- 4.15 ---
def test_4_15_recordings_use_fixed_replay_origin_not_ephemeral_port() -> None:
    rec_files = list((ROOT / "bench" / "recordings").glob("*.json"))
    assert rec_files, "No recording files found"
    for p in rec_files:
        data = json.loads(p.read_text(encoding="utf-8"))
        assert data["url"].startswith("http://replay.local"), f"{p.name} has ephemeral origin: {data['url']}"


# --- 4.16 ---
def test_4_16_records_jsonl_is_gitignored_and_example_exists() -> None:
    gi = (ROOT / ".gitignore").read_text(encoding="utf-8")
    assert "bench/records.jsonl" in gi
    assert (ROOT / "bench" / "records.example.jsonl").exists()
