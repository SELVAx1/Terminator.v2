"""Tests for persisted step_budget on continue_run, asking for platform, and persisting platform binding."""

from __future__ import annotations

import asyncio
from datetime import timedelta

import httpx
import pytest
from cryptography.fernet import Fernet

from backend.agents.base import AgentRunner, AgentRunResult, EmitMessageFn
from backend.agents.instrumented_tools import InstrumentedToolSurface
from backend.api import app as app_module
from backend.api.app import _detect_platform_from_objective, create_app
from backend.db.crypto import encrypt_session_state
from backend.db.models import AccountRecord, RunRecord, RunStepRecord, utc_now
from backend.db.repository import MemoryRunRepository


@pytest.mark.asyncio
async def test_continue_run_persists_expanded_step_budget_and_clears_prior_error(tmp_path) -> None:
    page = tmp_path / "p.html"
    page.write_text("<html><body><p>ok</p></body></html>", encoding="utf-8")
    calls = 0

    class _FailOnceThenOkAgent(AgentRunner):
        framework = "adk"
        model_version = "budget-test"

        async def run(
            self, *, objective: str, tools: InstrumentedToolSurface, emit_message: EmitMessageFn
        ) -> AgentRunResult:
            nonlocal calls
            calls += 1
            await tools.goto(page.as_uri())
            if calls == 1:
                raise RuntimeError("transient error")
            return AgentRunResult(summary="done", tokens_in=0, tokens_out=0)

    repo = MemoryRunRepository()
    app = create_app(repo=repo, agent_factory={"adk": _FailOnceThenOkAgent()})
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        created = await client.post("/api/runs", json={"objective": "first", "framework": "adk", "step_budget": 10})
        run_id = created.json()["id"]
        for _ in range(80):
            d1 = (await client.get(f"/api/runs/{run_id}")).json()
            if d1["run"]["status"] == "failed":
                break
            await asyncio.sleep(0.05)
        assert d1["run"]["status"] == "failed"
        assert d1["run"]["error_message"]
        assert len(d1["steps"]) == 1

        cont = await client.post(
            f"/api/runs/{run_id}/continue",
            json={"message": "try again", "step_budget": 40},
        )
        assert cont.status_code == 200
        assert cont.json()["step_budget"] == 41
        assert cont.json()["error_message"] is None

        for _ in range(80):
            d2 = (await client.get(f"/api/runs/{run_id}")).json()
            if d2["run"]["status"] == "completed":
                break
            await asyncio.sleep(0.05)
        assert d2["run"]["status"] == "completed"
        assert d2["run"]["step_budget"] == 41
        assert d2["run"]["error_message"] is None


@pytest.mark.asyncio
async def test_unmentioned_platform_asks_user_instead_of_guessing_x_and_persists_followup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TERMINATOR_ENCRYPTION_KEY", Fernet.generate_key().decode("ascii"))
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-not-used")
    monkeypatch.setattr(app_module, "_module_installed", lambda name: True)

    launched = False

    class _FakeAdk(AgentRunner):
        framework = "adk"
        model_version = "ask-platform-test"

        async def run(
            self, *, objective: str, tools: InstrumentedToolSurface, emit_message: EmitMessageFn
        ) -> AgentRunResult:
            nonlocal launched
            launched = True
            return AgentRunResult(summary="ok", tokens_in=0, tokens_out=0)

    monkeypatch.setattr(app_module, "AdkAgentRunner", _FakeAdk)

    repo = MemoryRunRepository()
    x_ct = encrypt_session_state(
        {"cookies": [{"name": "auth_token", "value": "tok", "domain": ".x.com", "path": "/"}], "origins": []}
    )
    ig_ct = encrypt_session_state(
        {"cookies": [{"name": "sessionid", "value": "sid", "domain": ".instagram.com", "path": "/"}], "origins": []}
    )
    repo.upsert_account(
        AccountRecord(
            platform="x",
            label="X",
            status="connected",
            expiry=utc_now() + timedelta(days=30),
        ),
        encrypted_session_state=x_ct,
    )
    ig_acc = repo.upsert_account(
        AccountRecord(
            platform="instagram",
            label="Instagram",
            status="connected",
            expiry=utc_now() + timedelta(days=30),
        ),
        encrypted_session_state=ig_ct,
    )

    app = create_app(repo=repo)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        r1 = await client.post(
            "/api/runs",
            json={"objective": "delete my posts, comments, likes", "framework": "adk"},
        )
        assert r1.status_code == 201
        body = r1.json()
        assert body["platform"] is None
        assert body["account_id"] is None
        assert body["status"] == "completed"
        assert launched is False

        detail = (await client.get(f"/api/runs/{body['id']}")).json()
        assistant_msgs = [m["text"] for m in detail["messages"] if m["role"] == "assistant"]
        assert assistant_msgs
        assert "which platform" in assistant_msgs[0].lower()
        assert "X" in assistant_msgs[0]
        assert "Instagram" in assistant_msgs[0]

        # Follow-up "continue" still without a platform asks again without launching.
        r2 = await client.post(f"/api/runs/{body['id']}/continue", json={"message": "continue"})
        assert r2.status_code == 200
        assert launched is False

        # Follow-up naming Instagram persists platform + account_id onto the RunRecord.
        r3 = await client.post(f"/api/runs/{body['id']}/continue", json={"message": "in instagram"})
        assert r3.status_code == 200
        assert r3.json()["platform"] == "instagram"
        assert r3.json()["account_id"] == ig_acc.id
        for _ in range(160):
            d3 = (await client.get(f"/api/runs/{body['id']}")).json()
            if d3["run"]["status"] in ("completed", "failed", "stopped", "timeout"):
                break
            await asyncio.sleep(0.05)
        assert d3["run"]["status"] == "completed", f"unexpected status={d3['run']['status']} err={d3['run'].get('error_message')}"
        assert launched is True
        assert d3["run"]["platform"] == "instagram"
        assert d3["run"]["account_id"] == ig_acc.id


def test_detect_platform_word_boundaries() -> None:
    assert _detect_platform_from_objective("x") == "x"
    assert _detect_platform_from_objective("on x") == "x"
    assert _detect_platform_from_objective("in x") == "x"
    assert _detect_platform_from_objective("in instagram") == "instagram"
    assert _detect_platform_from_objective("delete my posts, comments, likes") is None
