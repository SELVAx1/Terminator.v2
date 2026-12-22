"""Phase 2 end-to-end browser verification against the built React frontend + FastAPI SSE."""

from __future__ import annotations

import asyncio
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

from playwright.async_api import async_playwright

ROOT = Path(__file__).resolve().parent.parent


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


async def main() -> None:
    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"
    screenshot_path = ROOT / "scripts" / "phase2_ui_verify.png"
    if len(sys.argv) > 1:
        screenshot_path = Path(sys.argv[1])

    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "backend.api.app:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ],
        cwd=str(ROOT),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env={**os.environ},
    )
    try:
        # Wait for server ready.
        import urllib.request

        for _ in range(50):
            try:
                with urllib.request.urlopen(f"{base_url}/api/health", timeout=1) as resp:
                    if resp.status == 200:
                        break
            except Exception:
                time.sleep(0.1)
        else:
            raise RuntimeError("FastAPI server did not become ready in time.")

        async with async_playwright() as pw:
            browser = await pw.chromium.launch(headless=True)
            page = await browser.new_page(viewport={"width": 1280, "height": 800})
            await page.goto(base_url, wait_until="networkidle")

            # Verify initial state: store notice visible, switch enabled.
            assert await page.locator("text=store: memory").is_visible()
            adk_btn = page.get_by_role("button", name="ADK")
            assert await adk_btn.is_enabled()

            # Enter objective and run Fake (demo).
            await page.get_by_label("Objective").fill("Inspect the local test page and list its elements")
            await page.get_by_role("button", name="Run").click()

            # Wait for both live SSE steps and completion badge.
            await page.locator(".step-tool", has_text="goto").wait_for(timeout=15000)
            await page.locator(".step-tool", has_text="observe").wait_for(timeout=15000)
            await page.locator(".run-header .badge", has_text="completed").wait_for(timeout=15000)

            # Verify framework switch locked during/after viewing a run.
            assert await adk_btn.is_disabled()

            # Expand observe step to confirm full pruned AX tree is inspectable.
            await page.locator(".step-summary", has_text="observe").click()
            await page.locator(".step-detail", has_text="Demo Profile").wait_for(timeout=5000)

            screenshot_path.parent.mkdir(parents=True, exist_ok=True)
            await page.screenshot(path=str(screenshot_path))
            print(f"Phase 2 E2E verified on {base_url}")
            print(f"  - Framework switch locked to active run: True")
            print(f"  - Streamed steps rendered: goto, observe")
            print(f"  - Expanded observe detail contains 'Demo Profile': True")
            print(f"  - Screenshot saved to: {screenshot_path}")
            await browser.close()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


if __name__ == "__main__":
    asyncio.run(main())
