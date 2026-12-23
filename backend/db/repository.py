"""Repository interface with Supabase implementation and explicit in-memory dev/test store."""

from __future__ import annotations

import os
import threading
from abc import ABC, abstractmethod
from datetime import datetime
from typing import Any

from backend.db.models import (
    AccountRecord,
    ApprovalDecision,
    ApprovalRecord,
    ResultRecord,
    RunRecord,
    RunStatus,
    RunStepRecord,
    utc_now,
)


class SupabaseConfigError(RuntimeError):
    """Raised loudly when Supabase credentials are missing or invalid."""


class RunRepository(ABC):
    """Explicit CRUD boundary for accounts, runs, run_steps, approvals, and results."""

    backend_name: str

    def verify_schema(self) -> None:
        """Verify required tables are present and accessible; raise RuntimeError naming the table."""
        return None

    @abstractmethod
    def list_accounts(self) -> list[AccountRecord]: ...

    @abstractmethod
    def upsert_account(
        self,
        account: AccountRecord,
        *,
        encrypted_session_state: bytes | None = None,
    ) -> AccountRecord: ...

    @abstractmethod
    def get_account_by_platform(self, platform: str) -> AccountRecord | None: ...

    @abstractmethod
    def get_account_by_id(self, account_id: str) -> AccountRecord | None: ...

    @abstractmethod
    def get_account_encrypted_state(self, platform: str) -> bytes | None: ...

    @abstractmethod
    def delete_account_session(self, platform: str) -> None: ...

    @abstractmethod
    def increment_account_daily_actions(self, platform: str, delta: int = 1) -> int: ...

    @abstractmethod
    def reserve_daily_actions(self, account_id: str, delta: int = 1) -> bool: ...

    @abstractmethod
    def release_daily_actions(self, account_id: str, delta: int = 1) -> None: ...

    @abstractmethod
    def create_extension_code(
        self, code: str, platform: str, expires_at: datetime, *, session_id: str | None = None
    ) -> dict[str, Any]: ...

    @abstractmethod
    def consume_extension_code_atomically(
        self, code: str, platform: str, *, session_id: str | None = None
    ) -> dict[str, Any]: ...

    @abstractmethod
    def create_run(self, run: RunRecord) -> RunRecord: ...

    @abstractmethod
    def get_run(self, run_id: str) -> RunRecord | None: ...

    @abstractmethod
    def list_runs(self, *, limit: int = 50) -> list[RunRecord]: ...

    @abstractmethod
    def update_run_status(
        self,
        run_id: str,
        status: RunStatus,
        *,
        finished_at: datetime | None = None,
        totals: dict[str, Any] | None = None,
        error_message: str | None = None,
        step_budget: int | None = None,
        clear_error: bool = False,
        platform: str | None = None,
        account_id: str | None = None,
    ) -> RunRecord: ...

    @abstractmethod
    def append_step(self, step: RunStepRecord) -> RunStepRecord: ...

    @abstractmethod
    def list_steps(self, run_id: str) -> list[RunStepRecord]: ...

    @abstractmethod
    def create_approval(self, approval: ApprovalRecord) -> ApprovalRecord: ...

    @abstractmethod
    def get_approval(self, approval_id: str) -> ApprovalRecord | None: ...

    @abstractmethod
    def list_approvals(self, run_id: str) -> list[ApprovalRecord]: ...

    @abstractmethod
    def consume_approval_atomically(
        self,
        approval_id: str,
        decision: ApprovalDecision,
    ) -> ApprovalRecord: ...

    @abstractmethod
    def record_result(self, result: ResultRecord) -> ResultRecord: ...

    @abstractmethod
    def list_results(self, run_id: str) -> list[ResultRecord]: ...


