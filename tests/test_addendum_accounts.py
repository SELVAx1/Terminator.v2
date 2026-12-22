"""Addendum verification tests: accounts, cookie rules, encryption, pairing codes, sweep, run binding."""

from __future__ import annotations

import asyncio
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from cryptography.fernet import Fernet

from backend.accounts.probe import HealthProbeResult
from backend.accounts.service import AccountService, AccountServiceError, sweep_orphaned_session_files
from backend.accounts.validation import (
    CookieValidationError,
    chrome_cookies_to_playwright,
    validate_and_normalize_storage_state,
)
from backend.agents.base import AgentRunner, AgentRunResult, EmitMessageFn
from backend.agents.instrumented_tools import InstrumentedToolSurface
from backend.api.app import create_app
from backend.db.crypto import EncryptionKeyError
from backend.db.models import AccountRecord
from backend.db.repository import MemoryRunRepository


def _x_cookies(*, expires: float | None = None, extra_domain: str | None = None) -> list[dict]:
    exp = expires if expires is not None else (datetime.now(timezone.utc) + timedelta(days=20)).timestamp()
    items = [
        {"name": "auth_token", "value": "tok123", "domain": ".x.com", "path": "/", "expires": exp, "httpOnly": True, "secure": True, "sameSite": "None"},
        {"name": "ct0", "value": "csrf456", "domain": ".x.com", "path": "/", "expires": exp, "httpOnly": False, "secure": True, "sameSite": "Lax"},
        {"name": "twid", "value": "u%3D12345", "domain": ".x.com", "path": "/", "expires": exp, "httpOnly": False, "secure": True, "sameSite": "None"},
    ]
    if extra_domain:
        items.append({"name": "evil", "value": "bad", "domain": extra_domain, "path": "/", "expires": exp})
    return items


async def _probe_ok(platform: str, state: dict) -> HealthProbeResult:
    return HealthProbeResult(ok=True, handle="@throwaway_user", final_url=f"https://{platform}.example/home")


async def _probe_fail(platform: str, state: dict) -> HealthProbeResult:
    return HealthProbeResult(ok=False, reason="Redirected to sign-in page")


def test_required_cookies_domain_allowlist_and_expiry_rules() -> None:
    now = datetime(2026, 12, 22, 12, 0, 0, tzinfo=timezone.utc)

    # Missing required cookie fails loudly.
    with pytest.raises(CookieValidationError, match="twid"):
        validate_and_normalize_storage_state("x", {"cookies": _x_cookies()[:2]}, now=now)

    # Empty required cookie fails loudly.
    empty_tok = _x_cookies()
    empty_tok[0]["value"] = "   "
    with pytest.raises(CookieValidationError, match="auth_token"):
        validate_and_normalize_storage_state("x", {"cookies": empty_tok}, now=now)

    # Foreign domain fails loudly.
    with pytest.raises(CookieValidationError, match="allowlist"):
        validate_and_normalize_storage_state("x", {"cookies": _x_cookies(extra_domain=".evil.com")}, now=now)

    # Expiry capped at 90 days.
    far_future = (now + timedelta(days=365)).timestamp()
    capped = validate_and_normalize_storage_state("x", {"cookies": _x_cookies(expires=far_future)}, now=now)
    assert (capped.expires_at - now) == timedelta(days=90)
    assert capped.status == "connected"

    # Missing expiry falls back to 30 days.
    no_exp = _x_cookies()
    for c in no_exp:
        c["expires"] = -1
    fallback = validate_and_normalize_storage_state("x", {"cookies": no_exp}, now=now)
    assert (fallback.expires_at - now) == timedelta(days=30)

    # Under 10 minutes left is rejected loudly.
    too_soon = (now + timedelta(minutes=5)).timestamp()
    with pytest.raises(CookieValidationError, match="expires too soon"):
        validate_and_normalize_storage_state("x", {"cookies": _x_cookies(expires=too_soon)}, now=now)

    # Under 48 hours -> expiring_soon.
    soon = (now + timedelta(hours=12)).timestamp()
    exp_soon = validate_and_normalize_storage_state("x", {"cookies": _x_cookies(expires=soon)}, now=now)
    assert exp_soon.status == "expiring_soon"

    # Chrome -> Playwright cookie mapping.
    pw = chrome_cookies_to_playwright(
        [{"name": "reddit_session", "value": "abc", "domain": ".reddit.com", "sameSite": "no_restriction", "expirationDate": 1999999999}]
    )
    assert pw[0]["sameSite"] == "None"
    assert pw[0]["expires"] == 1999999999.0


@pytest.mark.asyncio
async def test_encryption_required_probe_gate_and_corrupt_ciphertext_status(monkeypatch) -> None:
    repo = MemoryRunRepository()
    monkeypatch.delenv("TERMINATOR_ENCRYPTION_KEY", raising=False)
    svc = AccountService(repo, probe_fn=_probe_ok)

    # No encryption key -> refuse to store (never write plaintext).
    with pytest.raises(EncryptionKeyError, match="TERMINATOR_ENCRYPTION_KEY"):
        await svc.connect_via_paste(platform="x", storage_state={"cookies": _x_cookies()})
    assert repo.get_account_by_platform("x") is None

    # Set Fernet key, failing health probe MUST store nothing.
    key = Fernet.generate_key().decode("ascii")
    monkeypatch.setenv("TERMINATOR_ENCRYPTION_KEY", key)
    failing_svc = AccountService(repo, probe_fn=_probe_fail)
    with pytest.raises(AccountServiceError, match="Health probe failed"):
        await failing_svc.connect_via_paste(platform="x", storage_state={"cookies": _x_cookies()})
    assert repo.get_account_by_platform("x") is None

    # Passing probe stores encrypted state.
    saved = await svc.connect_via_paste(platform="x", storage_state={"cookies": _x_cookies()})
    assert saved["status"] == "connected"
    assert saved["handle"] == "@throwaway_user"
    blob = repo.get_account_encrypted_state("x")
    assert blob is not None and b"tok123" not in blob

    # Corrupt ciphertext yields its OWN status 'needs_reconnect', NOT 'not_connected'.
    acc = repo.get_account_by_platform("x")
    assert acc is not None
    repo.upsert_account(acc, encrypted_session_state=b"corrupt-not-fernet")
    views = {v["platform"]: v for v in svc.list_platform_accounts()}
    assert views["x"]["status"] == "needs_reconnect"
    assert views["instagram"]["status"] == "not_connected"


