"""Regression tests for Instagram resume approval re-hydration, shortcode URL matching,
'insta' detection, and deduplicated post-loop verification results.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta

import httpx
import pytest
from cryptography.fernet import Fernet

from backend.agents import approval_gate as gate_mod
from backend.agents.approval_gate import LiveApprovalGate
from backend.agents.base import AgentRunner, AgentRunResult, EmitMessageFn
from backend.agents.events import RunEventBus
from backend.agents.instrumented_tools import InstrumentedToolSurface
from backend.api import app as app_module
from backend.api.app import _detect_platform_from_objective, create_app
from backend.db.crypto import encrypt_session_state
from backend.db.models import AccountRecord, ApprovalRecord, ResultRecord, RunRecord, utc_now
from backend.db.repository import MemoryRunRepository
from backend.tools.gate import ApprovalGateError
from backend.tools.gating import canonicalize_item_url
from backend.tools.models import RemovalTarget


def test_canonicalize_ig_urls_and_preserve_distinct_posts() -> None:
    u_user = "https://www.instagram.com/inzone582026/p/DhSdBMoOPfB/"
    u_short = "https://www.instagram.com/p/DhSdBMoOPfB/"
    u_apex = "https://instagram.com/p/DhSdBMoOPfB"
    u_other = "https://www.instagram.com/inzone582026/p/DhSc9xfOyRd/"
    u_profile = "https://www.instagram.com/inzone582026/"

    assert canonicalize_item_url(u_user) == canonicalize_item_url(u_short) == canonicalize_item_url(u_apex)
    assert canonicalize_item_url(u_user) != canonicalize_item_url(u_other)
    assert canonicalize_item_url(u_user) != canonicalize_item_url(u_profile)
    assert canonicalize_item_url("https://www.instagram.com/inzone582026/reel/AbC_123/") == (
        "https://www.instagram.com/reel/AbC_123"
    )
    assert canonicalize_item_url("https://example.invalid/item?id=5#frag") == (
        "https://example.invalid/item?id=5"
    )


def test_detect_platform_matches_insta_shorthand() -> None:
    assert _detect_platform_from_objective("insta") == "instagram"
    assert _detect_platform_from_objective("in insta") == "instagram"
    assert _detect_platform_from_objective("on insta") == "instagram"
    assert _detect_platform_from_objective("instant") is None
    assert _detect_platform_from_objective("install") is None


@pytest.mark.asyncio
async def test_gate_accepts_canonical_ig_shortcode_url_and_blocks_other_post() -> None:
    repo = MemoryRunRepository()
    run = repo.create_run(RunRecord(framework="adk", model_version="test", objective="ig-url"))
    gate = LiveApprovalGate(run_id=run.id, repo=repo, event_bus=RunEventBus())

    approved_url = "https://www.instagram.com/inzone582026/p/DhSdBMoOPfB/"
    short_url = "https://www.instagram.com/p/DhSdBMoOPfB/"
    other_url = "https://www.instagram.com/p/DhSc9xfOyRd/"

    task = asyncio.create_task(
        gate.request_removal([RemovalTarget(url=approved_url, platform="instagram", description="post 1")])
    )
    for _ in range(40):
        pending = repo.list_approvals(run.id)
        if pending:
            await gate.resolve(pending[0].id, "approved")
            break
        await asyncio.sleep(0.02)
    await task

    assert gate.is_url_approved(approved_url) is True
    assert gate.is_url_approved(short_url) is True
    assert gate.is_url_approved(other_url) is False

    # Arming on shortcode URL and confirming on username URL shares the same state machine.
    gate.arm_approved_url(short_url)
    assert gate.approval_state(approved_url) == "armed"
    gate.mark_url_acted(approved_url)
    assert gate.approval_state(short_url) == "acted"

    # Refuses duplicate approval via the shortcode alias while still active.
    with pytest.raises(ApprovalGateError, match="already in active approval scope"):
        await gate.request_removal([RemovalTarget(url=short_url, platform="instagram", description="dup")])

    # Verification via shortcode URL consumes the approved username URL.
    gate.record_verification(short_url, verdict="removed", evidence="gone")
    assert gate.is_url_consumed(approved_url) is True
    assert gate.is_url_approved(short_url) is False


@pytest.mark.asyncio
async def test_continue_run_rehydrates_unremoved_approved_targets_without_extra_approval_or_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TERMINATOR_ENCRYPTION_KEY", Fernet.generate_key().decode("ascii"))
    repo = MemoryRunRepository()
    ig_ct = encrypt_session_state(
        {"cookies": [{"name": "sessionid", "value": "sid", "domain": ".instagram.com", "path": "/"}], "origins": []}
    )
    ig_acc = repo.upsert_account(
        AccountRecord(
            platform="instagram",
            label="Instagram",
            status="connected",
            daily_action_count=2,
            daily_action_date=utc_now().date().isoformat(),
            expiry=utc_now() + timedelta(days=30),
        ),
        encrypted_session_state=ig_ct,
    )
    post1 = "https://www.instagram.com/inzone582026/p/DhSdBMoOPfB/"
    post2 = "https://www.instagram.com/inzone582026/p/DhSc9xfOyRd/"
    post2_short = "https://www.instagram.com/p/DhSc9xfOyRd/"

    run = repo.create_run(
        RunRecord(
            framework="adk",
            model_version="resume-test",
            objective="delete my posts",
            platform="instagram",
            account_id=ig_acc.id,
            status="failed",
            error_message="429 RESOURCE_EXHAUSTED",
        )
    )
    repo.create_approval(
        ApprovalRecord(
            run_id=run.id,
            account_id=ig_acc.id,
            targets=[
                {"url": post1, "platform": "instagram", "description": "post 1"},
                {"url": post2, "platform": "instagram", "description": "post 2"},
            ],
            expires_at=utc_now() + timedelta(minutes=10),
            decision="approved",
        )
    )
    repo.record_result(
        ResultRecord(
            run_id=run.id,
            target_url=post1,
            platform="instagram",
            verdict="removed",
            evidence="deleted",
        )
    )

    seen_state: dict[str, object] = {}

    class _InspectGateAgent(AgentRunner):
        framework = "adk"
        model_version = "resume-test"

        async def run(
            self, *, objective: str, tools: InstrumentedToolSurface, emit_message: EmitMessageFn
        ) -> AgentRunResult:
            gate = tools._surface._approval_gate  # type: ignore[attr-defined]
            seen_state["prompt"] = objective
            seen_state["post1_approved"] = gate.is_url_approved(post1)
            seen_state["post2_approved"] = gate.is_url_approved(post2)
            seen_state["post2_short_approved"] = gate.is_url_approved(post2_short)
            return AgentRunResult(summary="ok", tokens_in=0, tokens_out=0)

    # Stub post-loop verifier so test doesn't hit real instagram.com.
    async def _noop_verify(**kwargs):
        return []

    monkeypatch.setattr(app_module, "verify_targets", _noop_verify)

    app = create_app(repo=repo, agent_factory={"adk": _InspectGateAgent()})
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        cont = await client.post(f"/api/runs/{run.id}/continue", json={"message": "continue"})
        assert cont.status_code == 200
        for _ in range(160):
            d = (await client.get(f"/api/runs/{run.id}")).json()
            if d["run"]["status"] in ("completed", "failed"):
                break
            await asyncio.sleep(0.05)

    assert d["run"]["status"] == "completed"
    assert seen_state["post1_approved"] is False  # Already verified removed.
    assert seen_state["post2_approved"] is True
    assert seen_state["post2_short_approved"] is True  # Shortcode alias works too.
    assert len(repo.list_approvals(run.id)) == 1  # No duplicate approval minted!
    assert repo.get_account_by_id(ig_acc.id).daily_action_count == 2  # No extra slot charged!
    prompt = str(seen_state["prompt"])
    assert "verified: removed" in prompt
    assert "already APPROVED and ACTIVE" in prompt


@pytest.mark.asyncio
async def test_post_loop_verifier_deduplicates_multiple_approval_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = MemoryRunRepository()
    post2 = "https://www.instagram.com/inzone582026/p/DhSc9xfOyRd/"
    post2_short = "https://www.instagram.com/p/DhSc9xfOyRd/"
    run = repo.create_run(
        RunRecord(framework="adk", model_version="dedup-test", objective="delete", status="failed")
    )
    for url in (post2, post2_short, post2):
        repo.create_approval(
            ApprovalRecord(
                run_id=run.id,
                targets=[{"url": url, "platform": "instagram", "description": "post 2"}],
                expires_at=utc_now() + timedelta(minutes=10),
                decision="approved",
            )
        )

    captured_targets: list[dict] = []

    async def _fake_verify(*, targets, **kwargs):
        captured_targets.extend(targets)
        return []

    monkeypatch.setattr(app_module, "verify_targets", _fake_verify)

    class _Noop(AgentRunner):
        framework = "adk"
        model_version = "dedup-test"

        async def run(
            self, *, objective: str, tools: InstrumentedToolSurface, emit_message: EmitMessageFn
        ) -> AgentRunResult:
            return AgentRunResult(summary="ok", tokens_in=0, tokens_out=0)

    app = create_app(repo=repo, agent_factory={"adk": _Noop()})
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        cont = await client.post(f"/api/runs/{run.id}/continue", json={"message": "continue"})
        assert cont.status_code == 200
        for _ in range(160):
            d = (await client.get(f"/api/runs/{run.id}")).json()
            if d["run"]["status"] in ("completed", "failed"):
                break
            await asyncio.sleep(0.05)

    assert d["run"]["status"] == "completed"
    assert len(captured_targets) == 1