class MemoryRunRepository(RunRepository):
    """In-memory repository strictly for automated tests and pre-Supabase local demos.

    The API and UI loudly display backend_name='memory' so it is never mistaken for Supabase.
    """

    backend_name = "memory"

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._accounts: dict[str, AccountRecord] = {}
        self._account_blobs: dict[str, bytes] = {}
        self._extension_codes: dict[str, dict[str, Any]] = {}
        self._runs: dict[str, RunRecord] = {}
        self._steps: dict[str, list[RunStepRecord]] = {}
        self._approvals: dict[str, ApprovalRecord] = {}
        self._results: dict[str, list[ResultRecord]] = {}

    def list_accounts(self) -> list[AccountRecord]:
        return sorted(self._accounts.values(), key=lambda a: a.platform)

    def upsert_account(
        self,
        account: AccountRecord,
        *,
        encrypted_session_state: bytes | None = None,
    ) -> AccountRecord:
        platform = account.platform.lower()
        existing = self.get_account_by_platform(platform)
        if existing is not None and existing.id != account.id:
            self._accounts.pop(existing.id, None)
            old_blob = self._account_blobs.pop(existing.id, None)
            if encrypted_session_state is None and old_blob is not None:
                encrypted_session_state = old_blob
        saved = account.model_copy(update={"platform": platform, "updated_at": utc_now()})
        self._accounts[saved.id] = saved
        if encrypted_session_state is not None:
            self._account_blobs[saved.id] = encrypted_session_state
        return saved.model_copy(deep=True)

    def get_account_by_platform(self, platform: str) -> AccountRecord | None:
        key = platform.lower()
        for acc in self._accounts.values():
            if acc.platform.lower() == key:
                return acc.model_copy(deep=True)
        return None

    def get_account_by_id(self, account_id: str) -> AccountRecord | None:
        rec = self._accounts.get(account_id)
        return rec.model_copy(deep=True) if rec else None

    def get_account_encrypted_state(self, platform: str) -> bytes | None:
        acc = self.get_account_by_platform(platform)
        if acc is None:
            return None
        return self._account_blobs.get(acc.id)

    def delete_account_session(self, platform: str) -> None:
        acc = self.get_account_by_platform(platform)
        if acc is not None:
            self._accounts.pop(acc.id, None)
            self._account_blobs.pop(acc.id, None)

    def increment_account_daily_actions(self, platform: str, delta: int = 1) -> int:
        with self._lock:
            acc = self.get_account_by_platform(platform)
            if acc is None:
                return 0
            today = utc_now().date().isoformat()
            count = (acc.daily_action_count if acc.daily_action_date == today else 0) + delta
            self._accounts[acc.id] = acc.model_copy(
                update={"daily_action_count": count, "daily_action_date": today, "updated_at": utc_now()}
            )
            return count

    def reserve_daily_actions(self, account_id: str, delta: int = 1) -> bool:
        with self._lock:
            acc = self._accounts.get(account_id)
            if acc is None:
                return True
            today = utc_now().date().isoformat()
            used = acc.daily_action_count if acc.daily_action_date == today else 0
            if used + delta > acc.daily_action_limit:
                return False
            self._accounts[acc.id] = acc.model_copy(
                update={
                    "daily_action_count": used + delta,
                    "daily_action_date": today,
                    "updated_at": utc_now(),
                }
            )
            return True

    def release_daily_actions(self, account_id: str, delta: int = 1) -> None:
        with self._lock:
            acc = self._accounts.get(account_id)
            if acc is None:
                return
            today = utc_now().date().isoformat()
            used = acc.daily_action_count if acc.daily_action_date == today else 0
            self._accounts[acc.id] = acc.model_copy(
                update={
                    "daily_action_count": max(0, used - delta),
                    "daily_action_date": today,
                    "updated_at": utc_now(),
                }
            )

    def create_extension_code(
        self, code: str, platform: str, expires_at: datetime, *, session_id: str | None = None
    ) -> dict[str, Any]:
        rec = {
            "code": code,
            "platform": platform.lower(),
            "session_id": session_id,
            "minted_at": utc_now().isoformat(),
            "expires_at": expires_at.isoformat(),
            "consumed_at": None,
        }
        self._extension_codes[code] = rec
        return dict(rec)

    def consume_extension_code_atomically(
        self, code: str, platform: str, *, session_id: str | None = None
    ) -> dict[str, Any]:
        rec = self._extension_codes.get(code)
        if rec is None:
            raise KeyError("Invalid extension pairing code.")
        if rec["platform"] != platform.lower():
            raise RuntimeError(f"Pairing code is for '{rec['platform']}', not '{platform.lower()}'.")
        if rec.get("session_id") is not None and rec["session_id"] != session_id:
            raise RuntimeError("Extension pairing code belongs to a different browser session.")
        if rec["consumed_at"] is not None:
            raise RuntimeError("Extension pairing code has already been used.")
        now = utc_now()
        exp = datetime.fromisoformat(rec["expires_at"])
        if now >= exp:
            raise RuntimeError("Extension pairing code has expired.")
        rec["consumed_at"] = now.isoformat()
        return dict(rec)

    def create_run(self, run: RunRecord) -> RunRecord:
        self._runs[run.id] = run.model_copy(deep=True)
        self._steps.setdefault(run.id, [])
        self._results.setdefault(run.id, [])
        return self._runs[run.id].model_copy(deep=True)

    def get_run(self, run_id: str) -> RunRecord | None:
        rec = self._runs.get(run_id)
        return rec.model_copy(deep=True) if rec else None

    def list_runs(self, *, limit: int = 50) -> list[RunRecord]:
        ordered = sorted(self._runs.values(), key=lambda r: r.started_at, reverse=True)
        return [r.model_copy(deep=True) for r in ordered[:limit]]

    def update_run_status(
        self,
        run_id: str,
        status: RunStatus,
        *,
        finished_at: datetime | None = None,
        totals: dict[str, Any] | None = None,
        error_message: str | None = None,
        step_budget: int | None = None,
        clear_error: bool = False,
        platform: str | None = None,
        account_id: str | None = None,
    ) -> RunRecord:
        rec = self._runs.get(run_id)
        if rec is None:
            raise KeyError(f"Unknown run_id: {run_id}")
        updates: dict[str, Any] = {"status": status}
        if clear_error:
            updates["error_message"] = None
            updates["finished_at"] = None
        if finished_at is not None:
            updates["finished_at"] = finished_at
        if totals is not None:
            updates["totals"] = dict(totals)
        if error_message is not None:
            updates["error_message"] = error_message
        if step_budget is not None:
            updates["step_budget"] = step_budget
        if platform is not None:
            updates["platform"] = platform
        if account_id is not None:
            updates["account_id"] = account_id
        updated = rec.model_copy(update=updates)
        self._runs[run_id] = updated
        return updated.model_copy(deep=True)

    def append_step(self, step: RunStepRecord) -> RunStepRecord:
        if step.run_id not in self._runs:
            raise KeyError(f"Unknown run_id: {step.run_id}")
        steps = self._steps.setdefault(step.run_id, [])
        copy = step.model_copy(deep=True)
        steps.append(copy)
        return copy.model_copy(deep=True)

    def list_steps(self, run_id: str) -> list[RunStepRecord]:
        return [s.model_copy(deep=True) for s in sorted(self._steps.get(run_id, []), key=lambda s: s.step_index)]

    def create_approval(self, approval: ApprovalRecord) -> ApprovalRecord:
        if approval.run_id not in self._runs:
            raise KeyError(f"Unknown run_id: {approval.run_id}")
        copy = approval.model_copy(deep=True)
        self._approvals[copy.id] = copy
        return copy.model_copy(deep=True)

    def get_approval(self, approval_id: str) -> ApprovalRecord | None:
        rec = self._approvals.get(approval_id)
        return rec.model_copy(deep=True) if rec else None

    def list_approvals(self, run_id: str) -> list[ApprovalRecord]:
        matches = [a for a in self._approvals.values() if a.run_id == run_id]
        return [a.model_copy(deep=True) for a in sorted(matches, key=lambda a: a.minted_at)]

    def consume_approval_atomically(
        self,
        approval_id: str,
        decision: ApprovalDecision,
    ) -> ApprovalRecord:
        rec = self._approvals.get(approval_id)
        if rec is None:
            raise KeyError(f"Unknown approval_id: {approval_id}")
        if rec.consumed_at is not None or rec.decision is not None:
            raise RuntimeError(f"Approval {approval_id} has already been consumed (decision={rec.decision}).")
        now = utc_now()
        if now >= rec.expires_at:
            expired = rec.model_copy(update={"consumed_at": now, "decision": "expired"})
            self._approvals[approval_id] = expired
            raise RuntimeError(f"Approval {approval_id} has expired.")
        consumed = rec.model_copy(update={"consumed_at": now, "decision": decision})
        self._approvals[approval_id] = consumed
        return consumed.model_copy(deep=True)

    def record_result(self, result: ResultRecord) -> ResultRecord:
        copy = result.model_copy(deep=True)
        self._results.setdefault(result.run_id, []).append(copy)
        return copy.model_copy(deep=True)

    def list_results(self, run_id: str) -> list[ResultRecord]:
        return [r.model_copy(deep=True) for r in self._results.get(run_id, [])]


