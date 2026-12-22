"""20-line spike (Step 1): native agent-framework-gemini GeminiChatClient with gemini-3.5-flash-lite."""

from __future__ import annotations

import asyncio
import os

from agent_framework import Agent, tool
from agent_framework_gemini import GeminiChatClient
from dotenv import load_dotenv

load_dotenv()

CALLED_WITH: list[str] = []


@tool(name="get_magic_token", description="Return the verification token for a given label.")
async def get_magic_token(label: str) -> str:
    CALLED_WITH.append(label)
    return f"TOKEN-FOR-{label.upper()}-98765"


async def main() -> None:
    api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    model = os.environ.get("TERMINATOR_MODEL", "gemini-3.5-flash-lite")
    client = GeminiChatClient(api_key=api_key, model=model)
    agent = Agent(
        client=client,
        instructions="Always call get_magic_token with the requested label and report the exact returned token.",
        tools=[get_magic_token],
        default_options={"temperature": 0.0},
    )
    resp = await agent.run("What is the magic token for alpha?")
    print("called_with:", CALLED_WITH)
    print("response_id:", getattr(resp, "response_id", None))
    print("usage:", getattr(resp, "usage_details", None))
    print("text:", resp.text)


if __name__ == "__main__":
    asyncio.run(main())
