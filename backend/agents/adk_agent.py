"""Google ADK agent arm (Phase 3).

Uses google.adk LlmAgent + FunctionTool + Runner + InMemorySessionService,
driven via run_async(), with Gemini at temperature 0.0.
Fails loudly (never skips or stubs) when google-adk or GEMINI_API_KEY is absent.
"""

from __future__ import annotations

import os
from typing import Any

from backend.agents.base import SHARED_SYSTEM_PROMPT, AgentRunner, AgentRunResult, EmitMessageFn
from backend.agents.instrumented_tools import InstrumentedToolSurface
from backend.agents.tool_descriptions import TOOL_DESCRIPTIONS
from backend.tools.gate import ApprovalGateError
from backend.tools.models import StaleRefError, ToolError

DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"


def build_adk_tools(tools: InstrumentedToolSurface) -> list[Any]:
    """Wrap the exact 11 universal tools as google.adk FunctionTools with shared descriptions."""
    from google.adk.tools import FunctionTool

    async def _as_data(coro: Any) -> dict[str, Any]:
        """Return tool/gate errors as structured data so the agent decides how to recover."""
        try:
            return await coro
        except (ToolError, StaleRefError, ApprovalGateError) as exc:
            return {"ok": False, "error": str(exc)}

    async def goto(url: str) -> dict[str, Any]:
        async def _run() -> dict[str, Any]:
            return (await tools.goto(url)).model_dump()
        return await _as_data(_run())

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

    async def click(ref: str) -> dict[str, Any]:
        async def _run() -> dict[str, Any]:
            return (await tools.click(ref)).model_dump()
        return await _as_data(_run())

    async def type_text(ref: str, text: str) -> dict[str, Any]:
        async def _run() -> dict[str, Any]:
            return (await tools.type(ref, text)).model_dump()
        return await _as_data(_run())

    async def press(key: str) -> dict[str, Any]:
        async def _run() -> dict[str, Any]:
            return (await tools.press(key)).model_dump()
        return await _as_data(_run())

    async def scroll(direction: str = "down", amount: int = 500) -> dict[str, Any]:
        async def _run() -> dict[str, Any]:
            return (await tools.scroll(direction, amount)).model_dump()  # type: ignore[arg-type]
        return await _as_data(_run())

    async def wait_for(condition: str, timeout: int = 5000) -> dict[str, Any]:
        async def _run() -> dict[str, Any]:
            return (await tools.wait_for(condition, timeout)).model_dump()
        return await _as_data(_run())

    async def wait(ms: int) -> dict[str, Any]:
        async def _run() -> dict[str, Any]:
            return (await tools.wait(ms)).model_dump()
        return await _as_data(_run())

    async def screenshot() -> dict[str, Any]:
        async def _run() -> dict[str, Any]:
            import base64
            from google.genai import types

            shot = await tools.screenshot()
            png_bytes = base64.b64decode(shot.data_base64)
            # ADK 2.17 natively extracts google.genai.types.Part entries into FunctionResponse.parts
            # so Gemini receives the real PNG image bytes multimodally, not just a metadata receipt.
            return {
                "url": shot.url,
                "mime_type": shot.mime_type,
                "width": shot.width,
                "height": shot.height,
                "byte_length": shot.byte_length,
                "image_part": types.Part.from_bytes(data=png_bytes, mime_type=shot.mime_type),
            }
        return await _as_data(_run())

    async def extract(schema: dict[str, Any]) -> dict[str, Any]:
        async def _run() -> dict[str, Any]:
            return (await tools.extract(schema)).model_dump()
        return await _as_data(_run())

    async def request_removal(targets: list[dict[str, str]]) -> dict[str, Any]:
        async def _run() -> dict[str, Any]:
            return (await tools.request_removal(targets)).model_dump()
        return await _as_data(_run())

    # Keep exact canonical tool names and shared descriptions verbatim.
    type_text.__name__ = "type"

    fns = [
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
    for fn in fns:
        fn.__doc__ = TOOL_DESCRIPTIONS[fn.__name__]

    return [FunctionTool(func=fn) for fn in fns]


class AdkAgentRunner(AgentRunner):
    """Google ADK runtime arm driven with Runner.run_async."""

    framework = "adk"

    def __init__(self, *, model_version: str | None = None) -> None:
        self.model_version = model_version or os.environ.get("TERMINATOR_MODEL") or DEFAULT_GEMINI_MODEL

    async def run(
        self,
        *,
        objective: str,
        tools: InstrumentedToolSurface,
        emit_message: EmitMessageFn,
    ) -> AgentRunResult:
        if not (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")):
            raise RuntimeError(
                "GEMINI_API_KEY (or GOOGLE_API_KEY) is not set. "
                "The ADK arm requires a Gemini API key."
            )
        # Ensure google-genai / ADK sees GOOGLE_API_KEY if only GEMINI_API_KEY was provided.
        if os.environ.get("GEMINI_API_KEY") and not os.environ.get("GOOGLE_API_KEY"):
            os.environ["GOOGLE_API_KEY"] = os.environ["GEMINI_API_KEY"]

        from google.adk.agents import LlmAgent
        from google.adk.runners import Runner
        from google.adk.sessions import InMemorySessionService
        from google.genai import types

        adk_tools = build_adk_tools(tools)
        agent = LlmAgent(
            name="terminator_adk_agent",
            model=self.model_version,
            instruction=SHARED_SYSTEM_PROMPT,
            generate_content_config=types.GenerateContentConfig(temperature=0.0),
            tools=adk_tools,
        )

        session_service = InMemorySessionService()
        app_name = "terminator_v2"
        user_id = "local_user"
        session = await session_service.create_session(app_name=app_name, user_id=user_id)
        runner = Runner(agent=agent, app_name=app_name, session_service=session_service)

        content = types.Content(role="user", parts=[types.Part.from_text(text=objective)])
        tokens_in = 0
        tokens_out = 0
        model_calls = 0
        sdk_response_id: str | None = None
        final_text = ""

        async for event in runner.run_async(
            user_id=user_id,
            session_id=session.id,
            new_message=content,
        ):
            ev_id = getattr(event, "id", None) or getattr(event, "invocation_id", None)
            if ev_id:
                sdk_response_id = str(ev_id)
            usage = getattr(event, "usage_metadata", None)
            if usage is not None:
                model_calls += 1
                tokens_in += int(getattr(usage, "prompt_token_count", 0) or 0)
                tokens_out += int(getattr(usage, "candidates_token_count", 0) or 0)

            ev_content = getattr(event, "content", None)
            if ev_content and getattr(ev_content, "parts", None):
                texts = [
                    p.text
                    for p in ev_content.parts
                    if getattr(p, "text", None) and not getattr(p, "thought", False)
                ]
                if texts:
                    joined = "\n".join(texts).strip()
                    if joined:
                        final_text = joined
                        await emit_message(joined)

        return AgentRunResult(
            summary=final_text or "ADK run completed.",
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            model_calls=model_calls,
            sdk_response_id=sdk_response_id,
            sdk_session_id=str(session.id),
        )
