"""Rule-zero verification tests for hardening items 1-8.

Every test here is added BEFORE modifying production code so each failure is
captured first, and none of the existing test files are edited.
"""

from __future__ import annotations

import asyncio
import base64
import inspect
import socket
import threading
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import uvicorn
from cryptography.fernet import Fernet
from playwright.async_api import async_playwright

from backend.accounts.probe import HealthProbeResult, run_health_probe
from backend.accounts.service import AccountService, AccountServiceError
from backend.accounts.validation import CookieValidationError, validate_and_normalize_storage_state
from backend.agents.adk_agent import build_adk_tools
from pathlib import Path
from backend.agents.approval_gate import LiveApprovalGate

_FRONTEND_INDEX = Path(__file__).resolve().parent.parent / "frontend" / "dist" / "index.html"
from backend.agents.base import AgentRunner, AgentRunResult, EmitMessageFn
from backend.agents.events import RunEventBus
from backend.agents.instrumented_tools import InstrumentedToolSurface
from backend.api.app import create_app
from backend.db.models import AccountRecord, RunRecord, utc_now
from backend.db.repository import MemoryRunRepository
from backend.tools import TOOL_NAMES, ToolError, UniversalToolSurface
from backend.tools.browser import BrowserSession
from backend.tools.models import RemovalTarget


def _x_cookies_split(primary_days: float, secondary_hours: float) -> list[dict]:
    now = datetime.now(timezone.utc)
    p_exp = (now + timedelta(days=primary_days)).timestamp()
    s_exp = (now + timedelta(hours=secondary_hours)).timestamp()
    return [
        {"name": "auth_token", "value": "primary_tok", "domain": ".x.com", "path": "/", "expires": p_exp, "httpOnly": True, "secure": True},
        {"name": "ct0", "value": "sec_csrf", "domain": ".x.com", "path": "/", "expires": s_exp, "httpOnly": False, "secure": True},
        {"name": "twid", "value": "u=42", "domain": ".x.com", "path": "/", "expires": s_exp, "httpOnly": False, "secure": True},
    ]


async def _probe_ok(platform: str, state: dict) -> HealthProbeResult:
    return HealthProbeResult(ok=True, handle="@owner", final_url=f"https://{platform}.example/home")


# --- ITEM 1 ---
@pytest.mark.asyncio
async def test_item1_primary_cookie_expiry_and_no_delete_on_expiry(monkeypatch) -> None:
    monkeypatch.setenv("TERMINATOR_ENCRYPTION_KEY", Fernet.generate_key().decode("ascii"))
    repo = MemoryRunRepository()
    svc = AccountService(repo, probe_fn=_probe_ok)
    now = datetime.now(timezone.utc)

    # (a) Primary cookie expires in 300 days, secondary expires in 6 hours ->
    # secondary MUST NOT pull expiry down to 6 hours; capped at 90 days per spec.
    state_a = {"cookies": _x_cookies_split(primary_days=300, secondary_hours=6)}
    validated = validate_and_normalize_storage_state("x", state_a, now=now)
    assert validated.status == "connected"
    assert timedelta(days=89) <= (validated.expires_at - now) <= timedelta(days=90, minutes=1)

    saved = await svc.connect_via_paste(platform="x", storage_state=state_a)
    assert saved["status"] == "connected"
    acc, _decrypted = svc.resolve_for_run("x")
    assert acc.platform == "x"

    # (b) Primary cookie has 5 minutes left -> rejected at connect.
    state_b = {"cookies": _x_cookies_split(primary_days=5 / (24 * 60), secondary_hours=480)}
    with pytest.raises(CookieValidationError, match="expires too soon"):
        await svc.connect_via_paste(platform="x", storage_state=state_b)

    # (c) Account whose stored expiry has passed becomes needs_reconnect on run,
    # ciphertext and account row MUST stay intact.
    expired_dt = now - timedelta(days=1)
    stored = repo.get_account_by_platform("x")
    assert stored is not None
    orig_blob = repo.get_account_encrypted_state("x")
    assert orig_blob is not None
    repo.upsert_account(stored.model_copy(update={"expiry": expired_dt}))

    with pytest.raises(AccountServiceError):
        svc.resolve_for_run("x")

    still_there = repo.get_account_by_platform("x")
    assert still_there is not None, "Account row was deleted on expiry!"
    assert still_there.status == "needs_reconnect"
    assert expired_dt.date().isoformat() in (still_there.last_error or "")
    assert repo.get_account_encrypted_state("x") == orig_blob, "Ciphertext was deleted on expiry!"

    views = {v["platform"]: v for v in svc.list_platform_accounts()}
    assert views["x"]["status"] == "needs_reconnect"


