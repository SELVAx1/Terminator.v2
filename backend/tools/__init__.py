"""Universal browser tool surface for Terminator v2."""

from backend.tools.gate import ApprovalGate, ApprovalGateError, UnconfiguredApprovalGate
from backend.tools.models import (
    ActionResult,
    ElementNode,
    ExtractResult,
    ObserveResult,
    RemovalTarget,
    ScreenshotResult,
    StaleRefError,
    ToolError,
)
from backend.tools.surface import TOOL_NAMES, UniversalToolSurface

__all__ = [
    "ActionResult",
    "ApprovalGate",
    "ApprovalGateError",
    "ElementNode",
    "ExtractResult",
    "ObserveResult",
    "RemovalTarget",
    "ScreenshotResult",
    "StaleRefError",
    "TOOL_NAMES",
    "ToolError",
    "UnconfiguredApprovalGate",
    "UniversalToolSurface",
]
