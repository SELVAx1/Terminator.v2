"""Pydantic models and typed errors for the universal tool surface."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


class ToolError(RuntimeError):
    """Base error raised by universal browser tools."""


class StaleRefError(ToolError):
    """Raised loudly when the DOM or page changed between observe() and an action."""

    def __init__(self, message: str, *, ref: str | None = None, reasons: list[str] | None = None):
        super().__init__(message)
        self.ref = ref
        self.reasons = reasons or []


class ElementNode(BaseModel):
    """A single pruned accessibility-tree node exposed to the LLM agent."""

    index: int = Field(..., ge=1, description="1-based position in the observed list")
    ref: str = Field(..., description="Stable opaque element reference (never CSS/XPath)")
    role: str = Field(..., description="Accessibility role (e.g., button, link, textbox, heading)")
    name: str = Field(default="", description="Accessible name or visible text")
    state: dict[str, Any] = Field(default_factory=dict, description="Semantic state flags and values")
    depth: int = Field(default=0, ge=0, description="Nesting depth in the pruned tree")
    href: str | None = Field(default=None, description="Resolved link URL for link/tab elements")

    def format_line(self) -> str:
        """Format as a compact, model-readable numbered line with zero CSS leakage."""
        indent = "  " * self.depth
        label = f'"{self.name}"' if self.name else "(unnamed)"
        if self.state:
            parts = []
            for k, v in self.state.items():
                if isinstance(v, bool):
                    if v:
                        parts.append(k)
                    else:
                        parts.append(f"{k}=false")
                else:
                    parts.append(f"{k}={v!r}")
            state_str = f" [{', '.join(parts)}]" if parts else ""
        else:
            state_str = ""
        href_str = f" -> {self.href}" if self.href else ""
        return f"{self.index}. {indent}[{self.ref}] {self.role} {label}{state_str}{href_str}"


class ObserveResult(BaseModel):
    """Structured output returned by observe()."""

    url: str
    title: str
    snapshot_hash: str
    element_count: int
    elements: list[ElementNode]
    formatted: str


class ActionResult(BaseModel):
    """Structured output returned by action tools (goto, click, type, press, scroll, wait, wait_for)."""

    ok: bool = True
    action: str
    url: str
    details: dict[str, Any] = Field(default_factory=dict)


class ScreenshotResult(BaseModel):
    """Structured output returned by screenshot()."""

    url: str
    mime_type: Literal["image/png"] = "image/png"
    width: int
    height: int
    byte_length: int
    data_base64: str


class ExtractResult(BaseModel):
    """Structured output returned by extract(schema)."""

    url: str
    title: str
    data: dict[str, Any]
    unmatched_fields: list[str] = Field(default_factory=list)


class RemovalTarget(BaseModel):
    """Explicit target proposed by the agent for user approval before removal."""

    url: str = Field(..., min_length=1, description="Exact URL of the item to remove")
    platform: str = Field(..., min_length=1, description="Platform identifier")
    description: str = Field(..., min_length=1, description="Human-readable description or content preview")
    profile_url: str | None = Field(
        default=None,
        description="Optional profile URL containing stated post count and post anchors for absence verification",
    )


class RemovalGateResult(BaseModel):
    """Output returned by request_removal(targets)."""

    status: Literal["pending_approval", "approved", "rejected", "failed"]
    approval_id: str | None = None
    targets: list[RemovalTarget]
    message: str