def test_startup_orphan_sweep_safety(tmp_path: Path) -> None:
    repo = MemoryRunRepository()
    repo.upsert_account(AccountRecord(platform="x", label="@kept", status="connected"))

    kept = tmp_path / "x.json"
    young_orphan = tmp_path / "instagram.json"
    old_orphan = tmp_path / "reddit.json"
    for p in (kept, young_orphan, old_orphan):
        p.write_text("{}", encoding="utf-8")

    now_ts = time.time()
    os.utime(kept, (now_ts - 90000, now_ts - 90000))
    os.utime(young_orphan, (now_ts - 3600, now_ts - 3600))
    os.utime(old_orphan, (now_ts - 90000, now_ts - 90000))

    # Failed ownership lookup MUST do nothing at all.
    class _BrokenRepo(MemoryRunRepository):
        def list_accounts(self):
            raise RuntimeError("DB offline")

    assert sweep_orphaned_session_files(tmp_path, _BrokenRepo(), now_ts=now_ts) == []
    assert old_orphan.exists()

    # Working lookup deletes ONLY old orphan whose account row no longer exists.
    deleted = sweep_orphaned_session_files(tmp_path, repo, now_ts=now_ts)
    assert deleted == [old_orphan]
    assert kept.exists()
    assert young_orphan.exists()
    assert not old_orphan.exists()


class _SlowTestAgent(AgentRunner):
    framework = "adk"
    model_version = "slow-stop-test-v1"

    async def run(self, *, objective: str, tools: InstrumentedToolSurface, emit_message: EmitMessageFn) -> AgentRunResult:
        await emit_message("Working on slow step...")
        await tools.wait(5000)
        return AgentRunResult(summary="done")


@pytest.mark.asyncio
async def test_extension_pairing_run_binding_and_stop_preserves_session(monkeypatch) -> None:
    monkeypatch.setenv("TERMINATOR_ENCRYPTION_KEY", Fernet.generate_key().decode("ascii"))
    repo = MemoryRunRepository()
    app = create_app(repo=repo, probe_fn=_probe_ok, agent_factory={"adk": _SlowTestAgent()})

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # Exactly 4 canonical platform rows.
        accs = (await client.get("/api/accounts")).json()["accounts"]
        assert [a["platform"] for a in accs] == ["x", "instagram", "facebook", "reddit"]

        # Run MUST refuse to start without a valid account for X.
        refused = await client.post(
            "/api/runs",
            json={"objective": "clean up my replies on X from 2019", "framework": "adk"},
        )
        assert refused.status_code == 400
        assert "No connected X account" in refused.json()["detail"]

        # Mint single-use 5-minute code for X.
        code_res = (await client.post("/api/accounts/x/extension-code")).json()
        assert code_res["platform"] == "x"
        assert code_res["ttl_seconds"] == 300

        # Wrong platform rejected.
        wrong_plat = await client.post(
            "/api/accounts/connect/extension",
            json={"code": code_res["code"], "platform": "reddit", "cookies": _x_cookies()},
        )
        assert wrong_plat.status_code == 400

        # Valid extension handoff succeeds.
        ok = await client.post(
            "/api/accounts/connect/extension",
            json={"code": code_res["code"], "platform": "x", "cookies": _x_cookies()},
        )
        assert ok.status_code == 200
        assert ok.json()["account"]["status"] == "connected"

        # Code reuse rejected.
        reuse = await client.post(
            "/api/accounts/connect/extension",
            json={"code": code_res["code"], "platform": "x", "cookies": _x_cookies()},
        )
        assert reuse.status_code == 400

        # Now run binds to X and starts cleanly.
        started = await client.post(
            "/api/runs",
            json={"objective": "clean up my replies on X from 2019", "framework": "adk"},
        )
        assert started.status_code == 201
        run_id = started.json()["id"]
        assert started.json()["platform"] == "x"
        assert started.json()["account_id"] is not None

        await asyncio.sleep(0.15)
        stopped = await client.post(f"/api/runs/{run_id}/stop")
        assert stopped.status_code == 200

        for _ in range(40):
            detail = (await client.get(f"/api/runs/{run_id}")).json()
            if detail["run"]["status"] == "stopped":
                break
            await asyncio.sleep(0.05)
        assert detail["run"]["status"] == "stopped"

        # Stopping a run NEVER deletes stored session state!
        post_accs = {a["platform"]: a for a in (await client.get("/api/accounts")).json()["accounts"]}
        assert post_accs["x"]["status"] == "connected"

        # Explicit user disconnect deletes stored session state.
        disc = await client.delete("/api/accounts/x")
        assert disc.status_code == 200
        assert disc.json()["account"]["status"] == "not_connected"
