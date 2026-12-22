"""Canonical tool descriptions shared verbatim by ADK (Phase 3) and Agent Framework (Phase 4).

Keeping these in one module guarantees both comparison arms receive identical
tool definitions, descriptions, and contracts.
"""

from __future__ import annotations

TOOL_DESCRIPTIONS: dict[str, str] = {
    "goto": "Navigate the browser to the given HTTP/HTTPS URL and invalidate the previous observe snapshot.",
    "observe": (
        "Capture the current page as a pruned, numbered accessibility tree with stable refs, "
        "roles, accessible names, and states. Hidden nodes and empty containers are dropped. "
        "Always call observe() before click() or type()."
    ),
    "click": (
        "Click the element identified by its stable ref from the latest observe() snapshot. "
        "Fails loudly with StaleRefError if the DOM changed since observe()."
    ),
    "type": (
        "Type text into the input element identified by its stable ref from the latest observe() snapshot. "
        "Fails loudly with StaleRefError if the DOM changed since observe()."
    ),
    "press": "Press a keyboard key such as Enter, Escape, Tab, or ArrowDown.",
    "scroll": "Scroll the viewport in direction ('up', 'down', 'left', or 'right') by amount pixels.",
    "wait_for": (
        "Wait up to timeout milliseconds for a semantic condition: "
        "'text:<substring>', 'role:<role>:<name>', 'url:<substring>', 'idle', or plain text."
    ),
    "wait": "Pause for the specified number of milliseconds.",
    "screenshot": (
        "Capture a PNG screenshot of the current viewport, useful when a control has no accessible name "
        "(shown as '(unnamed)' in observe())."
    ),
    "extract": "Extract structured data matching the supplied JSON schema from the current page's live DOM.",
    "request_removal": (
        "Propose an explicit list of items for removal. Each target must include url, platform, and description. "
        "This tool NEVER deletes anything. It mints a single-use expiring approval card for the user and suspends "
        "until the user clicks Approve or Reject. If rejected, returns 'rejected by the user'."
    ),
}
