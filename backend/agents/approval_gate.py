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
from backend.tools.gating import canonicalize_item_url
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
        self._approved_items: set[tuple[str, str | None]] = set()
        self._consumed_urls: set[str] = set()
        self._url_states: dict[str, ApprovalTargetState] = {}
        self._verification_evidence: dict[str, str] = {}
        self._granted_count: int = 0
        self._reserved_by_url: set[str] = set()

    @property
    def granted_count(self) -> int:
        """Wave 2 (2.2): count of approved targets recorded at grant time, surviving consumption."""
        return self._granted_count

    @property
    def approved_urls(self) -> frozenset[str]:
        return frozenset(self._approved_urls)

    def armed_urls(self) -> frozenset[str]:
        return frozenset(
            u for u in self._approved_urls if self._url_states.get(u) == "armed" and u not in self._consumed_urls
        )

    def _resolve_key(self, url: str) -> str:
        """Match exact URL first, then equivalent canonical permalink (e.g. IG /user/p/id vs /p/id)."""
        if url in self._approved_urls or url in self._consumed_urls:
            return url
        canon = canonicalize_item_url(url)
        for existing in self._approved_urls:
            if canonicalize_item_url(existing) == canon:
                return existing
        for existing in self._consumed_urls:
            if canonicalize_item_url(existing) == canon:
                return existing
        return url

    def hydrate_approved_targets(self, targets: list[dict[str, object]]) -> list[str]:
        """Restore previously user-approved, unremoved targets when continuing a run.

        Does NOT mint a new approval row, does NOT increment _granted_count, and
        does NOT charge an extra daily action slot.
        """
        restored: list[str] = []
        for t in targets:
            url = t.get("url")
            if not isinstance(url, str) or not url:
                continue
            key = self._resolve_key(url)
            if key in self._approved_urls or key in self._consumed_urls:
                continue
            desc = t.get("description")
            desc_str = desc if isinstance(desc, str) else None
            self._approved_urls.add(url)
            self._approved_items.add((url, desc_str))
            self._url_states[url] = "unarmed"
            restored.append(url)
        return restored

    def is_url_approved(self, url: str) -> bool:
        """True while the approval for `url` has NOT yet been consumed or dropped."""
        key = self._resolve_key(url)
        return key in self._approved_urls and key not in self._consumed_urls

    def is_url_consumed(self, url: str) -> bool:
        """True ONLY after record_verification(..., verdict='removed') spent the approval."""
        key = self._resolve_key(url)
        return key in self._consumed_urls

    def approval_state(self, url: str) -> ApprovalTargetState | None:
        key = self._resolve_key(url)
        if key in self._consumed_urls:
            return "acted"
        if key in self._approved_urls:
            return self._url_states.get(key, "unarmed")
        return None

    def last_verification_evidence(self, url: str) -> str | None:
        key = self._resolve_key(url)
        return self._verification_evidence.get(key)

    def arm_approved_url(self, url: str) -> None:
        key = self._resolve_key(url)
        state = self.approval_state(key)
        if state is None or key in self._consumed_urls or state == "acted":
            raise ApprovalGateError(
                f"Target outside active approval scope cannot be armed (state={state}): {url}"
            )
        self._url_states[key] = "armed"

    def mark_url_acted(self, url: str) -> None:
        """State transition ONLY (armed -> acted) at the confirm click. Does NOT consume."""
        key = self._resolve_key(url)
        state = self.approval_state(key)
        if state is None or key in self._consumed_urls:
            raise ApprovalGateError(f"URL has no active approval to act on (state={state}): {url}")
        self._url_states[key] = "acted"

    def consume_approved_url(self, url: str) -> None:
        """Consume (spend) the approval ONLY when verification proves verdict == 'removed'."""
        key = self._resolve_key(url)
        if key not in self._approved_urls and key not in self._consumed_urls:
            raise ApprovalGateError(f"URL is not in the approved set: {url}")
        self._url_states[key] = "acted"
        self._consumed_urls.add(key)
        self._approved_urls.discard(key)
        self._approved_items = {item for item in self._approved_items if item[0] != key}

    def record_verification(self, url: str, *, verdict: str, evidence: str) -> None:
        """Wave 1 (1.5): bind approvals to (url, item identity) and drop the URL on ANY non-removed verdict."""
        key = self._resolve_key(url)
        self._verification_evidence[key] = evidence
        if verdict == "removed":
            self.consume_approved_url(key)
            self._reserved_by_url.discard(key)
        else:
            # Drop the URL from active approval scope so it CANNOT be reused on other items!
            was_acted = self._url_states.get(key) == "acted"
            self._approved_urls.discard(key)
            self._approved_items = {item for item in self._approved_items if item[0] != key}
            self._url_states.pop(key, None)
            # Only release the reserved daily action slot if no confirm click was dispatched.
            if self._account_id and key in self._reserved_by_url:
                if not was_acted:
                    self._repo.release_daily_actions(self._account_id, 1)
                self._reserved_by_url.discard(key)

    async def request_removal(self, targets: list[RemovalTarget]) -> RemovalGateResult:
        if not targets:
            raise ValueError("request_removal requires at least one explicit target.")

        # Item 2: Never mint a new approval for a target already in an active approval's scope.
        already_scoped = [
            t.url for t in targets if self._resolve_key(t.url) in self._approved_urls
        ]
        if already_scoped:
            raise ApprovalGateError(
                f"Target(s) already in active approval scope; refusing duplicate approval: "
                f"{', '.join(already_scoped)}"
            )

        # Wave 2 (2.3): Reserve daily action limit ATOMICALLY before minting any approval row.
        reserved = False
        if self._account_id:
            if not self._repo.reserve_daily_actions(self._account_id, len(targets)):
                acc = self._repo.get_account_by_id(self._account_id)
                limit_info = f"limit={acc.daily_action_limit}" if acc else "daily limit exceeded"
                msg = (
                    f"Refused: daily action limit reached ({limit_info}; "
                    f"requesting {len(targets)} more would exceed the limit)."
                )
                await self._event_bus.publish(
                    self._run_id,
                    "message",
                    {"role": "error", "text": msg, "timestamp": utc_now().isoformat()},
                )
                raise ApprovalGateError(msg)
            reserved = True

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
            # Wave 2 (2.4): re-read DB approval row before concluding it expired,
            # preventing a race where resolve() persisted the decision just as wait_for timed out.
            latest = self._repo.get_approval(approval.id)
            if latest is not None and latest.decision in ("approved", "rejected"):
                decision = latest.decision
            else:
                if reserved and self._account_id:
                    self._repo.release_daily_actions(self._account_id, len(targets))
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
            if reserved and self._account_id:
                self._repo.release_daily_actions(self._account_id, len(targets))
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
            # Wave 2 (2.2): count granted targets at grant time so consumption cannot erase them.
            self._granted_count += len(targets)
            for t in targets:
                self._approved_urls.add(t.url)
                self._approved_items.add((t.url, t.description))
                self._url_states[t.url] = "unarmed"
                if reserved:
                    self._reserved_by_url.add(t.url)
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
