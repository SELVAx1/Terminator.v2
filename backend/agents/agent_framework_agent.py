"""Microsoft Agent Framework arm using the native agent-framework-gemini provider.

Uses agent_framework.Agent + agent_framework.tool + agent_framework_gemini.GeminiChatClient
(no OpenAI translation layer, no meta package, no azure-ai-projects).
Fails loudly (never skips or stubs) when dependencies or GEMINI_API_KEY are absent.
"""

from __future__ import annotations

import base64
import os
from typing import Any

from backend.agents.adk_agent import DEFAULT_GEMINI_MODEL
from backend.agents.base import SHARED_SYSTEM_PROMPT, AgentRunner, AgentRunResult, EmitMessageFn
from backend.agents.instrumented_tools import InstrumentedToolSurface
from backend.agents.tool_descriptions import TOOL_DESCRIPTIONS
from backend.tools.gate import ApprovalGateError
from backend.tools.models import StaleRefError, ToolError


def build_agent_framework_tools(tools: InstrumentedToolSurface) -> list[Any]:
    """Wrap the exact 11 universal tools with agent_framework.tool and shared descriptions."""
    from agent_framework import tool

    async def _as_data(coro: Any) -> dict[str, Any]:
        """Return tool/gate errors as structured data so the agent decides how to recover."""
        try:
            return await coro
        except (ToolError, StaleRefError, ApprovalGateError) as exc:
            return {"ok": False, "error": str(exc)}

    @tool(name="goto", description=TOOL_DESCRIPTIONS["goto"])
    async def goto(url: str) -> dict[str, Any]:
        async def _run() -> dict[str, Any]:
            return (await tools.goto(url)).model_dump()
        return await _as_data(_run())

    @tool(name="observe", description=TOOL_DESCRIPTIONS["observe"])
    async def observe() -> dict[str, Any]:
        async def _run() -> dict[str, Any]:
            res = await tools.observe()
            return {
                "url": res.url,
                "title": res.title,
                "snapshot_hash": res.snapshot_hash,
                "element_count": res.element_count,
                "tree": res.formatted,
            }
        return await _as_data(_run())

    @tool(name="click", description=TOOL_DESCRIPTIONS["click"])
    async def click(ref: str) -> dict[str, Any]:
        async def _run() -> dict[str, Any]:
            return (await tools.click(ref)).model_dump()
        return await _as_data(_run())

    @tool(name="type", description=TOOL_DESCRIPTIONS["type"])
    async def type_text(ref: str, text: str) -> dict[str, Any]:
        async def _run() -> dict[str, Any]:
            return (await tools.type(ref, text)).model_dump()
        return await _as_data(_run())

    @tool(name="press", description=TOOL_DESCRIPTIONS["press"])
    async def press(key: str) -> dict[str, Any]:
        async def _run() -> dict[str, Any]:
            return (await tools.press(key)).model_dump()
        return await _as_data(_run())

    @tool(name="scroll", description=TOOL_DESCRIPTIONS["scroll"])
    async def scroll(direction: str = "down", amount: int = 500) -> dict[str, Any]:
        async def _run() -> dict[str, Any]:
            return (await tools.scroll(direction, amount)).model_dump()  # type: ignore[arg-type]
        return await _as_data(_run())

    @tool(name="wait_for", description=TOOL_DESCRIPTIONS["wait_for"])
    async def wait_for(condition: str, timeout: int = 5000) -> dict[str, Any]:
        async def _run() -> dict[str, Any]:
            return (await tools.wait_for(condition, timeout)).model_dump()
        return await _as_data(_run())

    @tool(name="wait", description=TOOL_DESCRIPTIONS["wait"])
    async def wait(ms: int) -> dict[str, Any]:
        async def _run() -> dict[str, Any]:
            return (await tools.wait(ms)).model_dump()
        return await _as_data(_run())

    @tool(name="screenshot", description=TOOL_DESCRIPTIONS["screenshot"])
    async def screenshot() -> dict[str, Any]:
        async def _run() -> dict[str, Any]:
            from agent_framework import Content

            shot = await tools.screenshot()
            png_bytes = base64.b64decode(shot.data_base64)
            # Wave 4 (4.6): same multimodal image modality as ADK arm.
            return {
                "url": shot.url,
                "mime_type": shot.mime_type,
                "width": shot.width,
                "height": shot.height,
                "byte_length": shot.byte_length,
                "image_part": Content.from_data(data=png_bytes, media_type=shot.mime_type),
            }
        return await _as_data(_run())

    @tool(name="extract", description=TOOL_DESCRIPTIONS["extract"])
    async def extract(schema: dict[str, Any]) -> dict[str, Any]:
        async def _run() -> dict[str, Any]:
            return (await tools.extract(schema)).model_dump()
        return await _as_data(_run())

    @tool(name="request_removal", description=TOOL_DESCRIPTIONS["request_removal"])
    async def request_removal(targets: list[dict[str, str]]) -> dict[str, Any]:
        async def _run() -> dict[str, Any]:
            return (await tools.request_removal(targets)).model_dump()
        return await _as_data(_run())

    return [
        goto,
        observe,
        click,
        type_text,
        press,
        scroll,
        wait_for,
        wait,
        screenshot,
        extract,
        request_removal,
    ]


class AgentFrameworkRunner(AgentRunner):
    """Microsoft Agent Framework runtime arm using native GeminiChatClient."""

    framework = "agent_framework"

    def __init__(self, *, model_version: str | None = None) -> None:
        self.model_version = model_version or os.environ.get("TERMINATOR_MODEL") or DEFAULT_GEMINI_MODEL

    async def run(
        self,
        *,
        objective: str,
        tools: InstrumentedToolSurface,
        emit_message: EmitMessageFn,
    ) -> AgentRunResult:
        api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
        if not api_key:
            raise RuntimeError(
                "GEMINI_API_KEY (or GOOGLE_API_KEY) is not set. "
                "The Agent Framework arm requires a Gemini API key."
            )

        from agent_framework import Agent
        from agent_framework_gemini import GeminiChatClient

        client = GeminiChatClient(api_key=api_key, model=self.model_version)
        af_tools = build_agent_framework_tools(tools)
        agent = Agent(
            client=client,
            name="terminator_af_agent",
            instructions=SHARED_SYSTEM_PROMPT,
            tools=af_tools,
            default_options={"temperature": 0.0},
        )

        response = await agent.run(objective)
        text = (getattr(response, "text", None) or "").strip()
        if text:
            await emit_message(text)

        usage = getattr(response, "usage_details", None) or {}
        tokens_in = int(usage.get("input_token_count", 0)) if "input_token_count" in usage else None
        tokens_out = int(usage.get("output_token_count", 0)) if "output_token_count" in usage else None
        sdk_response_id = getattr(response, "response_id", None)
        # Wave 4 (4.7): never fabricate model_calls; report None (unavailable) when SDK omits it.
        raw_calls = usage.get("model_calls") if isinstance(usage, dict) else None
        model_calls = int(raw_calls) if isinstance(raw_calls, int) else None

        return AgentRunResult(
            summary=text or "Agent Framework run completed.",
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            model_calls=model_calls,
            sdk_response_id=str(sdk_response_id) if sdk_response_id else None,
            sdk_session_id=None,
        )
