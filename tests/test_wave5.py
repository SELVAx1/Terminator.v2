"""Wave 5 red-then-green tests (5.1 - 5.7: robustness)."""

from __future__ import annotations

import asyncio
import inspect
from typing import Any

import httpx
import pytest

from backend.agents.base import AgentRunner, AgentRunResult, EmitMessageFn
from backend.agents.events import RunEventBus
from backend.agents.instrumented_tools import InstrumentedToolSurface
from backend.api.app import create_app
from backend.db.models import RunRecord
from backend.db.repository import MemoryRunRepository
from backend.tools.gate import ApprovalGate
from backend.tools.models import RemovalGateResult, RemovalTarget, StaleRefError
from backend.tools.observe import build_observe_snapshot, verify_ref_against_snapshot


# --- 5.1 ---
@pytest.mark.asyncio
async def test_5_1_sse_subscribes_before_checking_terminal_status() -> None:
    """Done event published during the snapshot->subscribe window must not be lost."""
    import backend.api.app as app_mod

    src = inspect.getsource(app_mod.create_app)
    sse_section = src.split("async def generator():", 1)[1].split("return StreamingResponse", 1)[0]
    sub_pos = sse_section.find("subscription(")
    if sub_pos == -1:
        sub_pos = sse_section.find("subscribe(")
    check_pos = sse_section.find("budget_exhausted")
    assert sub_pos != -1, "SSE generator does not subscribe to event bus"
    assert check_pos != -1, "SSE generator does not check terminal status"
    assert sub_pos < check_pos, (
        "SSE generator checks terminal status BEFORE subscribing — a 'done' published in that window is lost!"
    )


# --- 5.2 ---
@pytest.mark.asyncio
async def test_5_2_run_timeout_sets_timeout_status_and_emits_done() -> None:
    class _HangingAgent(AgentRunner):
        framework = "adk"
        model_version = "hang-test"

        async def run(self, *, objective: str, tools: InstrumentedToolSurface, emit_message: EmitMessageFn) -> AgentRunResult:
            await asyncio.sleep(30.0)
            return AgentRunResult(summary="never")

    repo = MemoryRunRepository()
    app = create_app(
        repo=repo,
        agent_factory={"adk": _HangingAgent()},
        run_timeout_seconds=0.15,  # type: ignore[call-arg]
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        created = await client.post("/api/runs", json={"objective": "hang", "framework": "adk"})
        assert created.status_code == 201
        run_id = created.json()["id"]

        final_status = None
        for _ in range(40):
            detail = (await client.get(f"/api/runs/{run_id}")).json()
            st = detail["run"]["status"]
            if st in ("timeout", "failed", "completed", "stopped"):
                final_status = st
                break
            await asyncio.sleep(0.05)

    assert final_status == "timeout", f"Expected timeout status, got {final_status!r}"


# --- 5.3 ---
@pytest.mark.asyncio
async def test_5_3_cancelled_error_handler_shields_writes_and_close() -> None:
    import backend.api.app as app_mod

    src = inspect.getsource(app_mod.create_app)
    cancel_block = src.split("except asyncio.CancelledError:", 1)[1].split("except StepBudgetExceededError", 1)[0]
    assert "asyncio.shield" in cancel_block, (
        "CancelledError handler does not shield DB/SSE finalization against a second cancel!"
    )


# --- 5.4 ---
def test_5_4_unrelated_feed_churn_does_not_raise_stale_ref_error() -> None:
    def _ax(node_id: str, role: str, name: str, child_ids: list[str], backend_id: int, props: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        return {
            "nodeId": node_id,
            "role": {"value": role},
            "name": {"value": name},
            "childIds": child_ids,
            "backendDOMNodeId": backend_id,
            "properties": props or [],
        }

    # Initial tree: target button + unrelated sibling post.
    tree1 = [
        _ax("1", "RootWebArea", "Feed", ["2", "3"], 1),
        _ax("2", "button", "Target action", [], 20),
        _ax("3", "StaticText", "Unrelated counter: 1", [], 30),
    ]
    snap1 = build_observe_snapshot(tree1, url="https://feed.local/", title="Feed")
    target_ref = next(e.ref for e in snap1.result.elements if e.name == "Target action")

    # Mutate ONLY the unrelated sibling (new backend id + text), leaving target intact.
    tree2 = [
        _ax("1", "RootWebArea", "Feed", ["2", "4"], 1),
        _ax("2", "button", "Target action", [], 20),
        _ax("4", "StaticText", "Unrelated counter: 2", [], 99),
    ]
    snap2 = build_observe_snapshot(tree2, url="https://feed.local/", title="Feed")

    # Unrelated churn must NOT raise StaleRefError.
    entry = verify_ref_against_snapshot(target_ref, snap1, snap2)
    assert entry.ref == target_ref
    assert entry.backend_dom_node_id == 20

    # Replacing target's own backend node MUST still raise StaleRefError!
    tree3 = [
        _ax("1", "RootWebArea", "Feed", ["2", "4"], 1),
        _ax("2", "button", "Target action", [], 777),
        _ax("4", "StaticText", "Unrelated counter: 2", [], 99),
    ]
    snap3 = build_observe_snapshot(tree3, url="https://feed.local/", title="Feed")
    with pytest.raises(StaleRefError, match="dom_node_replaced"):
        verify_ref_against_snapshot(target_ref, snap1, snap3)


# --- 5.5 ---
def test_5_5_no_contradicting_consume_at_dispatch_comment() -> None:
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    surface_src = (root / "backend" / "tools" / "surface.py").read_text(encoding="utf-8")
    gate_src = (root / "backend" / "tools" / "gate.py").read_text(encoding="utf-8")
    assert "consume its approval at commit dispatch" not in surface_src
    assert "consume its approval at commit dispatch" not in gate_src


# --- 5.6 ---
def test_5_6_base_mark_url_acted_is_pure_state_transition() -> None:
    class _MinimalApprovedGate(ApprovalGate):
        def __init__(self) -> None:
            self.approved = {"https://example.invalid/posts/p1"}
            self.consume_called = False

        async def request_removal(self, targets: list[RemovalTarget]) -> RemovalGateResult:
            raise NotImplementedError

        def is_url_approved(self, url: str) -> bool:
            return url in self.approved

        def consume_approved_url(self, url: str) -> None:
            self.consume_called = True
            raise AssertionError("mark_url_acted must NOT call consume_approved_url!")

    g = _MinimalApprovedGate()
    g.mark_url_acted("https://example.invalid/posts/p1")
    assert not g.consume_called


# --- 5.7 ---
def test_5_7_instrumented_outcome_fn_has_no_pending_approval_branch() -> None:
    src = inspect.getsource(InstrumentedToolSurface.request_removal)
    assert "pending_approval" not in src, (
        "InstrumentedToolSurface.request_removal outcome_fn still has dead 'pending_approval' branch!"
    )