# --- ITEM 2 (replaced per Green Head #1) ---
@pytest.mark.asyncio
async def test_item2_click_enforces_approval_gate_for_destructive_and_dialog(
    local_fixture_url: str,
) -> None:
    """Scenario (item-permalink scoped per Wave 1.3): unapproved options click refused ->
    grant approval via request_removal -> open options -> menu Delete arms -> Confirm in dialog
    moves armed -> acted -> verification 'removed' consumes approval."""
    repo = MemoryRunRepository()
    run = repo.create_run(RunRecord(framework="adk", model_version="test", objective="delete test"))
    gate = LiveApprovalGate(run_id=run.id, repo=repo, event_bus=RunEventBus())
    post_url = "https://example.invalid/posts/p1"
    assert len(TOOL_NAMES) == 11

    async with BrowserSession(headless=True) as session:
        tools = UniversalToolSurface(session, approval_gate=gate)
        await tools.goto(local_fixture_url)
        await session.page.evaluate("window.__testHelpers.setDeleteConfirmLabel('Confirm')")

        # Unapproved options click is refused (default-deny) and row stays.
        obs = await tools.observe()
        opt_btn = next(e for e in obs.elements if e.role == "button" and e.name == "Post Alpha options")
        with pytest.raises(ToolError):
            await tools.click(opt_btn.ref)
        assert await session.page.locator('article[data-post-id="p1"]').count() == 1

        # Grant approval for Post Alpha permalink via request_removal + resolve -> starts unarmed.
        task = asyncio.create_task(
            gate.request_removal([RemovalTarget(url=post_url, platform="demo", description="p1")])
        )
        for _ in range(40):
            pending = [a for a in repo.list_approvals(run.id) if a.decision is None]
            if pending:
                await gate.resolve(pending[0].id, "approved")
                break
            await asyncio.sleep(0.02)
        await task
        assert gate.approval_state(post_url) == "unarmed"

        # Open options menu -> click menu Delete -> arms approval (does NOT consume).
        obs = await tools.observe()
        opt_btn = next(e for e in obs.elements if e.role == "button" and e.name == "Post Alpha options")
        await tools.click(opt_btn.ref)
        obs = await tools.observe()
        menu_del = next(e for e in obs.elements if e.role == "menuitem" and e.name == "Delete")
        await tools.click(menu_del.ref)
        assert gate.approval_state(post_url) == "armed"
        assert await session.page.locator("#delete-confirm-backdrop").is_visible()

        # Click Confirm inside the dialog -> row is gone, state transitions armed -> acted
        # (NOT consumed until verification succeeds!).
        obs = await tools.observe()
        confirm_btn = next(e for e in obs.elements if e.role == "button" and e.name == "Confirm")
        await tools.click(confirm_btn.ref)
        assert await session.page.locator('article[data-post-id="p1"]').count() == 0
        assert gate.approval_state(post_url) == "acted"
        assert gate.is_url_approved(post_url)
        assert not gate.is_url_consumed(post_url)

        # Verification success consumes the approval.
        gate.record_verification(post_url, verdict="removed", evidence="row p1 removed")
        assert gate.is_url_consumed(post_url)
        assert not gate.is_url_approved(post_url)


