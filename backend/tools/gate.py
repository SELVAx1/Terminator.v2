"""Approval gate boundary inside the universal tool surface.

No tool deletes directly. request_removal(targets) always passes through this
gate. When no real gate is configured (e.g., Phase 1 standalone tool testing),
UnconfiguredApprovalGate raises NotImplementedError loudly so no stub can ever
return fake approval data.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Literal

from backend.tools.models import RemovalGateResult, RemovalTarget

ApprovalTargetState = Literal["unarmed", "armed", "acted"]


class ApprovalGateError(RuntimeError):
    """Raised when an approval gate rejects, fails, or is misconfigured."""


class ApprovalGate(ABC):
    """Boundary enforced inside the request_removal tool wrapper."""

    @abstractmethod
    async def request_removal(self, targets: list[RemovalTarget]) -> RemovalGateResult:
        """Mint a pending approval for the explicit targets and suspend or return status."""

    def is_url_approved(self, url: str) -> bool:
        """Return True iff `url` currently holds an unconsumed user approval."""
        return False

    def approval_state(self, url: str) -> ApprovalTargetState | None:
        """Return per-target state ('unarmed' | 'armed' | 'acted') or None if unapproved."""
        return "unarmed" if self.is_url_approved(url) else None

    def armed_urls(self) -> frozenset[str]:
        """Return approved URLs currently in the 'armed' state."""
        return frozenset()

    def arm_approved_url(self, url: str) -> None:
        """Transition `url` from unarmed -> armed without consuming the approval."""
        if not self.is_url_approved(url):
            raise ApprovalGateError(f"URL is not approved for arming: {url}")

    def mark_url_acted(self, url: str) -> None:
        """Pure state transition marking an approved `url` as acted.

        Consumption happens separately only after verification returns 'removed'.
        """
        if not self.is_url_approved(url):
            raise ApprovalGateError(f"URL is not approved for marking acted: {url}")

    def consume_approved_url(self, url: str) -> None:
        """Consume the approval covering `url` after a successful destructive click."""
        raise ApprovalGateError(f"No consumable approval exists for URL: {url}")


class UnconfiguredApprovalGate(ApprovalGate):
    """Explicit stub that fails loudly when no real approval gate is wired."""

    async def request_removal(self, targets: list[RemovalTarget]) -> RemovalGateResult:
        raise NotImplementedError(
            "Approval gate is not configured. request_removal() requires a live "
            "approval gate backed by persistence and user confirmation (wired in Phase 3)."
        )
