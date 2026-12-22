"""Wave 2 red-then-green tests (2.1 - 2.5 from fd94e72 audit)."""

from __future__ import annotations

import asyncio
from datetime import timedelta

import httpx
import pytest

from backend.agents.approval_gate import LiveApprovalGate
from backend.agents.base import AgentRunner, AgentRunResult, EmitMessageFn
from backend.agents.baseline_agent import DeterministicBaselineAgent
from backend.agents.events import RunEventBus
from backend.agents.instrumented_tools import InstrumentedToolSurface
from backend.api.app import create_app
from backend.db.models import AccountRecord, ApprovalRecord, RunRecord, utc_now
from backend.db.repository import MemoryRunRepository
from backend.tools.gate import ApprovalGateError
from backend.tools.models import ActionResult, ElementNode, ObserveResult, RemovalGateResult, RemovalTarget, StaleRefError


class _SimpleProposeAgent(AgentRunner):
    framework = "adk"
    model_version = "wave2-test-v1"

    async def run(self, *, objective: str, tools: InstrumentedToolSurface, emit_message: EmitMessageFn) -> AgentRunResult:
        res = await tools.request_removal(
            [{"url": "https://example.invalid/posts/w2", "platform": "demo", "description": "w2"}]
        )
        return AgentRunResult(summary=res.status)


# --- 2.1 ---
@pytest.mark.asyncio
async def test_2_1_approval_decision_requires_per_run_token() -> None:
    repo = MemoryRunRepository()
    app = create_app(repo=repo, agent_factory={"adk": _SimpleProposeAgent()})
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        created = await client.post("/api/runs", json={"objective": "test 2.1", "framework": "adk"})
        assert created.status_code == 201
        body = created.json()
        run_id = body["id"]
        token = body.get("approval_token")
        assert token, "POST /api/runs did not mint/return per-run approval_token!"

        approval_id = None
        for _ in range(50):
            detail = (await client.get(f"/api/runs/{run_id}")).json()
            if detail["approvals"]:
                approval_id = detail["approvals"][0]["id"]
                break
            await asyncio.sleep(0.05)
        assert approval_id is not None

        # Missing token -> MUST be rejected (403).
        no_tok = await client.post(f"/api/approvals/{approval_id}/decision", json={"decision": "approved"})
        assert no_tok.status_code == 403, f"Expected 403 without token, got {no_tok.status_code}"

        # Wrong token -> MUST be rejected (403).
        bad_tok = await client.post(
            f"/api/approvals/{approval_id}/decision",
            json={"decision": "approved"},
            headers={"X-Run-Approval-Token": "wrong-token"},
        )
        assert bad_tok.status_code == 403

        # Correct token -> succeeds (200).
        ok = await client.post(
            f"/api/approvals/{approval_id}/decision",
            json={"decision": "approved"},
            headers={"X-Run-Approval-Token": token},
        )
        assert ok.status_code == 200
        assert ok.json()["approval"]["decision"] == "approved"


# --- 2.2 ---
@pytest.mark.asyncio
async def test_2_2_granted_count_survives_verification_consumption() -> None:
    repo = MemoryRunRepository()
    run = repo.create_run(RunRecord(framework="adk", model_version="test", objective="2.2"))
    gate = LiveApprovalGate(run_id=run.id, repo=repo, event_bus=RunEventBus())

    task = asyncio.create_task(
        gate.request_removal(
            [RemovalTarget(url="https://example.invalid/posts/p1", platform="x", description="p1")]
        )
    )
    for _ in range(40):
        if repo.list_approvals(run.id):
            break
        await asyncio.sleep(0.02)
    appr = repo.list_approvals(run.id)[0]
    await gate.resolve(appr.id, "approved")
    await task

    # Simulate verification proving removal (empties gate.approved_urls!).
    gate.record_verification("https://example.invalid/posts/p1", verdict="removed", evidence="gone")
    assert len(gate.approved_urls) == 0
    assert getattr(gate, "granted_count", 0) == 1, "Granted count was lost when approved_urls emptied!"


