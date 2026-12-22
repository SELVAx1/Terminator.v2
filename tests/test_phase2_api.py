"""Phase 2 tests: persistence/migrations, run record, step log, fake agent, SSE streaming."""

from __future__ import annotations

import json
from datetime import timedelta

import httpx
import pytest
from cryptography.fernet import Fernet

from backend.api.app import create_app
from backend.db.crypto import EncryptionKeyError, decrypt_session_state, encrypt_session_state
from backend.db.migrations import apply_migrations_to_connection, discover_migrations
from backend.db.models import (
    AccountRecord,
    ApprovalRecord,
    RunRecord,
    utc_now,
)
from backend.db.repository import (
    MemoryRunRepository,
    SupabaseConfigError,
    SupabaseRepository,
)


class _FakeCursor:
    def __init__(self, state: dict) -> None:
        self._state = state
        self._rows = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql: str, params=None):
        sql_s = " ".join(sql.split())
        self._state["executed"].append((sql_s, params))
        if sql_s.startswith("SELECT version, checksum FROM schema_migrations"):
            self._rows = [(v, c) for v, c in sorted(self._state["migrations"].items())]
        elif sql_s.startswith("INSERT INTO schema_migrations"):
            ver, _name, checksum = params
            self._state["migrations"][ver] = checksum

    def fetchall(self):
        return list(self._rows)


class _FakeConn:
    def __init__(self) -> None:
        self.state = {"executed": [], "migrations": {}, "commits": 0}

    def cursor(self):
        return _FakeCursor(self.state)

    def commit(self):
        self.state["commits"] += 1


def test_migration_runner_records_versions_and_detects_checksum_drift() -> None:
    migs = discover_migrations()
    assert len(migs) >= 1
    assert migs[0].version == "0001"
    for table in ("accounts", "runs", "run_steps", "approvals", "results"):
        assert f"CREATE TABLE IF NOT EXISTS {table}" in migs[0].sql

    conn = _FakeConn()
    first = apply_migrations_to_connection(conn)
    assert first == [f"{m.version}_{m.name}" for m in migs]
    assert conn.state["migrations"][migs[0].version] == migs[0].checksum

    # Idempotent re-run applies nothing.
    second = apply_migrations_to_connection(conn)
    assert second == []

    # Tampered checksum raises loudly.
    conn.state["migrations"][migs[0].version] = "deadbeef"
    with pytest.raises(RuntimeError, match="Checksum mismatch"):
        apply_migrations_to_connection(conn)


def test_supabase_repository_fails_loudly_without_credentials(monkeypatch) -> None:
    monkeypatch.delenv("SUPABASE_URL", raising=False)
    monkeypatch.delenv("SUPABASE_SERVICE_ROLE_KEY", raising=False)
    monkeypatch.delenv("SUPABASE_KEY", raising=False)
    with pytest.raises(SupabaseConfigError, match="SUPABASE_URL"):
        SupabaseRepository()


def test_session_state_encryption_roundtrip(monkeypatch) -> None:
    monkeypatch.delenv("TERMINATOR_ENCRYPTION_KEY", raising=False)
    with pytest.raises(EncryptionKeyError):
        encrypt_session_state({"cookies": []})

    key = Fernet.generate_key().decode("ascii")
    payload = {"cookies": [{"name": "sid", "value": "secret-token"}], "origins": []}
    blob = encrypt_session_state(payload, key=key)
    assert b"secret-token" not in blob
    assert decrypt_session_state(blob, key=key) == payload


def test_approval_single_use_and_expiry_rules() -> None:
    repo = MemoryRunRepository()
    run = repo.create_run(RunRecord(framework="fake", model_version="v1", objective="test"))
    approval = repo.create_approval(
        ApprovalRecord(
            run_id=run.id,
            action="remove",
            targets=[{"url": "https://example.invalid/p/1", "platform": "demo", "description": "p1"}],
            expires_at=utc_now() + timedelta(minutes=5),
        )
    )
    consumed = repo.consume_approval_atomically(approval.id, "approved")
    assert consumed.decision == "approved"
    assert consumed.consumed_at is not None

    with pytest.raises(RuntimeError, match="already been consumed"):
        repo.consume_approval_atomically(approval.id, "approved")

    expired = repo.create_approval(
        ApprovalRecord(
            run_id=run.id,
            action="remove",
            targets=[{"url": "https://example.invalid/p/2", "platform": "demo", "description": "p2"}],
            expires_at=utc_now() - timedelta(seconds=1),
        )
    )
    with pytest.raises(RuntimeError, match="expired"):
        repo.consume_approval_atomically(expired.id, "approved")


@pytest.mark.asyncio
async def test_phase2_api_fake_agent_run_steps_and_sse(local_fixture_url: str) -> None:
    repo = MemoryRunRepository()
    repo.upsert_account(
        AccountRecord(platform="demo-local", label="throwaway@local", status="connected"),
        encrypted_session_state=b"opaque-ciphertext",
    )
    app = create_app(repo=repo, default_demo_url=local_fixture_url)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # Health explicitly reveals memory backend and unimplemented arms.
        h = await client.get("/api/health")
        assert h.status_code == 200
        h_json = h.json()
        assert h_json["storage_backend"] == "memory"
        assert h_json["frameworks"]["fake"]["implemented"] is True
        assert h_json["frameworks"]["adk"]["implemented"] is True
        assert h_json["frameworks"]["agent_framework"]["implemented"] is True

        # Accounts always return the 4 canonical platforms and never expose encrypted blobs.
        acc = (await client.get("/api/accounts")).json()["accounts"]
        assert [a["platform"] for a in acc] == ["x", "instagram", "facebook", "reddit"]
        for row in acc:
            assert "encrypted_session_state" not in row

        # Requesting an unknown framework fails loudly with 422 validation error.
        bad = await client.post("/api/runs", json={"objective": "test", "framework": "nonexistent_arm"})
        assert bad.status_code == 422

        # Start fake agent run.
        created = await client.post(
            "/api/runs",
            json={"objective": "Inspect the local test page", "framework": "fake"},
        )
        assert created.status_code == 201
        run = created.json()
        assert run["framework"] == "fake"

        # Consume SSE stream until 'done'.
        events: list[tuple[str, dict]] = []
        async with client.stream("GET", f"/api/runs/{run['id']}/events") as resp:
            assert resp.status_code == 200
            current_event = None
            async for line in resp.aiter_lines():
                if line.startswith("event: "):
                    current_event = line[7:].strip()
                elif line.startswith("data: ") and current_event:
                    events.append((current_event, json.loads(line[6:])))
                    if current_event == "done":
                        break
                    current_event = None

        step_events = [data for ev, data in events if ev == "step"]
        assert [s["tool"] for s in step_events] == ["goto", "observe"]
        assert step_events[0]["step_index"] == 1
        assert step_events[1]["step_index"] == 2
        assert step_events[1]["detail"]["element_count"] > 10
        assert any(ev == "done" and data["status"] == "completed" for ev, data in events)

        # Persisted run record and step log match the stream.
        detail = (await client.get(f"/api/runs/{run['id']}")).json()
        assert detail["run"]["status"] == "completed"
        assert detail["run"]["totals"]["tool_calls"] == 2
        assert [s["tool"] for s in detail["steps"]] == ["goto", "observe"]