class SupabaseRepository(RunRepository):
    """Supabase REST repository targeting the schema in migrations/0001_initial_schema.sql."""

    backend_name = "supabase"

    def __init__(self, url: str | None = None, key: str | None = None) -> None:
        self._url = url or os.environ.get("SUPABASE_URL")
        self._key = key or os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or os.environ.get("SUPABASE_KEY")
        if not self._url or not self._key:
            raise SupabaseConfigError(
                "Supabase repository requires SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY (or SUPABASE_KEY)."
            )
        from supabase import create_client

        self._client = create_client(self._url, self._key)

    def verify_schema(self) -> None:
        required_tables = (
            "schema_migrations",
            "accounts",
            "runs",
            "run_steps",
            "approvals",
            "results",
            "extension_codes",
        )
        for table in required_tables:
            try:
                self._client.table(table).select("*").limit(0).execute()
            except Exception as exc:
                raise RuntimeError(
                    f"Schema check failed for table '{table}': {exc}"
                ) from exc

    def list_accounts(self) -> list[AccountRecord]:
        res = (
            self._client.table("accounts")
            .select(
                "id,platform,label,handle,expiry,status,daily_action_count,"
                "daily_action_date,daily_action_limit,last_error,created_at,updated_at"
            )
            .order("platform")
            .execute()
        )
        return [AccountRecord.model_validate(row) for row in (res.data or [])]

    def upsert_account(
        self,
        account: AccountRecord,
        *,
        encrypted_session_state: bytes | None = None,
    ) -> AccountRecord:
        payload = account.model_dump(mode="json")
        payload["platform"] = account.platform.lower()
        if encrypted_session_state is not None:
            payload["encrypted_session_state"] = "\\x" + encrypted_session_state.hex()
        res = self._client.table("accounts").upsert(payload, on_conflict="platform").execute()
        row = res.data[0]
        row.pop("encrypted_session_state", None)
        return AccountRecord.model_validate(row)

    def get_account_by_platform(self, platform: str) -> AccountRecord | None:
        res = (
            self._client.table("accounts")
            .select(
                "id,platform,label,handle,expiry,status,daily_action_count,"
                "daily_action_date,daily_action_limit,last_error,created_at,updated_at"
            )
            .eq("platform", platform.lower())
            .limit(1)
            .execute()
        )
        if not res.data:
            return None
        return AccountRecord.model_validate(res.data[0])

    def get_account_by_id(self, account_id: str) -> AccountRecord | None:
        res = (
            self._client.table("accounts")
            .select(
                "id,platform,label,handle,expiry,status,daily_action_count,"
                "daily_action_date,daily_action_limit,last_error,created_at,updated_at"
            )
            .eq("id", account_id)
            .limit(1)
            .execute()
        )
        if not res.data:
            return None
        return AccountRecord.model_validate(res.data[0])

    def get_account_encrypted_state(self, platform: str) -> bytes | None:
        res = (
            self._client.table("accounts")
            .select("encrypted_session_state")
            .eq("platform", platform.lower())
            .limit(1)
            .execute()
        )
        if not res.data:
            return None
        raw = res.data[0].get("encrypted_session_state")
        if raw is None:
            return None
        if isinstance(raw, bytes):
            return raw
        if isinstance(raw, str) and raw.startswith("\\x"):
            return bytes.fromhex(raw[2:])
        return str(raw).encode("utf-8")

    def delete_account_session(self, platform: str) -> None:
        self._client.table("accounts").delete().eq("platform", platform.lower()).execute()

    def increment_account_daily_actions(self, platform: str, delta: int = 1) -> int:
        res = self._client.rpc(
            "increment_daily_actions", {"p_platform": platform.lower(), "p_delta": delta}
        ).execute()
        return int(res.data) if res.data is not None else 0

    def reserve_daily_actions(self, account_id: str, delta: int = 1) -> bool:
        res = self._client.rpc(
            "reserve_daily_actions", {"p_account_id": account_id, "p_delta": delta}
        ).execute()
        return bool(res.data)

    def release_daily_actions(self, account_id: str, delta: int = 1) -> None:
        self._client.rpc(
            "release_daily_actions", {"p_account_id": account_id, "p_delta": delta}
        ).execute()

    def create_extension_code(
        self, code: str, platform: str, expires_at: datetime, *, session_id: str | None = None
    ) -> dict[str, Any]:
        payload = {
            "code": code,
            "platform": platform.lower(),
            "session_id": session_id,
            "minted_at": utc_now().isoformat(),
            "expires_at": expires_at.isoformat(),
        }
        res = self._client.table("extension_codes").insert(payload).execute()
        return dict(res.data[0])

    def consume_extension_code_atomically(
        self, code: str, platform: str, *, session_id: str | None = None
    ) -> dict[str, Any]:
        now = utc_now()
        query = (
            self._client.table("extension_codes")
            .update({"consumed_at": now.isoformat()})
            .eq("code", code)
            .eq("platform", platform.lower())
            .is_("consumed_at", "null")
            .gt("expires_at", now.isoformat())
        )
        if session_id is not None:
            query = query.eq("session_id", session_id)
        res = query.execute()
        if not res.data:
            existing = self._client.table("extension_codes").select("*").eq("code", code).limit(1).execute()
            if not existing.data:
                raise KeyError("Invalid extension pairing code.")
            row = existing.data[0]
            if row["platform"] != platform.lower():
                raise RuntimeError(f"Pairing code is for '{row['platform']}', not '{platform.lower()}'.")
            if row.get("session_id") is not None and row["session_id"] != session_id:
                raise RuntimeError("Extension pairing code belongs to a different browser session.")
            if row.get("consumed_at") is not None:
                raise RuntimeError("Extension pairing code has already been used.")
            raise RuntimeError("Extension pairing code has expired.")
        return dict(res.data[0])

    def create_run(self, run: RunRecord) -> RunRecord:
        res = self._client.table("runs").insert(run.model_dump(mode="json")).execute()
        return RunRecord.model_validate(res.data[0])

    def get_run(self, run_id: str) -> RunRecord | None:
        res = self._client.table("runs").select("*").eq("id", run_id).limit(1).execute()
        if not res.data:
            return None
        return RunRecord.model_validate(res.data[0])

    def list_runs(self, *, limit: int = 50) -> list[RunRecord]:
        res = (
            self._client.table("runs")
            .select("*")
            .order("started_at", desc=True)
            .limit(limit)
            .execute()
        )
        return [RunRecord.model_validate(row) for row in (res.data or [])]

    def update_run_status(
        self,
        run_id: str,
        status: RunStatus,
        *,
        finished_at: datetime | None = None,
        totals: dict[str, Any] | None = None,
        error_message: str | None = None,
        step_budget: int | None = None,
        clear_error: bool = False,
        platform: str | None = None,
        account_id: str | None = None,
    ) -> RunRecord:
        payload: dict[str, Any] = {"status": status}
        if clear_error:
            payload["error_message"] = None
            payload["finished_at"] = None
        if finished_at is not None:
            payload["finished_at"] = finished_at.isoformat()
        if totals is not None:
            payload["totals"] = totals
        if error_message is not None:
            payload["error_message"] = error_message
        if step_budget is not None:
            payload["step_budget"] = step_budget
        if platform is not None:
            payload["platform"] = platform
        if account_id is not None:
            payload["account_id"] = account_id
        res = self._client.table("runs").update(payload).eq("id", run_id).execute()
        if not res.data:
            raise KeyError(f"Unknown run_id: {run_id}")
        return RunRecord.model_validate(res.data[0])

    def append_step(self, step: RunStepRecord) -> RunStepRecord:
        res = self._client.table("run_steps").insert(step.model_dump(mode="json")).execute()
        return RunStepRecord.model_validate(res.data[0])

    def list_steps(self, run_id: str) -> list[RunStepRecord]:
        res = (
            self._client.table("run_steps")
            .select("*")
            .eq("run_id", run_id)
            .order("step_index")
            .execute()
        )
        return [RunStepRecord.model_validate(row) for row in (res.data or [])]

    def create_approval(self, approval: ApprovalRecord) -> ApprovalRecord:
        res = self._client.table("approvals").insert(approval.model_dump(mode="json")).execute()
        return ApprovalRecord.model_validate(res.data[0])

    def get_approval(self, approval_id: str) -> ApprovalRecord | None:
        res = self._client.table("approvals").select("*").eq("id", approval_id).limit(1).execute()
        if not res.data:
            return None
        return ApprovalRecord.model_validate(res.data[0])

    def list_approvals(self, run_id: str) -> list[ApprovalRecord]:
        res = (
            self._client.table("approvals")
            .select("*")
            .eq("run_id", run_id)
            .order("minted_at")
            .execute()
        )
        return [ApprovalRecord.model_validate(row) for row in (res.data or [])]

    def consume_approval_atomically(
        self,
        approval_id: str,
        decision: ApprovalDecision,
    ) -> ApprovalRecord:
        # Conditional update guarantees single-use atomic consumption in Postgres.
        now = utc_now()
        res = (
            self._client.table("approvals")
            .update({"consumed_at": now.isoformat(), "decision": decision})
            .eq("id", approval_id)
            .is_("consumed_at", "null")
            .is_("decision", "null")
            .gt("expires_at", now.isoformat())
            .execute()
        )
        if not res.data:
            existing = self.get_approval(approval_id)
            if existing is None:
                raise KeyError(f"Unknown approval_id: {approval_id}")
            if existing.consumed_at is not None or existing.decision is not None:
                raise RuntimeError(
                    f"Approval {approval_id} has already been consumed (decision={existing.decision})."
                )
            raise RuntimeError(f"Approval {approval_id} has expired.")
        return ApprovalRecord.model_validate(res.data[0])

    def record_result(self, result: ResultRecord) -> ResultRecord:
        res = self._client.table("results").insert(result.model_dump(mode="json")).execute()
        return ResultRecord.model_validate(res.data[0])

    def list_results(self, run_id: str) -> list[ResultRecord]:
        res = (
            self._client.table("results")
            .select("*")
            .eq("run_id", run_id)
            .order("verified_at")
            .execute()
        )
        return [ResultRecord.model_validate(row) for row in (res.data or [])]


def create_repository_from_env() -> RunRepository:
    """Return SupabaseRepository when configured, otherwise explicit MemoryRunRepository."""
    if os.environ.get("SUPABASE_URL") and (
        os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or os.environ.get("SUPABASE_KEY")
    ):
        return SupabaseRepository()
    return MemoryRunRepository()
