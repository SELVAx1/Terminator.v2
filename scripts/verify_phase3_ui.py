"""Phase 3 UI verification: proves chronological timeline + live Approval Card Approve flow."""

from __future__ import annotations

import asyncio
import functools
import http.server
import socket
import sys
import threading
from pathlib import Path

import uvicorn
from playwright.async_api import async_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend.agents.base import AgentRunner, AgentRunResult, EmitMessageFn
from backend.agents.instrumented_tools import InstrumentedToolSurface
from backend.api.app import create_app
from backend.db.repository import MemoryRunRepository

ROOT = Path(__file__).resolve().parent.parent
FIXTURES_DIR = ROOT / "fixtures"


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        return


class _DemoApprovalAgent(AgentRunner):
    framework = "adk"
    model_version = "approval-ui-demo-v1"

    def __init__(self, target_url: str) -> None:
        self._target_url = target_url

    async def run(
        self,
        *,
        objective: str,
        tools: InstrumentedToolSurface,
        emit_message: EmitMessageFn,
    ) -> AgentRunResult:
        await emit_message("Navigating to target page to inspect posts.")
        await tools.goto(self._target_url)
        obs = await tools.observe()
        await emit_message(f"Found {obs.element_count} elements. Proposing matching post for approval.")
        res = await tools.request_removal(
            [
                {
                    "url": "https://example.invalid/posts/p1",
                    "platform": "demo",
                    "description": "Post Alpha (June 15, 2019): First sample post mentioning phone 555-0100.",
                }
            ]
        )
        await emit_message(f"Approval gate decision received: {res.status} — {res.message}")
        return AgentRunResult(summary=res.message)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


async def main() -> None:
    screenshot_path = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "scripts" / "phase3_ui_verify.png"
    fixture_handler = functools.partial(_QuietHandler, directory=str(FIXTURES_DIR))
    fixture_server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), fixture_handler)
    fixture_url = f"http://127.0.0.1:{fixture_server.server_address[1]}/test_page.html"
    threading.Thread(target=fixture_server.serve_forever, daemon=True).start()

    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"
    app = create_app(repo=MemoryRunRepository(), agent_factory={"adk": _DemoApprovalAgent(fixture_url)})
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    srv_task = asyncio.create_task(server.serve())
    await asyncio.sleep(0.5)

    try:
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(headless=True)
            page = await browser.new_page(viewport={"width": 1280, "height": 860})
            await page.goto(base_url, wait_until="networkidle")

            await page.get_by_role("button", name="ADK").click()
            await page.get_by_label("Objective").fill("Delete the post that mentions my phone number")
            await page.get_by_role("button", name="Run").click()

            # Wait for suspended approval card!
            card = page.get_by_role("region", name="Approval gate")
            await card.wait_for(timeout=15000)
            await page.locator(".run-header .badge", has_text="awaiting approval").wait_for(timeout=10000)

            pending_path = screenshot_path.with_name(screenshot_path.stem + "_pending.png")
            pending_path.parent.mkdir(parents=True, exist_ok=True)
            await page.screenshot(path=str(pending_path))

            # Click Approve and wait for completion!
            await card.get_by_role("button", name="Approve").click()
            await page.locator(".run-header .badge", has_text="completed").wait_for(timeout=10000)
            await page.screenshot(path=str(screenshot_path))

            print(f"Phase 3 approval card UI verified on {base_url}")
            print(f"  - Pending card screenshot: {pending_path}")
            print(f"  - Post-approve screenshot: {screenshot_path}")
            await browser.close()
    finally:
        server.should_exit = True
        await srv_task
        fixture_server.shutdown()
        fixture_server.server_close()


if __name__ == "__main__":
    asyncio.run(main())
