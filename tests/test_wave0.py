"""Wave 0 red-then-green tests (from fd94e72 audit)."""

from __future__ import annotations

import asyncio
import socket
from pathlib import Path

import httpx
import pytest
import uvicorn
from playwright.async_api import async_playwright

from backend.api.app import FRONTEND_DIST_DIR, create_app
from backend.db.repository import MemoryRunRepository

_FRONTEND_INDEX = FRONTEND_DIST_DIR / "index.html"


# --- 0.1 ---
@pytest.mark.asyncio
async def test_0_1_spa_catchall_blocks_path_traversal() -> None:
    if not _FRONTEND_INDEX.exists():
        pytest.fail("frontend/dist/index.html missing; build frontend before running 0.1 test")
    index_text = _FRONTEND_INDEX.read_text(encoding="utf-8")

    app = create_app(repo=MemoryRunRepository())
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        for path in (
            "/../.env",
            "/../../.env",
            "/%2e%2e/%2e%2e/.env",
            "/..%2f..%2f.env",
            "/%2e%2e/%2e%2e/pyproject.toml",
        ):
            # Build raw request without client-side URL dot-segment normalization!
            req = client.build_request("GET", path)
            req.url = req.url.copy_with(raw_path=path.encode("ascii"))
            resp = await client.send(req)
            assert resp.status_code == 200, f"Unexpected status {resp.status_code} for {path}"
            body = resp.text
            # Compute booleans first so pytest can NEVER dump response body/secrets in failure diffs.
            leaked_secret = any(
                marker in body
                for marker in (
                    "GEMINI_API_KEY",
                    "SUPABASE_SERVICE_ROLE_KEY",
                    "SUPABASE_DB_URL",
                    "TERMINATOR_ENCRYPTION_KEY",
                )
            )
            assert not leaked_secret, f"Secret env marker leaked via {path} (response length={len(body)} bytes)"
            matches_index = body == index_text
            assert matches_index, f"Expected index.html fallback for {path} (got {len(body)} bytes)"


# --- 0.2a ---
def test_0_2_startup_verify_schema_fails_loudly_naming_table() -> None:
    class _MissingTableRepo(MemoryRunRepository):
        backend_name = "supabase"

        def verify_schema(self) -> None:
            raise RuntimeError("Schema check failed for table 'accounts': relation does not exist")

    with pytest.raises(RuntimeError, match="accounts"):
        create_app(repo=_MissingTableRepo())


# --- 0.2b ---
@pytest.mark.asyncio
async def test_0_2_sessions_panel_renders_default_rows_and_error_on_api_failure() -> None:
    if not _FRONTEND_INDEX.exists():
        pytest.fail("frontend/dist/index.html missing; build frontend before running 0.2 test")

    app = create_app(repo=MemoryRunRepository())
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = int(s.getsockname()[1])
    base_url = f"http://127.0.0.1:{port}"
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    srv_task = asyncio.create_task(server.serve())
    await asyncio.sleep(0.4)

    try:
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(headless=True)
            page = await browser.new_page(viewport={"width": 1280, "height": 800})

            async def _fail_accounts(route):
                await route.fulfill(
                    status=500,
                    content_type="text/plain",
                    body="DB schema error on table accounts\nsecret stack trace line 2",
                )

            await page.route("**/api/accounts", _fail_accounts)
            await page.goto(base_url, wait_until="networkidle")

            # Must STILL render all 4 canonical platform rows defaulting to not connected.
            cards = page.locator(".session-card")
            assert await cards.count() == 4, f"Expected 4 session rows, got {await cards.count()}"
            for name in ("X", "Instagram", "Facebook", "Reddit"):
                assert await page.locator(".session-card strong", has_text=name).count() >= 1
            assert await page.locator(".session-card", has_text="not connected").count() == 4

            # Must visibly surface HTTP status + first line of body.
            err_box = page.locator("[role='alert']", has_text="500")
            assert await err_box.is_visible(), "Accounts API failure was not surfaced in UI!"
            err_text = await err_box.inner_text()
            assert "DB schema error on table accounts" in err_text
            assert "secret stack trace line 2" not in err_text

            await browser.close()
    finally:
        server.should_exit = True
        await srv_task
