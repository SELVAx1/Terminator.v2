"""Visual E2E verification of the Addendum three-region UI + Connect modal."""

from __future__ import annotations

import asyncio
import functools
import http.server
import os
import socket
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import uvicorn
from cryptography.fernet import Fernet
from playwright.async_api import async_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend.accounts.probe import HealthProbeResult
from backend.accounts.service import AccountService
from backend.agents.base import AgentRunner, AgentRunResult, EmitMessageFn
from backend.agents.instrumented_tools import InstrumentedToolSurface
from backend.api.app import create_app
from backend.db.models import ResultRecord
from backend.db.repository import MemoryRunRepository

ROOT = Path(__file__).resolve().parent.parent
FIXTURES_DIR = ROOT / "fixtures"


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        return


async def _probe_ok(platform: str, state: dict) -> HealthProbeResult:
    return HealthProbeResult(ok=True, handle=f"@{platform}_throwaway", final_url=f"https://{platform}.example/home")


class _AddendumDemoAgent(AgentRunner):
    framework = "adk"
    model_version = "addendum-ui-demo-v1"

    def __init__(self, target_url: str, repo: MemoryRunRepository) -> None:
        self._target_url = target_url
        self._repo = repo

    async def run(self, *, objective: str, tools: InstrumentedToolSurface, emit_message: EmitMessageFn) -> AgentRunResult:
        await emit_message("Bound X session loaded. Navigating to inspect posts.")
        await tools.goto(self._target_url)
        await tools.observe()
        res = await tools.request_removal(
            [
                {
                    "url": "https://x.com/x_throwaway/status/123456",
                    "platform": "x",
                    "description": "Reply from 2019 mentioning phone number 555-0100.",
                }
            ]
        )
        run_id = self._repo.list_runs()[0].id
        if res.status == "approved":
            self._repo.record_result(
                ResultRecord(
                    run_id=run_id,
                    approval_id=res.approval_id,
                    target_url="https://x.com/x_throwaway/status/123456",
                    platform="x",
                    verdict="unverified",
                    evidence="Navigation completed; live check deferred in demo fixture.",
                )
            )
        return AgentRunResult(summary=res.message)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


async def main() -> None:
    out_dir = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "scripts"
    out_dir.mkdir(parents=True, exist_ok=True)
    os.environ["TERMINATOR_ENCRYPTION_KEY"] = Fernet.generate_key().decode("ascii")

    fixture_handler = functools.partial(_QuietHandler, directory=str(FIXTURES_DIR))
    fixture_server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), fixture_handler)
    fixture_url = f"http://127.0.0.1:{fixture_server.server_address[1]}/test_page.html"
    threading.Thread(target=fixture_server.serve_forever, daemon=True).start()

    repo = MemoryRunRepository()
    svc = AccountService(repo, probe_fn=_probe_ok)
    exp = (datetime.now(timezone.utc) + timedelta(days=20)).timestamp()
    await svc.connect_via_paste(
        platform="x",
        storage_state={
            "cookies": [
                {"name": "auth_token", "value": "tok", "domain": ".x.com", "expires": exp},
                {"name": "ct0", "value": "csrf", "domain": ".x.com", "expires": exp},
                {"name": "twid", "value": "u=1", "domain": ".x.com", "expires": exp},
            ]
        },
    )
    # Seed a corrupt ciphertext row on Instagram to verify 'needs reconnect' chip!
    from backend.db.models import AccountRecord
    repo.upsert_account(
        AccountRecord(platform="instagram", label="@ig_old", handle="@ig_old", status="connected"),
        encrypted_session_state=b"corrupt-ciphertext",
    )

    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"
    app = create_app(repo=repo, probe_fn=_probe_ok, agent_factory={"adk": _AddendumDemoAgent(fixture_url, repo)})
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    srv_task = asyncio.create_task(server.serve())
    await asyncio.sleep(0.5)

    try:
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(headless=True)
            page = await browser.new_page(viewport={"width": 1360, "height": 840})
            await page.goto(base_url, wait_until="networkidle")

            # Verify 4 session rows & needs reconnect badge on Instagram.
            assert await page.locator(".session-card").count() == 4
            assert await page.locator("text=needs reconnect").is_visible()

            # Start run bound to X and wait for inline approval card.
            await page.get_by_label("Objective").fill("clean up my replies on X from 2019")
            await page.get_by_role("button", name="Run").click()
            await page.get_by_role("region", name="Approval gate").wait_for(timeout=15000)
            await page.screenshot(path=str(out_dir / "addendum_approval.png"))

            # Item 7: Approve requires an explicit click (A key must never approve).
            await page.get_by_role("region", name="Approval gate").get_by_role("button", name="Approve").click()
            await page.locator(".run-header .badge", has_text="completed").wait_for(timeout=10000)
            await page.screenshot(path=str(out_dir / "addendum_completed.png"))

            # Open Connect Modal -> Extension tab for Reddit.
            reddit_card = page.locator(".session-card", has_text="Reddit")
            await reddit_card.get_by_role("button", name="Connect").click()
            await page.locator(".code-box").wait_for(timeout=5000)
            await page.screenshot(path=str(out_dir / "addendum_modal.png"))
            await page.keyboard.press("Escape")
            assert await page.locator(".modal-backdrop").count() == 0

            print(f"Addendum UI verified cleanly -> screenshots saved in {out_dir}")
            await browser.close()
    finally:
        server.should_exit = True
        await srv_task
        fixture_server.shutdown()
        fixture_server.server_close()


if __name__ == "__main__":
    asyncio.run(main())
