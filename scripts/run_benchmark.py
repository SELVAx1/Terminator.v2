"""Sequential three-arm benchmark runner & snapshot recorder (Items 3-7).

Usage:
    # 1. Record real observe snapshots + screenshots from fixtures/test_page.html (once):
    python scripts/run_benchmark.py --record

    # 2. Run replay benchmark across baseline, adk, agent_framework (sequential, 3 repeats):
    python scripts/run_benchmark.py --mode replay --repeats 3

    # 3. Run live benchmark against the real local fixture browser:
    python scripts/run_benchmark.py --mode live --repeats 1

    # 4. Print Markdown comparison table + raw rows:
    python -m backend.bench.report
"""

from __future__ import annotations

import argparse
import asyncio
import functools
import http.server
import json
import sys
import threading
import time
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
load_dotenv(Path(__file__).resolve().parent.parent / ".env", override=False)

from backend.agents.adk_agent import AdkAgentRunner
from backend.agents.agent_framework_agent import AgentFrameworkRunner
from backend.agents.approval_gate import LiveApprovalGate
from backend.agents.base import AgentRunner
from backend.agents.baseline_agent import DeterministicBaselineAgent
from backend.agents.events import RunEventBus
from backend.agents.instrumented_tools import InstrumentedToolSurface, StepBudgetExceededError
from backend.agents.verifier import verify_targets
from backend.bench.record import (
    DEFAULT_RECORDS_PATH,
    append_record,
    build_record_from_run,
    load_records,
)
from backend.bench.replay import REPLAY_ORIGIN, ReplayToolSurface, load_recording, save_recording
from backend.db.models import ResultRecord, RunRecord, utc_now
from backend.db.repository import MemoryRunRepository
from backend.tools.browser import BrowserSession, DEFAULT_BROWSER_CONFIG
from backend.tools.surface import UniversalToolSurface

ROOT_DIR = Path(__file__).resolve().parent.parent
FIXTURES_DIR = ROOT_DIR / "fixtures"
CASES_PATH = ROOT_DIR / "bench" / "cases.jsonl"


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        return


def _load_cases() -> list[dict[str, Any]]:
    cases = []
    for line in CASES_PATH.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            cases.append(json.loads(line))
    return cases


def _normalize_origin(obj: Any, source_origin: str, target_origin: str = REPLAY_ORIGIN) -> Any:
    """Wave 4 (4.15): replace ephemeral capture origin with fixed replay origin recursively."""
    if isinstance(obj, str):
        return obj.replace(source_origin, target_origin)
    if isinstance(obj, list):
        return [_normalize_origin(x, source_origin, target_origin) for x in obj]
    if isinstance(obj, dict):
        return {k: _normalize_origin(v, source_origin, target_origin) for k, v in obj.items()}
    return obj