# --- 2.3 ---
@pytest.mark.asyncio
async def test_2_3_concurrent_daily_limit_reservation_is_atomic() -> None:
    repo = MemoryRunRepository()
    today = utc_now().date().isoformat()
    acc = repo.upsert_account(
        AccountRecord(
            platform="x",
            label="@race",
            status="connected",
            daily_action_count=0,
            daily_action_date=today,
            daily_action_limit=1,
        )
    )
    r1 = repo.create_run(RunRecord(framework="adk", model_version="test", objective="race1", account_id=acc.id, platform="x"))
    r2 = repo.create_run(RunRecord(framework="adk", model_version="test", objective="race2", account_id=acc.id, platform="x"))
    g1 = LiveApprovalGate(run_id=r1.id, repo=repo, event_bus=RunEventBus(), account_id=acc.id, ttl_seconds=1)
    g2 = LiveApprovalGate(run_id=r2.id, repo=repo, event_bus=RunEventBus(), account_id=acc.id, ttl_seconds=1)

    t1 = asyncio.create_task(
        g1.request_removal([RemovalTarget(url="https://x.com/u/1", platform="x", description="one")])
    )
    t2 = asyncio.create_task(
        g2.request_removal([RemovalTarget(url="https://x.com/u/2", platform="x", description="two")])
    )
    results = await asyncio.gather(t1, t2, return_exceptions=True)

    # Exactly ONE approval row must be minted; the other MUST fail with ApprovalGateError!
    total_minted = len(repo.list_approvals(r1.id)) + len(repo.list_approvals(r2.id))
    assert total_minted == 1, f"Race condition allowed {total_minted} approvals for limit=1!"
    assert any(isinstance(res, ApprovalGateError) for res in results)


# --- 2.4 ---
@pytest.mark.asyncio
async def test_2_4_timeout_rereads_db_approval_before_marking_expired() -> None:
    repo = MemoryRunRepository()
    run = repo.create_run(RunRecord(framework="adk", model_version="test", objective="2.4"))
    gate = LiveApprovalGate(run_id=run.id, repo=repo, event_bus=RunEventBus(), ttl_seconds=0.15)  # type: ignore[arg-type]

    async def _approve_in_db_only() -> None:
        for _ in range(40):
            apprs = repo.list_approvals(run.id)
            if apprs:
                # Simulate race: DB row consumed as 'approved', future NOT set before wait_for times out!
                repo.consume_approval_atomically(apprs[0].id, "approved")
                return
            await asyncio.sleep(0.01)

    db_task = asyncio.create_task(_approve_in_db_only())
    res = await gate.request_removal(
        [RemovalTarget(url="https://x.com/u/race", platform="x", description="race")]
    )
    await db_task
    assert res.status == "approved", f"Gate returned {res.status!r} despite DB saying approved!"


# --- 2.5 ---
@pytest.mark.asyncio
async def test_2_5_baseline_stale_ref_after_menu_returns_to_approval_instead_of_retrying_silently() -> None:
    class _StaleOnceTools:
        def __init__(self) -> None:
            self.calls: list[str] = []
            self.request_removal_calls = 0
            self.stale_thrown = False

        async def goto(self, url: str) -> ActionResult:
            self.calls.append("goto")
            return ActionResult(ok=True, action="goto", url=url)

        async def observe(self) -> ObserveResult:
            self.calls.append("observe")
            els = [
                ElementNode(index=1, ref="r1", role="article", name=""),
                ElementNode(index=2, ref="r2", role="heading", name="Post Alpha"),
                ElementNode(index=3, ref="r3", role="text", name="Phone 555-0100"),
                ElementNode(index=4, ref="r4", role="button", name="Post Alpha options"),
                ElementNode(index=5, ref="r5", role="menuitem", name="Delete"),
            ]
            return ObserveResult(url="http://x/p", title="t", snapshot_hash="h", element_count=5, elements=els, formatted="")

        async def request_removal(self, targets) -> RemovalGateResult:
            self.request_removal_calls += 1
            self.calls.append("request_removal")
            return RemovalGateResult(
                status="approved",
                approval_id=f"a{self.request_removal_calls}",
                targets=[RemovalTarget.model_validate(t) for t in targets],
                message="ok",
            )

        async def click(self, ref: str) -> ActionResult:
            self.calls.append(f"click:{ref}")
            if ref == "r5" and not self.stale_thrown:
                self.stale_thrown = True
                raise StaleRefError("DOM changed after menu Delete", ref=ref, reasons=["tree_changed"])
            return ActionResult(ok=True, action="click", url="http://x/p")

    agent = DeterministicBaselineAgent(default_url="http://x/p")
    tools = _StaleOnceTools()

    async def noop(_m: str) -> None:
        return None

    with pytest.raises(Exception):
        await agent.run(
            objective="Delete the post mentioning phone 555-0100",
            tools=tools,  # type: ignore[arg-type]
            emit_message=noop,
        )
    # Must NOT have silently clicked Post Alpha options a second time under the first approval!
    assert tools.calls.count("click:r4") == 1, f"Baseline silently retried options button: {tools.calls}"
