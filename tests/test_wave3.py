"""Wave 3 red-then-green tests (3.1 - 3.5: nothing secret may be recorded)."""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from cryptography.fernet import Fernet

from backend.accounts.probe import HealthProbeResult
from backend.accounts.validation import CookieValidationError, validate_and_normalize_storage_state
from backend.agents.approval_gate import LiveApprovalGate
from backend.agents.base import AgentRunner, AgentRunResult, EmitMessageFn
from backend.agents.events import RunEventBus
from backend.agents.instrumented_tools import InstrumentedToolSurface
from backend.api.app import create_app
from backend.db.models import RunRecord
from backend.db.repository import MemoryRunRepository
from backend.tools import UniversalToolSurface
from backend.tools.browser import BrowserSession

ROOT = Path(__file__).resolve().parent.parent


def _x_cookies_with_secret(secret_val: str) -> list[dict]:
    exp = (datetime.now(timezone.utc) + timedelta(days=20)).timestamp()
    return [
        {"name": "auth_token", "value": secret_val, "domain": ".x.com", "path": "/", "expires": exp, "httpOnly": True, "secure": True},
        {"name": "ct0", "value": "csrf_val_abc", "domain": ".x.com", "path": "/", "expires": exp, "httpOnly": False, "secure": True},
        {"name": "twid", "value": "u=99", "domain": ".x.com", "path": "/", "expires": exp, "httpOnly": False, "secure": True},
    ]


# --- 3.1 ---
@pytest.mark.asyncio
async def test_3_1_type_redacts_text_in_run_steps_and_sse(tmp_path) -> None:
    html = tmp_path / "input.html"
    html.write_text(
        '<html><body><label for="f">Note</label><input id="f" type="text" /></body></html>',
        encoding="utf-8",
    )
    repo = MemoryRunRepository()
    run = repo.create_run(RunRecord(framework="adk", model_version="test", objective="3.1"))
    bus = RunEventBus()
    secret = "MY_SUPER_SECRET_PASSWORD_98765"

    async with BrowserSession(headless=True) as session:
        inst = InstrumentedToolSurface(
            UniversalToolSurface(session), run_id=run.id, repo=repo, event_bus=bus
        )
        await inst.goto(html.as_uri())
        obs = await inst.observe()
        box = next(e for e in obs.elements if e.role == "textbox")
        await inst.type(box.ref, secret)

    step = repo.list_steps(run.id)[-1]
    assert step.tool == "type"
    serialized = json.dumps(step.model_dump(mode="json"))
    assert secret not in serialized, f"Raw typed text leaked into run_steps: {serialized}"
    assert step.args.get("length") == len(secret)
    assert "redacted" in str(step.args.get("text", "")).lower()


# --- 3.2 ---
@pytest.mark.asyncio
async def test_3_2_observe_redacts_password_and_secret_field_values(tmp_path) -> None:
    html = tmp_path / "pw.html"
    html.write_text(
        """<html><body>
          <label for="pw">Password</label>
          <input id="pw" type="password" value="UltraSecretPass!123" />
          <label for="tok">API Token</label>
          <input id="tok" type="text" value="tok_live_SECRET_999" />
          <label for="pub">Search</label>
          <input id="pub" type="text" value="public query" />
        </body></html>""",
        encoding="utf-8",
    )
    repo = MemoryRunRepository()
    run = repo.create_run(RunRecord(framework="adk", model_version="test", objective="3.2"))

    async with BrowserSession(headless=True) as session:
        inst = InstrumentedToolSurface(
            UniversalToolSurface(session), run_id=run.id, repo=repo, event_bus=RunEventBus()
        )
        await inst.goto(html.as_uri())
        await inst.observe()

    obs_step = repo.list_steps(run.id)[-1]
    formatted = str(obs_step.detail.get("formatted", ""))
    assert "UltraSecretPass!123" not in formatted, f"Password value leaked into observe step:\n{formatted}"
    assert "tok_live_SECRET_999" not in formatted, f"Secret token value leaked into observe step:\n{formatted}"
    assert "public query" in formatted


# --- 3.3 ---
def test_3_3_foreign_origins_rejected_by_validation() -> None:
    state = {
        "cookies": _x_cookies_with_secret("valid_auth"),
        "origins": [
            {"origin": "https://evil.example.com", "localStorage": [{"name": "k", "value": "v"}]}
        ],
    }
    with pytest.raises(CookieValidationError, match="origin|allowlist"):
        validate_and_normalize_storage_state("x", state)