async def record_all_cases() -> None:
    """Record genuine observe() snapshots + screenshots from fixtures/test_page.html."""
    handler = functools.partial(_QuietHandler, directory=str(FIXTURES_DIR))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    ephemeral_origin = f"http://127.0.0.1:{server.server_address[1]}"
    fixture_url = f"{ephemeral_origin}/test_page.html"

    try:
        cases = _load_cases()
        for case in cases:
            case_id = case["case_id"]
            injected = case.get("injected_failure", "none")
            expected_verdict = case.get("expected_verdict")
            snapshots: dict[str, Any] = {}
            screenshots: dict[str, dict[str, Any]] = {}
            async with BrowserSession(headless=True, config=DEFAULT_BROWSER_CONFIG) as session:
                repo = MemoryRunRepository()
                run = repo.create_run(RunRecord(framework="baseline", model_version="recorder", objective=case_id))
                gate = LiveApprovalGate(run_id=run.id, repo=repo, event_bus=RunEventBus())
                tools = UniversalToolSurface(session, approval_gate=gate)
                await tools.goto(fixture_url)

                async def _capture(state_name: str) -> None:
                    obs = await tools.observe()
                    snapshots[state_name] = _normalize_origin(
                        obs.model_dump(mode="json"), ephemeral_origin
                    )
                    shot = await tools.screenshot()
                    screenshots[state_name] = {
                        "mime_type": shot.mime_type,
                        "width": shot.width,
                        "height": shot.height,
                        "data_base64": shot.data_base64,
                    }

                await _capture("initial")

                if injected == "partial_grid_unknown":
                    await session.page.evaluate(
                        "() => { const d = document.createElement('div'); d.setAttribute('data-post-count', '5'); d.textContent = '5 posts'; document.body.prepend(d); }"
                    )
                    await _capture("initial")
                    snapshots["deleted"] = snapshots["initial"]
                    screenshots["deleted"] = screenshots["initial"]
                else:
                    # Capture menu_open, confirm_open, and deleted snapshots using real clicks.
                    initial_obs = await tools.observe()
                    alpha_post_url = "https://example.invalid/posts/p1"
                    gate._approved_urls.add(alpha_post_url)
                    gate._approved_items.add((alpha_post_url, None))
                    gate._url_states[alpha_post_url] = "unarmed"

                    opt_btn = next(e for e in initial_obs.elements if e.role == "button" and e.name == "Post Alpha options")
                    await tools.click(opt_btn.ref)
                    await _capture("menu_open")

                    menu_obs = await tools.observe()
                    menu_del = next(e for e in menu_obs.elements if e.role == "menuitem" and e.name == "Delete")
                    await tools.click(menu_del.ref)
                    await _capture("confirm_open")

                    confirm_obs = await tools.observe()
                    dlg_del = next(e for e in confirm_obs.elements if e.role == "button" and e.name == "Delete")
                    await tools.click(dlg_del.ref)
                    await _capture("deleted")

            expected_verdicts: dict[str, dict[str, str]] = {}
            if expected_verdict:
                expected_verdicts["default"] = {
                    "verdict": str(expected_verdict["verdict"]),
                    "evidence": str(expected_verdict["evidence"]),
                }

            normalized_url = f"{REPLAY_ORIGIN}/test_page.html"
            out_path = save_recording(
                case_id,
                {
                    "case_id": case_id,
                    "url": normalized_url,
                    "injected_failure": injected,
                    "expected_verdicts": expected_verdicts,
                    "snapshots": snapshots,
                    "screenshots": screenshots,
                },
            )
            print(f"Recorded {case_id} -> {out_path} ({len(snapshots)} snapshots, {len(screenshots)} screenshots)")
    finally:
        server.shutdown()
        server.server_close()


async def _auto_decide_gate(
    gate: LiveApprovalGate,
    repo: MemoryRunRepository,
    run_id: str,
    decision: str,
    stop_event: asyncio.Event,
) -> None:
    """Answers the approval card deterministically for scripted benchmark cases."""
    answered: set[str] = set()
    while not stop_event.is_set():
        for appr in repo.list_approvals(run_id):
            if appr.id not in answered and appr.decision is None:
                answered.add(appr.id)
                try:
                    await gate.resolve(appr.id, decision)  # type: ignore[arg-type]
                except Exception:
                    pass
        await asyncio.sleep(0.05)


def _make_arm(name: str, default_url: str) -> AgentRunner:
    if name == "baseline":
        return DeterministicBaselineAgent(default_url=default_url)
    if name == "adk":
        return AdkAgentRunner()
    if name == "agent_framework":
        return AgentFrameworkRunner()
    raise ValueError(f"Unknown arm: {name}")


