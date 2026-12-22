"""Report generator reading ONLY from bench/records.jsonl, grouped strictly by mode.

Usage:
    python -m backend.bench.report
"""

from __future__ import annotations

import json
import math
from collections import Counter, defaultdict
from pathlib import Path

from backend.bench.record import (
    DEFAULT_RECORDS_PATH,
    BenchRecord,
    count_wasted_calls,
    load_records,
)


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, math.ceil((pct / 100.0) * len(ordered)) - 1))
    return float(ordered[idx])


def _median(values: list[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2 == 1:
        return float(ordered[mid])
    return (ordered[mid - 1] + ordered[mid]) / 2.0


def generate_markdown_report(records: list[BenchRecord]) -> str:
    if not records:
        return "No benchmark records found in bench/records.jsonl."

    by_mode: dict[str, list[BenchRecord]] = defaultdict(list)
    for rec in records:
        by_mode[rec.mode].append(rec)

    sections: list[str] = ["# Terminator v2 — Comparison Report", ""]
    models_seen = sorted({r.model_id for r in records if r.framework != "baseline"})
    sections.append(
        f"> All LLM arms ran the same model (`{', '.join(models_seen) or 'none'}`) at `temperature=0.0`, "
        "comparing orchestration on a constant model (not models against each other)."
    )
    sections.append("")

    for mode in ("replay", "live"):
        mode_rows = by_mode.get(mode, [])
        if not mode_rows:
            continue
        sections.append(f"## Mode: `{mode}` (n={len(mode_rows)} runs)")
        sections.append("")
        if mode == "live":
            sections.append(
                "> **Live mode note**: decision metrics only. Latency, cold start, and spread are "
                "**omitted** because live network/site variance invalidates cross-framework timing."
            )
            sections.append("")

        by_arm: dict[str, list[BenchRecord]] = defaultdict(list)
        for r in mode_rows:
            by_arm[r.framework].append(r)

        if mode == "replay":
            sections.append(
                "| Arm | Runs | Completion (per-repeat) | Steps med/p95 | Tool calls | Wasted | Tokens in/out | Wall ms | Latency p50/p95 ms | Cold start med ms | Verdicts | Failures |"
            )
            sections.append("| --- | ---: | --- | --- | ---: | ---: | --- | ---: | --- | ---: | --- | --- |")
        else:
            sections.append(
                "| Arm | Runs | Completion | Steps med | Tool calls | Wasted | Tokens in/out | Verdicts | Failures |"
            )
            sections.append("| --- | ---: | --- | ---: | ---: | ---: | --- | --- | --- |")

        for arm in ("baseline", "adk", "agent_framework"):
            rows = by_arm.get(arm, [])
            if not rows:
                continue
            successes = [1 if r.failure_mode == "success" else 0 for r in rows]
            rate = f"{sum(successes)}/{len(rows)} ({100.0 * sum(successes) / len(rows):.0f}%)"
            by_repeat: dict[int, list[int]] = defaultdict(list)
            for r in rows:
                by_repeat[r.repeat].append(1 if r.failure_mode == "success" else 0)
            rep_str = ", ".join(
                f"r{k}:{sum(v)}/{len(v)}" for k, v in sorted(by_repeat.items())
            )
            steps_list = [float(len(r.tool_calls)) for r in rows]
            total_calls = sum(len(r.tool_calls) for r in rows)
            wasted = sum(count_wasted_calls(r.tool_calls) for r in rows)
            tin = sum(r.tokens_in for r in rows)
            tout = sum(r.tokens_out for r in rows)
            verdicts = Counter(v.verdict for r in rows for v in r.verdicts)
            verdict_str = ", ".join(f"{k}:{v}" for k, v in sorted(verdicts.items())) or "—"
            failures = Counter(r.failure_mode for r in rows)
            fail_str = ", ".join(f"{k}:{v}" for k, v in sorted(failures.items()))

            if mode == "replay":
                wall_sum = sum(r.wall_ms for r in rows)
                latencies = [float(tc.latency_ms) for r in rows for tc in r.tool_calls]
                cold = [float(r.cold_start_ms) for r in rows]
                sections.append(
                    f"| `{arm}` | {len(rows)} | {rate} [{rep_str}] | "
                    f"{_median(steps_list):.1f}/{_percentile(steps_list, 95):.1f} | "
                    f"{total_calls} | {wasted} | {tin}/{tout} | {wall_sum} | "
                    f"{_median(latencies):.0f}/{_percentile(latencies, 95):.0f} | "
                    f"{_median(cold):.0f} | {verdict_str} | {fail_str} |"
                )
            else:
                sections.append(
                    f"| `{arm}` | {len(rows)} | {rate} (n=1 pass/case) | "
                    f"{_median(steps_list):.1f} | {total_calls} | {wasted} | {tin}/{tout} | "
                    f"{verdict_str} | {fail_str} |"
                )

        sections.append("")

    return "\n".join(sections)


def main() -> None:
    records = load_records(DEFAULT_RECORDS_PATH)
    print(generate_markdown_report(records))
    print("\n## Raw Rows (JSONL count:", len(records), ")")
    for r in records:
        print(json.dumps(r.model_dump(mode="json")))


if __name__ == "__main__":
    main()
