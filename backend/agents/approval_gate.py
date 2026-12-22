"""Real persistence-backed, single-use, expiring, suspending approval gate.

This gate sits strictly inside the request_removal() tool wrapper. No agent tool
exists to mint, approve, extend, or reuse an approval.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta

from backend.agents.events import RunEventBus
from backend.db.models import (
    ApprovalDecision,
    ApprovalRecord,
    ResultRecord,
    utc_now,
)
from backend.db.repository import RunRepository
from backend.tools.gate import ApprovalGate, ApprovalGateError, ApprovalTargetState
from backend.tools.models import RemovalGateResult, RemovalTarget


class LiveApprovalGate(ApprovalGate):
    """Mints an approval record, streams an approval card over SSE, and suspends until decided."""

    def __init__(
        self,
        *,
        run_id: str,
        repo: RunRepository,
        event_bus: RunEventBus,
        account_id: str | None = None,
        ttl_seconds: int = 600,
    ) -> None:
        self._run_id = run_id
        self._repo = repo
        self._event_bus = event_bus
        self._account_id = account_id
        self._ttl_seconds = ttl_seconds
        self._waiters: dict[str, asyncio.Future[ApprovalDecision]] = {}
        self._approved_urls: set[str] = set()
        self._consumed_urls: set[str] = set()
        self._url_states: dict[str, ApprovalTargetState] = {}
        self._verification_evidence: dict[str, str] = {}

    @property
    def approved_urls(self) -> frozenset[str]:
        return frozenset(self._approved_urls)

    def is_url_approved(self, url: str) -> bool:
        """True while the approval for `url` has NOT yet been consumed by verified removal."""
        return url in self._approved_urls and url not in self._consumed_urls

    def is_url_consumed(self, url: str) -> bool:
        """True ONLY after record_verification(..., verdict='removed') spent the approval."""
        return url in self._consumed_urls

    def approval_state(self, url: str) -> ApprovalTargetState | None:
        if url in self._consumed_urls:
            return "acted"
        if url in self._approved_urls:
            return self._url_states.get(url, "unarmed")
        return None

    def last_verification_evidence(self, url: str) -> str | None:
        return self._verification_evidence.get(url)

    def arm_approved_url(self, url: str) -> None:
        state = self.approval_state(url)
        if state is None or url in self._consumed_urls or state == "acted":
            raise ApprovalGateError(
                f"Target outside active approval scope cannot be armed (state={state}): {url}"
            )
        self._url_states[url] = "armed"

    def mark_url_acted(self, url: str) -> None:
        """State transition ONLY (armed -> acted) at the confirm click. Does NOT consume."""
        state = self.approval_state(url)
        if state is None or url in self._consumed_urls:
            raise ApprovalGateError(f"URL has no active approval to act on (state={state}): {url}")
        self._url_states[url] = "acted"

    def consume_approved_url(self, url: str) -> None:
        """Consume (spend) the approval ONLY when verification proves verdict == 'removed'."""
        if url not in self._approved_urls and url not in self._consumed_urls:
            raise ApprovalGateError(f"URL is not in the approved set: {url}")
        self._url_states[url] = "acted"
        self._consumed_urls.add(url)
        self._approved_urls.discard(url)

    def record_verification(self, url: str, *, verdict: str, evidence: str) -> None:
        """Item 1/2 separation:
        - Confirm click moved state armed -> acted (WITHOUT consuming).
        - Verification 'removed' CONSUMES the approval (is_url_approved -> False, is_url_consumed -> True).
        - Any verification failure ('still_visible', 'unknown', 'failed') returns state acted -> armed
          (NOT unarmed, NOT consumed) and records observed evidence.
        """
        self._verification_evidence[url] = evidence
        if verdict == "removed":
            self.consume_approved_url(url)
        else:
            if url in self._approved_urls and url not in self._consumed_urls:
                self._url_states[url] = "armed"

    async def request_removal(self, targets: list[RemovalTarget]) -> RemovalGateResult:
        if not targets:
            raise ValueError("request_removal requires at least one explicit target.")

        # Item 2: Never mint a new approval for a target already in an active approval's scope.
        already_scoped = [t.url for t in targets if t.url in self._approved_urls]
        if already_scoped:
            raise ApprovalGateError(
                f"Target(s) already in active approval scope; refusing duplicate approval: "
                f"{', '.join(already_scoped)}"
            )

        # Item 5: Enforce daily action limit BEFORE minting any approval row.
        if self._account_id:
            acc = self._repo.get_account_by_id(self._account_id)
            if acc is not None:
                today = utc_now().date().isoformat()
                used_today = acc.daily_action_count if acc.daily_action_date == today else 0
                if used_today + len(targets) > acc.daily_action_limit:
                    msg = (
                        f"Refused: daily action limit reached for {acc.platform} "
                        f"({used_today}/{acc.daily_action_limit} used today; "
                        f"requesting {len(targets)} more would exceed the limit)."
                    )
                    await self._event_bus.publish(
                        self._run_id,
                        "message",
                        {"role": "error", "text": msg, "timestamp": utc_now().isoformat()},
                    )
                    raise ApprovalGateError(msg)

        target_dicts = [t.model_dump() for t in targets]
        now = utc_now()
        approval = self._repo.create_approval(
            ApprovalRecord(
                run_id=self._run_id,
                account_id=self._account_id,
                action="remove",
                targets=target_dicts,
                minted_at=now,
                expires_at=now + timedelta(seconds=self._ttl_seconds),
            )
        )

        loop = asyncio.get_running_loop()
        future: asyncio.Future[ApprovalDecision] = loop.create_future()
        self._waiters[approval.id] = future

        running_state = self._repo.update_run_status(self._run_id, "awaiting_approval")
        await self._event_bus.publish(self._run_id, "run_status", running_state.model_dump(mode="json"))
        await self._event_bus.publish(self._run_id, "approval_requested", approval.model_dump(mode="json"))

        try:
            decision = await asyncio.wait_for(future, timeout=self._ttl_seconds)
        except asyncio.TimeoutError:
            # Mark expired atomically so it can never be approved late.
            try:
                expired = self._repo.consume_approval_atomically(approval.id, "expired")
                await self._event_bus.publish(
                    self._run_id, "approval_decided", expired.model_dump(mode="json")
                )
            except RuntimeError:
                pass
            resumed = self._repo.update_run_status(self._run_id, "running")
            await self._event_bus.publish(self._run_id, "run_status", resumed.model_dump(mode="json"))
            return RemovalGateResult(
                status="failed",
                approval_id=approval.id,
                targets=targets,
                message="approval expired before the user responded",
            )
        finally:
            self._waiters.pop(approval.id, None)

        resumed = self._repo.update_run_status(self._run_id, "running")
        await self._event_bus.publish(self._run_id, "run_status", resumed.model_dump(mode="json"))

        if decision == "rejected":
            for t in targets:
                self._repo.record_result(
                    ResultRecord(
                        run_id=self._run_id,
                        approval_id=approval.id,
                        target_url=t.url,
                        platform=t.platform,
                        verdict="rejected",
                        evidence="Rejected by the user at the approval gate.",
                        verified_by="approval_gate",
                    )
                )
            return RemovalGateResult(
                status="rejected",
                approval_id=approval.id,
                targets=targets,
                message="rejected by the user",
            )

        if decision == "approved":
            for t in targets:
                self._approved_urls.add(t.url)
                self._url_states[t.url] = "unarmed"
            approved_list = ", ".join(t.url for t in targets)
            return RemovalGateResult(
                status="approved",
                approval_id=approval.id,
                targets=targets,
                message=(
                    f"approved by the user for EXACT targets only ({approved_list}). "
                    "Do NOT touch any other item. Execute the removal using observe()/click() "
                    "without retrying destructive failures, then verify each target is gone."
                ),
            )

        return RemovalGateResult(
            status="failed",
            approval_id=approval.id,
            targets=targets,
            message=f"approval ended with decision: {decision}",
        )

    async def resolve(self, approval_id: str, decision: ApprovalDecision) -> ApprovalRecord:
        """Called ONLY by the human-facing HTTP endpoint, never by an LLM tool."""
        if decision not in ("approved", "rejected"):
            raise ValueError(f"Invalid user decision: {decision!r}")
        consumed = self._repo.consume_approval_atomically(approval_id, decision)
        await self._event_bus.publish(self._run_id, "approval_decided", consumed.model_dump(mode="json"))
        waiter = self._waiters.get(approval_id)
        if waiter is not None and not waiter.done():
            waiter.set_result(decision)
        return consumed

    def cancel_all(self) -> None:
        for waiter in self._waiters.values():
            if not waiter.done():
                waiter.cancel()
        self._waiters.clear()