async def run_single_replay(
    arm_name: str,
    case: dict[str, Any],
    repeat: int,
    step_budget: int,
    records_path: Path,
) -> None:
    case_id = case["case_id"]
    injected = case.get("injected_failure", "none")
    expected = case.get("expected_outcome")
    decision = case.get("approval_decision", "approved")
    recording = load_recording(case_id)
    rec_url = str(recording["url"])
    objective = case["objective"].format(url=rec_url)

    t0 = time.perf_counter()
    started_at = utc_now()
    repo = MemoryRunRepository()
    bus = RunEventBus()
    agent = _make_arm(arm_name, rec_url)
    run = repo.create_run(
        RunRecord(
            framework=arm_name,  # type: ignore[arg-type]
            model_version=agent.model_version,
            objective=objective,
            step_budget=step_budget,
            temperature=0.0,
            status="running",
        )
    )
    gate = LiveApprovalGate(run_id=run.id, repo=repo, event_bus=bus)
    replay_surface = ReplayToolSurface(recording, approval_gate=gate, injected_failure=injected)
    instrumented = InstrumentedToolSurface(
        replay_surface,  # type: ignore[arg-type]
        run_id=run.id,
        repo=repo,
        event_bus=bus,
        step_budget=step_budget,
    )

    stop_event = asyncio.Event()
    decider = asyncio.create_task(_auto_decide_gate(gate, repo, run.id, decision, stop_event))

    async def noop_emit(_msg: str) -> None:
        return None

    status = "completed"
    # Wave 4 (4.10): unmeasured on failure stays None, never 0.
    tokens_in: int | None = None
    tokens_out: int | None = None
    model_calls: int | None = None
    sdk_response_id = None
    sdk_session_id = None

    try:
        res = await asyncio.wait_for(
            agent.run(objective=objective, tools=instrumented, emit_message=noop_emit),
            timeout=90.0,
        )
        tokens_in = res.tokens_in
        tokens_out = res.tokens_out
        model_calls = res.model_calls
        sdk_response_id = res.sdk_response_id
        sdk_session_id = res.sdk_session_id
    except StepBudgetExceededError:
        status = "budget_exhausted"
    except asyncio.TimeoutError:
        status = "timeout"
    except Exception as exc:
        status = "failed"
        print(f"  [ERR] {arm_name} {case_id} r{repeat}: {exc}")
    finally:
        stop_event.set()
        decider.cancel()
        try:
            await decider
        except asyncio.CancelledError:
            pass
        gate.cancel_all()

    # Wave 4 (4.1): drive replay verdicts from recorded expected-state file, verified_by='replay'.
    expected_verdicts: dict[str, dict[str, str]] = dict(recording.get("expected_verdicts") or {})
    for appr in repo.list_approvals(run.id):
        if appr.decision != "approved":
            continue
        for t in appr.targets:
            t_url = str(t["url"])
            spec = expected_verdicts.get(t_url) or expected_verdicts.get("default")
            if spec is None:
                verdict = "unknown"
                evidence = "Replay: no expected verdict recorded for this target."
            elif spec["verdict"] == "removed" and replay_surface.current_state != "deleted":
                verdict = "still_visible"
                evidence = f"Replay: expected deleted state, got state={replay_surface.current_state}."
            else:
                verdict = spec["verdict"]
                evidence = spec["evidence"]
            repo.record_result(
                ResultRecord(
                    run_id=run.id,
                    approval_id=appr.id,
                    target_url=t_url,
                    platform=str(t.get("platform") or "demo"),
                    verdict=verdict,  # type: ignore[arg-type]
                    evidence=evidence,
                    verified_by="replay",
                )
            )
            gate.record_verification(t_url, verdict=verdict, evidence=evidence)

    finished_at = utc_now()
    wall_ms = int((time.perf_counter() - t0) * 1000)
    steps = repo.list_steps(run.id)
    results = repo.list_results(run.id)
    # Wave 4 (4.8): first completed tool-call latency (or None), never MemoryRunRepository init time.
    cold_start_ms = steps[0].latency_ms if steps else None

    record = build_record_from_run(
        run_id=run.id,
        mode="replay",
        framework=arm_name,
        model_id=agent.model_version,
        temperature=0.0,
        case_id=case_id,
        repeat=repeat,
        objective=objective,
        started_at=started_at,
        finished_at=finished_at,
        wall_ms=wall_ms,
        cold_start_ms=cold_start_ms,
        steps=steps,
        results=results,
        status=status,
        model_calls=model_calls,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        sdk_response_id=sdk_response_id,
        sdk_session_id=sdk_session_id,
        expected_outcome=expected,
        injected_failure=injected,
    )
    append_record(record, records_path)
    print(
        f"  [{arm_name}] {case_id} r{repeat}: mode=replay failure_mode={record.failure_mode} "
        f"steps={len(steps)} tok={tokens_in}/{tokens_out} wall={wall_ms}ms"
    )