# --- 3.4a ---
@pytest.mark.asyncio
async def test_3_4_known_cookie_value_absent_from_logs_and_record_after_run(
    monkeypatch, caplog, local_fixture_url: str
) -> None:
    secret_cookie = "SUPER_SECRET_COOKIE_VALUE_XYZ987"
    monkeypatch.setenv("TERMINATOR_ENCRYPTION_KEY", Fernet.generate_key().decode("ascii"))
    caplog.set_level(logging.DEBUG)

    async def _probe_ok(platform: str, state: dict) -> HealthProbeResult:
        return HealthProbeResult(ok=True, handle="@owner", final_url="https://x.com/home")

    class _NoopAgent(AgentRunner):
        framework = "adk"
        model_version = "noop-3.4"

        async def run(self, *, objective: str, tools: InstrumentedToolSurface, emit_message: EmitMessageFn) -> AgentRunResult:
            await tools.goto(local_fixture_url)
            await tools.observe()
            return AgentRunResult(summary="ok")

    repo = MemoryRunRepository()
    app = create_app(repo=repo, probe_fn=_probe_ok, agent_factory={"adk": _NoopAgent()})
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        conn = await client.post(
            "/api/accounts/x/connect/paste",
            json={"storage_state": {"cookies": _x_cookies_with_secret(secret_cookie), "origins": []}},
        )
        assert conn.status_code == 200
        # 3.4c: connect endpoint MUST NOT echo its payload.
        assert secret_cookie not in conn.text

        created = await client.post(
            "/api/runs",
            json={"objective": "check my posts on X", "framework": "adk"},
        )
        assert created.status_code == 201
        run_id = created.json()["id"]
        import asyncio
        for _ in range(50):
            detail = (await client.get(f"/api/runs/{run_id}")).json()
            if detail["run"]["status"] in ("completed", "failed"):
                break
            await asyncio.sleep(0.05)

    assert secret_cookie not in caplog.text
    assert secret_cookie not in json.dumps(detail)


# --- 3.4b ---
def test_3_4_recordings_and_fixtures_contain_no_token_shaped_strings() -> None:
    patterns = (
        re.compile(r"AIza[0-9A-Za-z\-_]{20,}"),
        re.compile(r"sb_secret_[0-9A-Za-z\-_]{10,}"),
        re.compile(r"eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}"),
        re.compile(r"gAAAAA[A-Za-z0-9_\-=]{20,}"),
    )
    targets: list[Path] = []
    for folder in (ROOT / "bench" / "recordings", ROOT / "fixtures"):
        if folder.exists():
            targets.extend(p for p in folder.rglob("*") if p.is_file())
    assert targets, "No recordings/fixtures found to scan"
    for path in targets:
        text = path.read_text(encoding="utf-8", errors="ignore")
        for pat in patterns:
            m = pat.search(text)
            assert m is None, f"Token-shaped string found in {path}: {m.group(0)[:24]}..."


# --- 3.4c ---
@pytest.mark.asyncio
async def test_3_4_connect_paste_does_not_echo_payload_on_error(monkeypatch) -> None:
    secret_cookie = "ECHO_LEAK_SENTINEL_112233"
    monkeypatch.setenv("TERMINATOR_ENCRYPTION_KEY", Fernet.generate_key().decode("ascii"))
    app = create_app(repo=MemoryRunRepository())
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # Missing required cookie 'twid' triggers 400 validation error.
        bad = await client.post(
            "/api/accounts/x/connect/paste",
            json={"storage_state": {"cookies": _x_cookies_with_secret(secret_cookie)[:2], "origins": []}},
        )
        assert bad.status_code == 400
        assert secret_cookie not in bad.text


# --- 3.5 ---
@pytest.mark.asyncio
async def test_3_5_screenshot_is_not_persisted_to_disk_or_run_steps(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    repo = MemoryRunRepository()
    run = repo.create_run(RunRecord(framework="adk", model_version="test", objective="3.5"))
    html = tmp_path / "shot.html"
    html.write_text("<html><body><h1>Shot</h1></body></html>", encoding="utf-8")

    async with BrowserSession(headless=True) as session:
        inst = InstrumentedToolSurface(
            UniversalToolSurface(session), run_id=run.id, repo=repo, event_bus=RunEventBus()
        )
        await inst.goto(html.as_uri())
        await inst.screenshot()

    pngs = list(tmp_path.rglob("*.png"))
    assert pngs == [], f"Screenshot was written to disk by default: {pngs}"
    step = repo.list_steps(run.id)[-1]
    assert "data_base64" not in step.detail
