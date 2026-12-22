"""Explicit persistence models matching migrations/0001_initial_schema.sql."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, Field

FrameworkName = Literal["fake", "baseline", "adk", "agent_framework"]
RunStatus = Literal[
    "pending",
    "running",
    "awaiting_approval",
    "completed",
    "stopped",
    "failed",
    "budget_exhausted",
    "timeout",
]
StepOutcome = Literal["ok", "error", "pending_approval", "rejected", "approved"]
AccountStatus = Literal[
    "connected",
    "expiring_soon",
    "needs_reconnect",
    "not_connected",
    "expired",
    "disconnected",
    "error",
]
ApprovalDecision = Literal["approved", "rejected", "expired"]
ResultVerdict = Literal["removed", "still_visible", "unknown", "unverified", "rejected", "failed"]


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def new_id() -> str:
    return str(uuid4())


class AccountRecord(BaseModel):
    """Public view of an account (encrypted_session_state is never exposed over API)."""

    id: str = Field(default_factory=new_id)
    platform: str
    label: str
    handle: str | None = None
    expiry: datetime | None = None
    status: AccountStatus = "not_connected"
    daily_action_count: int = 0
    daily_action_date: str | None = None
    daily_action_limit: int = 30
    last_error: str | None = None
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


class RunRecord(BaseModel):
    id: str = Field(default_factory=new_id)
    framework: FrameworkName
    model_version: str
    objective: str
    account_id: str | None = None
    platform: str | None = None
    step_budget: int = 40
    temperature: float = 0.0
    sdk_response_id: str | None = None
    sdk_session_id: str | None = None
    started_at: datetime = Field(default_factory=utc_now)
    finished_at: datetime | None = None
    status: RunStatus = "pending"
    totals: dict[str, Any] = Field(default_factory=dict)
    error_message: str | None = None


class RunStepRecord(BaseModel):
    id: str = Field(default_factory=new_id)
    run_id: str
    step_index: int = Field(..., ge=1)
    tool: str
    args: dict[str, Any] = Field(default_factory=dict)
    ref_or_url: str | None = None
    latency_ms: int = 0
    outcome: StepOutcome
    detail: dict[str, Any] = Field(default_factory=dict)
    tokens_in: int = 0
    tokens_out: int = 0
    created_at: datetime = Field(default_factory=utc_now)


class ApprovalRecord(BaseModel):
    id: str = Field(default_factory=new_id)
    run_id: str
    account_id: str | None = None
    action: str = "remove"
    targets: list[dict[str, Any]]
    minted_at: datetime = Field(default_factory=utc_now)
    expires_at: datetime
    consumed_at: datetime | None = None
    decision: ApprovalDecision | None = None


class ResultRecord(BaseModel):
    id: str = Field(default_factory=new_id)
    run_id: str
    approval_id: str | None = None
    target_url: str
    platform: str
    verdict: ResultVerdict
    evidence: str | None = None
    verified_by: Literal["verifier", "approval_gate", "replay"] = "verifier"
    verified_at: datetime = Field(default_factory=utc_now)