# --- ITEM 3 ---
@pytest.mark.asyncio
async def test_item3_probe_does_not_scrape_other_mentions_as_handle(tmp_path) -> None:
    html_path = tmp_path / "feed.html"
    html_path.write_text(
        """
        <!doctype html>
        <html><body>
          <article>Hey @other_person check out @someone_else!</article>
          <p>Trending: @celebrity</p>
        </body></html>
        """,
        encoding="utf-8",
    )
    import backend.accounts.probe as probe_mod
    from backend.accounts.platforms import PLATFORM_SPECS, PlatformSpec

    orig = PLATFORM_SPECS["x"]
    patched = PlatformSpec(
        key=orig.key,
        display_name=orig.display_name,
        required_cookies=orig.required_cookies,
        primary_session_cookie=orig.primary_session_cookie,
        domain_allowlist=orig.domain_allowlist,
        home_url=html_path.as_uri(),
        login_url_markers=orig.login_url_markers,
    )
    old_fn = probe_mod.get_platform_spec
    probe_mod.get_platform_spec = lambda _p: patched
    try:
        res = await run_health_probe("x", {"cookies": [], "origins": []})
    finally:
        probe_mod.get_platform_spec = old_fn

    assert res.ok is True
    assert res.handle is None, f"Probe scraped wrong mention as handle: {res.handle!r}"


# --- ITEM 4 ---
def test_item4_shared_browser_config_for_probe_and_run() -> None:
    from backend.tools import browser as browser_mod
    from backend.accounts import probe as probe_mod
    from backend.api import app as app_mod

    assert hasattr(browser_mod, "DEFAULT_BROWSER_CONFIG"), "DEFAULT_BROWSER_CONFIG missing"
    cfg = browser_mod.DEFAULT_BROWSER_CONFIG
    assert cfg.user_agent
    assert cfg.locale
    assert cfg.timezone_id
    assert cfg.viewport["width"] > 0 and cfg.viewport["height"] > 0

    assert "DEFAULT_BROWSER_CONFIG" in inspect.getsource(probe_mod.run_health_probe)
    assert "DEFAULT_BROWSER_CONFIG" in inspect.getsource(app_mod.create_app)


# --- ITEM 5 ---
@pytest.mark.asyncio
async def test_item5_daily_action_limit_enforced_before_minting_approval() -> None:
    repo = MemoryRunRepository()
    today = utc_now().date().isoformat()
    acc = repo.upsert_account(
        AccountRecord(
            platform="x",
            label="@limited",
            status="connected",
            daily_action_count=2,
            daily_action_date=today,
            daily_action_limit=2,
        )
    )
    run = repo.create_run(
        RunRecord(framework="adk", model_version="test", objective="delete", account_id=acc.id, platform="x")
    )
    gate = LiveApprovalGate(run_id=run.id, repo=repo, event_bus=RunEventBus(), account_id=acc.id)

    with pytest.raises(Exception, match="daily action limit|limit"):
        await gate.request_removal(
            [RemovalTarget(url="https://x.com/u/status/1", platform="x", description="one more")]
        )
    assert repo.list_approvals(run.id) == [], "Approval row was minted despite hitting daily limit!"


# --- ITEM 6 ---
@pytest.mark.asyncio
async def test_item6_pairing_code_bound_to_requesting_session(monkeypatch) -> None:
    monkeypatch.setenv("TERMINATOR_ENCRYPTION_KEY", Fernet.generate_key().decode("ascii"))
    repo = MemoryRunRepository()
    app = create_app(repo=repo, probe_fn=_probe_ok)
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client_a:
        mint = await client_a.post("/api/accounts/x/extension-code")
        assert mint.status_code == 200
        code = mint.json()["code"]
        assert "terminator_session_id" in mint.cookies

        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client_b:
            bad = await client_b.post(
                "/api/accounts/connect/extension",
                json={"code": code, "platform": "x", "cookies": _x_cookies_split(20, 480)},
            )
            assert bad.status_code in (400, 403), f"Expected session mismatch rejection, got {bad.status_code}"
            assert repo.get_account_by_platform("x") is None, "Account row created from wrong session!"

        # Original session A can still redeem it.
        good = await client_a.post(
            "/api/accounts/connect/extension",
            json={"code": code, "platform": "x", "cookies": _x_cookies_split(20, 480)},
        )
        assert good.status_code == 200


