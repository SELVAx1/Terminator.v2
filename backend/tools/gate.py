"""Approval gate boundary inside the universal tool surface.

No tool deletes directly. request_removal(targets) always passes through this
gate. When no real gate is configured (e.g., Phase 1 standalone tool testing),
UnconfiguredApprovalGate raises NotImplementedError loudly so no stub can ever
return fake approval data.
"""

from __future__ import annotations

from abc import ABC, abstractmethod

from backend.tools.models import RemovalGateResult, RemovalTarget


class ApprovalGateError(RuntimeError):
    """Raised when an approval gate rejects, fails, or is misconfigured."""


class ApprovalGate(ABC):
    """Boundary enforced inside the request_removal tool wrapper."""

    @abstractmethod
    async def request_removal(self, targets: list[RemovalTarget]) -> RemovalGateResult:
        """Mint a pending approval for the explicit targets and suspend or return status."""


class UnconfiguredApprovalGate(ApprovalGate):
    """Explicit stub that fails loudly when no real approval gate is wired."""

    async def request_removal(self, targets: list[RemovalTarget]) -> RemovalGateResult:
        raise NotImplementedError(
            "Approval gate is not configured. request_removal() requires a live "
            "approval gate backed by persistence and user confirmation (wired in Phase 3)."
        )