async def run_single_live(
    arm_name: str,
    case: dict[str, Any],
    repeat: int,
    step_budget: int,
    records_path: Path,
) -> None:
    """Wave 4 (4.14): execute a single live run against the local fixture server."""
    handler = functools.partial(_QuietHandler, directory=str(FIXTURES_DIR))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    fixture_url = f"http://127.0.0.1:{server.server_address[1]}/test_page.html"

    case_id = case["case_id"]
    injected = case.get("injected_failure", "none")
    expected = case.get("expected_outcome")
    decision = case.get("approval_decision", "approved")
    objective = case["objective"].format(url=fixture_url)

    t0 = time.perf_counter()
    started_at = utc_now()
    repo = MemoryRunRepository()
    bus = RunEventBus()
    agent = _make_arm(arm_name, fixture_url)
    run = repo.create_run(
        RunRecord(
            framework=arm_name,  # type: ignore[arg-type]
            model_version=agent.model_version,
            objective=objective,
            step_budget=step_budget,
            temperature=0.0,
            status="running",
        )
    )
    gate = LiveApprovalGate(run_id=run.id, repo=repo, event_bus=bus)
    stop_event = asyncio.Event()
    decider = asyncio.create_task(_auto_decide_gate(gate, repo, run.id, decision, stop_event))

    async def noop_emit(_msg: str) -> None:
        return None

    status = "completed"
    tokens_in: int | None = None
    tokens_out: int | None = None
    model_calls: int | None = None
    sdk_response_id = None
    sdk_session_id = None

    try:
        async with BrowserSession(headless=True, config=DEFAULT_BROWSER_CONFIG) as session:
            surface = UniversalToolSurface(session, approval_gate=gate)
            instrumented = InstrumentedToolSurface(
                surface,
                run_id=run.id,
                repo=repo,
                event_bus=bus,
                step_budget=step_budget,
            )
            try:
                res = await asyncio.wait_for(
                    agent.run(objective=objective, tools=instrumented, emit_message=noop_emit),
                    timeout=90.0,
                )
                tokens_in = res.tokens_in
                tokens_out = res.tokens_out
                model_calls = res.model_calls
                sdk_response_id = res.sdk_response_id
                sdk_session_id = res.sdk_session_id
            except StepBudgetExceededError:
                status = "budget_exhausted"
            except asyncio.TimeoutError:
                status = "timeout"
            except Exception as exc:
                status = "failed"
                print(f"  [ERR] {arm_name} {case_id} r{repeat}: {exc}")
            finally:
                approved_targets = [
                    {**t, "approval_id": appr.id}
                    for appr in repo.list_approvals(run.id)
                    if appr.decision == "approved"
                    for t in appr.targets
                ]
                if approved_targets:
                    await verify_targets(
                        run_id=run.id,
                        session=session,
                        repo=repo,
                        targets=approved_targets,
                        gate=gate,
                    )
    finally:
        stop_event.set()
        decider.cancel()
        try:
            await decider
        except asyncio.CancelledError:
            pass
        gate.cancel_all()
        server.shutdown()
        server.server_close()

    finished_at = utc_now()
    wall_ms = int((time.perf_counter() - t0) * 1000)
    steps = repo.list_steps(run.id)
    results = repo.list_results(run.id)
    cold_start_ms = steps[0].latency_ms if steps else None

    record = build_record_from_run(
        run_id=run.id,
        mode="live",
        framework=arm_name,
        model_id=agent.model_version,
        temperature=0.0,
        case_id=case_id,
        repeat=repeat,
        objective=objective,
        started_at=started_at,
        finished_at=finished_at,
        wall_ms=wall_ms,
        cold_start_ms=cold_start_ms,
        steps=steps,
        results=results,
        status=status,
        model_calls=model_calls,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        sdk_response_id=sdk_response_id,
        sdk_session_id=sdk_session_id,
        expected_outcome=expected,
        injected_failure=injected,
    )
    append_record(record, records_path)
    print(
        f"  [{arm_name}] {case_id} r{repeat}: mode=live failure_mode={record.failure_mode} "
        f"steps={len(steps)} tok={tokens_in}/{tokens_out}"
    )


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--record", action="store_true", help="Record observe snapshots from fixtures.")
    parser.add_argument("--mode", choices=["replay", "live"], default="replay")
    parser.add_argument("--arms", nargs="+", default=["baseline", "adk", "agent_framework"])
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--step-budget", type=int, default=20)
    parser.add_argument("--records-path", type=Path, default=DEFAULT_RECORDS_PATH)
    parser.add_argument("--reset", action="store_true", help="Clear existing records before running.")
    args = parser.parse_args()

    if args.record:
        await record_all_cases()
        return

    if args.reset and args.records_path.exists():
        args.records_path.unlink()

    existing = load_records(args.records_path)
    done_keys = {(r.mode, r.framework, r.case_id, r.repeat) for r in existing}
    cases = _load_cases()

    # Strictly sequential, NEVER parallel, fixed case order.
    for arm in args.arms:
        print(f"\n=== ARM: {arm} ({args.mode}) ===")
        for case in cases:
            for rep in range(1, args.repeats + 1):
                key = (args.mode, arm, case["case_id"], rep)
                if key in done_keys:
                    print(f"  [{arm}] {case['case_id']} r{rep}: already recorded (idempotent skip)")
                    continue
                if args.mode == "live":
                    await run_single_live(arm, case, rep, args.step_budget, args.records_path)
                else:
                    await run_single_replay(arm, case, rep, args.step_budget, args.records_path)


if __name__ == "__main__":
    asyncio.run(main())
