"""Regression tests for the three live-X findings on main."""

from __future__ import annotations

import asyncio

import pytest

from backend.accounts.service import _account_view_for_platform
from backend.agents.approval_gate import LiveApprovalGate
from backend.agents.events import RunEventBus
from backend.agents.verifier import _is_non_item_profile_url, verify_targets
from backend.db.models import AccountRecord, RunRecord
from backend.db.repository import MemoryRunRepository
from backend.tools.models import RemovalTarget


def test_profile_urls_are_classified_unknown_not_still_visible() -> None:
    assert _is_non_item_profile_url("https://x.com/suizues", None) is True
    assert _is_non_item_profile_url("https://x.com/suizues/with_replies", None) is True
    assert _is_non_item_profile_url("https://x.com/suizues/status/1234567890", None) is False
    assert _is_non_item_profile_url("https://instagram.com/someone", None) is True
    assert _is_non_item_profile_url("https://instagram.com/p/AbC123/", None) is False
    assert _is_non_item_profile_url("https://reddit.com/user/someone", None) is True
    assert _is_non_item_profile_url("https://reddit.com/r/test/comments/abc/title/", None) is False
    assert _is_non_item_profile_url("https://example.invalid/item", "https://example.invalid/item") is True


@pytest.mark.asyncio
async def test_verifier_returns_unknown_for_x_profile_url() -> None:
    repo = MemoryRunRepository()
    run = repo.create_run(RunRecord(framework="adk", model_version="test", objective="x-profile"))
    res = await verify_targets(
        session=None,  # type: ignore[arg-type]
        repo=repo,
        run_id=run.id,
        targets=[{"url": "https://x.com/suizues", "platform": "x"}],
    )
    assert res[0].verdict == "unknown"
    assert "profile" in (res[0].evidence or "").lower()


@pytest.mark.asyncio
async def test_daily_action_slot_is_not_released_after_acted_non_removed_verdict() -> None:
    repo = MemoryRunRepository()
    acc = repo.upsert_account(
        AccountRecord(platform="x", label="X", handle="@suizues", status="connected", daily_action_limit=30)
    )
    run = repo.create_run(
        RunRecord(framework="adk", model_version="test", objective="slot", account_id=acc.id, platform="x")
    )
    gate = LiveApprovalGate(run_id=run.id, repo=repo, event_bus=RunEventBus(), account_id=acc.id)
    url = "https://x.com/suizues/status/1"

    task = asyncio.create_task(
        gate.request_removal([RemovalTarget(url=url, platform="x", description="post")])
    )
    for _ in range(40):
        pending = [a for a in repo.list_approvals(run.id) if a.decision is None]
        if pending:
            await gate.resolve(pending[0].id, "approved")
            break
        await asyncio.sleep(0.02)
    await task

    assert repo.get_account_by_id(acc.id).daily_action_count == 1  # type: ignore[union-attr]

    # Mark confirm click acted, then record non-removed ('unknown') verdict: slot MUST stay at 1.
    gate.arm_approved_url(url)
    gate.mark_url_acted(url)
    gate.record_verification(url, verdict="unknown", evidence="profile URL cannot prove absence")
    assert repo.get_account_by_id(acc.id).daily_action_count == 1  # type: ignore[union-attr]
    assert not gate.is_url_approved(url)


def test_account_view_never_falls_back_to_platform_label_as_handle() -> None:
    rec = AccountRecord(platform="x", label="X", handle=None, status="connected")
    view = _account_view_for_platform("x", rec, has_ciphertext=True, decrypt_failed=False)
    assert view["handle"] is None

    rec_with_handle = AccountRecord(platform="x", label="X", handle="@suizues", status="connected")
    view2 = _account_view_for_platform("x", rec_with_handle, has_ciphertext=True, decrypt_failed=False)
    assert view2["handle"] == "@suizues"