# --- ITEM 7 ---
class _ApproveWaitAgent(AgentRunner):
    framework = "adk"
    model_version = "key-check-v1"

    async def run(self, *, objective: str, tools: InstrumentedToolSurface, emit_message: EmitMessageFn) -> AgentRunResult:
        res = await tools.request_removal(
            [{"url": "https://x.com/u/status/7", "platform": "x", "description": "item 7"}]
        )
        return AgentRunResult(summary=res.status)


@pytest.mark.skipif(
    not _FRONTEND_INDEX.exists(),
    reason="frontend/dist not built — run `npm --prefix frontend run build`",
)
@pytest.mark.asyncio
async def test_item7_a_and_enter_keys_do_not_approve_pending_card() -> None:
    repo = MemoryRunRepository()
    app = create_app(repo=repo, agent_factory={"adk": _ApproveWaitAgent()})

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
            await page.goto(base_url, wait_until="networkidle")
            await page.get_by_label("Objective").fill("check keyboard safety")
            await page.get_by_role("button", name="Run").click()
            card = page.get_by_role("region", name="Approval gate")
            await card.wait_for(timeout=10000)

            await page.locator("body").click(position={"x": 20, "y": 20})
            await page.keyboard.press("a")
            await page.keyboard.press("Enter")
            await asyncio.sleep(0.3)

            runs = repo.list_runs()
            approvals = repo.list_approvals(runs[0].id)
            assert approvals[0].decision is None, f"Keyboard approved the card! decision={approvals[0].decision}"
            assert runs[0].status == "awaiting_approval"

            # Explicit click on Approve DOES approve it.
            await card.get_by_role("button", name="Approve").click()
            await page.locator(".run-header .badge", has_text="completed").wait_for(timeout=10000)
            await browser.close()
    finally:
        server.should_exit = True
        await srv_task


# --- ITEM 8 ---
@pytest.mark.asyncio
async def test_item8_adk_screenshot_function_tool_carries_image_bytes(local_fixture_url: str) -> None:
    import google.adk  # noqa: F401
    from google.genai import types

    repo = MemoryRunRepository()
    run = repo.create_run(RunRecord(framework="adk", model_version="test", objective="shot"))

    async with BrowserSession(headless=True) as session:
        surface = UniversalToolSurface(session)
        instrumented = InstrumentedToolSurface(surface, run_id=run.id, repo=repo, event_bus=RunEventBus())
        await instrumented.goto(local_fixture_url)

        adk_tools = build_adk_tools(instrumented)
        shot_tool = next(t for t in adk_tools if t.name == "screenshot")
        payload = await shot_tool.func()

        # Must carry actual PNG image bytes as a multimodal Part or base64 PNG bytes — NOT just dimensions.
        has_part_bytes = False
        if isinstance(payload, types.Part):
            has_part_bytes = bool(payload.inline_data and payload.inline_data.data.startswith(b"\x89PNG"))
        elif isinstance(payload, dict):
            raw_b64 = payload.get("data_base64")
            part = payload.get("image_part")
            if isinstance(part, types.Part) and part.inline_data:
                has_part_bytes = part.inline_data.data.startswith(b"\x89PNG")
            elif isinstance(raw_b64, str):
                has_part_bytes = base64.b64decode(raw_b64).startswith(b"\x89PNG")
        assert has_part_bytes, f"FunctionTool screenshot() stripped image bytes! Got: {payload!r}"
