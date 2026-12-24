"""FastAPI server exposing accounts, extension pairing, run binding, SSE, approval gate, and stop control."""

from __future__ import annotations

import asyncio
import hmac
import importlib.util
import json
import os
import re
import secrets
from pathlib import Path
from typing import Any, Literal

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from backend.accounts.service import (
    AccountService,
    AccountServiceError,
    ProbeFn,
    sweep_orphaned_session_files,
)
from backend.accounts.validation import CookieValidationError
from backend.agents.adk_agent import AdkAgentRunner
from backend.agents.agent_framework_agent import AgentFrameworkRunner
from backend.agents.approval_gate import LiveApprovalGate
from backend.agents.base import AgentRunner
from backend.agents.baseline_agent import DeterministicBaselineAgent
from backend.agents.events import RunEventBus
from backend.agents.fake_agent import FakeGotoObserveAgent
from backend.agents.instrumented_tools import InstrumentedToolSurface, StepBudgetExceededError
from backend.agents.verifier import verify_targets
from backend.db.crypto import EncryptionKeyError
from backend.db.models import FrameworkName, RunRecord, utc_now
from backend.db.repository import RunRepository, create_repository_from_env
from backend.tools.browser import BrowserSession, DEFAULT_BROWSER_CONFIG
from backend.tools.gating import canonicalize_item_url
from backend.tools.surface import UniversalToolSurface

ROOT_DIR = Path(__file__).resolve().parent.parent.parent
FIXTURES_DIR = ROOT_DIR / "fixtures"
FRONTEND_DIST_DIR = ROOT_DIR / "frontend" / "dist"
SESSION_FILES_DIR = ROOT_DIR / ".sessions"

# Automatically load .env from repo root without overriding explicit process env vars.
load_dotenv(ROOT_DIR / ".env", override=False)


class CreateRunRequest(BaseModel):
    objective: str = Field(..., min_length=1, max_length=2000)
    framework: FrameworkName = "adk"
    platform: str | None = None
    step_budget: int = Field(default=40, ge=1, le=200)
    headless: bool = Field(
        default_factory=lambda: os.environ.get("TERMINATOR_HEADLESS", "false").lower() in ("1", "true", "yes")
    )


class ContinueRunRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=2000)
    step_budget: int | None = Field(default=None, ge=1, le=200)
    headless: bool | None = None


class ApprovalDecisionRequest(BaseModel):
    decision: Literal["approved", "rejected"]
    approval_token: str | None = None


class ExtensionConnectRequest(BaseModel):
    code: str = Field(..., min_length=1)
    platform: str = Field(..., min_length=1)
    cookies: list[dict[str, Any]]


class PasteConnectRequest(BaseModel):
    storage_state: dict[str, Any] | str


def _module_installed(name: str) -> bool:
    return importlib.util.find_spec(name) is not None


_PLATFORM_LABELS: dict[str, str] = {
    "x": "X",
    "instagram": "Instagram",
    "facebook": "Facebook",
    "reddit": "Reddit",
}


def _detect_platform_from_objective(objective: str) -> str | None:
    low = objective.lower().strip()
    if re.search(r"\b(instagram|insta|ig\.com|instagram\.com)\b", low) or low == "ig":
        return "instagram"
    if re.search(r"\b(facebook|fb\.com|facebook\.com)\b", low) or low == "fb":
        return "facebook"
    if re.search(r"\b(reddit|reddit\.com)\b", low):
        return "reddit"
    if re.search(r"\b(twitter|x\.com|tweets?|on x|in x)\b", low) or low == "x":
        return "x"
    return None


def _has_explicit_url(text: str) -> bool:
    low = text.lower()
    return "http://" in low or "https://" in low


def _format_platform_question(connected: list[str]) -> str:
    if connected:
        labels = [_PLATFORM_LABELS.get(p, p) for p in connected]
        joined = ", ".join(labels)
        return (
            f"Which platform should I work on? Connected accounts: {joined}. "
            f"Reply with the platform name (for example: 'on {labels[0]}')."
        )
    return (
        "Which platform should I work on? No accounts are connected yet — "
        "connect X, Instagram, Facebook, or Reddit in the Sessions panel first, "
        "then reply with the platform name."
    )


def _build_continuation_checkpoint(
    run: RunRecord,
    steps: list[Any],
    approvals: list[Any],
    results: list[Any],
    prior_messages: list[dict[str, Any]],
    follow_text: str,
) -> str:
    lines: list[str] = [f"Original objective: {run.objective}"]
    if run.platform:
        lines.append(f"Bound platform: {_PLATFORM_LABELS.get(run.platform, run.platform)}")

    last_url: str | None = None
    for s in reversed(steps):
        detail = s.detail if isinstance(s.detail, dict) else {}
        cand = detail.get("url")
        if isinstance(cand, str) and cand.startswith(("http://", "https://")):
            last_url = cand
            break
        if isinstance(s.ref_or_url, str) and s.ref_or_url.startswith(("http://", "https://")):
            last_url = s.ref_or_url
            break

    if steps:
        lines.append("")
        lines.append(f"Checkpoint from previous {len(steps)} step(s):")
        if last_url:
            lines.append(f"- Last URL: {last_url}")
        lines.append("- Recent steps:")
        for s in steps[-8:]:
            target = s.ref_or_url or ""
            line = f"  {s.step_index}. {s.tool}({target}) -> {s.outcome}"
            if s.outcome == "error" and isinstance(s.detail, dict) and s.detail.get("error"):
                line += f" ({str(s.detail['error'])[:160]})"
            lines.append(line)

    result_by_canon: dict[str, str] = {}
    for r in results:
        result_by_canon[canonicalize_item_url(r.target_url)] = r.verdict

    approved_seen: set[str] = set()
    approved_lines: list[str] = []
    rejected_seen: set[str] = set()
    rejected_urls: list[str] = []
    for a in approvals:
        for t in a.targets or []:
            u = t.get("url")
            if not u:
                continue
            canon = canonicalize_item_url(u)
            if a.decision == "approved":
                if canon in approved_seen:
                    continue
                approved_seen.add(canon)
                verdict = result_by_canon.get(canon)
                if verdict == "removed":
                    status_note = " (verified: removed — skip this item)"
                elif verdict:
                    status_note = (
                        f" (already APPROVED and ACTIVE; last check={verdict} — "
                        "do NOT call request_removal again; proceed directly to delete if still present)"
                    )
                else:
                    status_note = (
                        " (already APPROVED and ACTIVE — do NOT call request_removal again; "
                        "proceed directly to delete if still present)"
                    )
                approved_lines.append(f"  - {u}{status_note}")
            elif a.decision == "rejected":
                if canon in rejected_seen:
                    continue
                rejected_seen.add(canon)
                rejected_urls.append(u)

    if approved_lines:
        lines.append("- Previously approved targets:")
        lines.extend(approved_lines)
    if rejected_urls:
        lines.append("- Previously rejected targets (do not re-propose unless asked):")
        for u in rejected_urls:
            lines.append(f"  - {u}")

    if prior_messages:
        lines.append("- Recent conversation:")
        for msg in prior_messages[-4:]:
            lines.append(f"  {msg['role'].upper()}: {str(msg['text'])[:300]}")

    lines.append("")
    if last_url or steps:
        lines.append(
            "Resume from the last URL and next incomplete step above; "
            "do NOT restart from the home page unless needed. "
            "Do NOT repeat items already verified as removed."
        )
    lines.append(f"\nUSER FOLLOW-UP: {follow_text}")
    return "Continue this ongoing run using the checkpoint below.\n" + "\n".join(lines)


def create_app(
    *,
    repo: RunRepository | None = None,
    event_bus: RunEventBus | None = None,
    default_demo_url: str | None = None,
    agent_factory: dict[str, AgentRunner] | None = None,
    probe_fn: ProbeFn | None = None,
    session_dir: Path | None = None,
    run_timeout_seconds: float | None = None,
) -> FastAPI:
    app = FastAPI(title="Terminator v2", version="0.4.0")
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[
            "http://localhost:5173",
            "http://127.0.0.1:5173",
            "http://localhost:8000",
            "http://127.0.0.1:8000",
        ],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    store = repo or create_repository_from_env()
    # 0.2: Fail loudly at startup if Supabase schema tables are missing or inaccessible.
    store.verify_schema()
    bus = event_bus or RunEventBus()
    account_service = AccountService(store, probe_fn=probe_fn)
    run_messages: dict[str, list[dict[str, Any]]] = {}
    run_gates: dict[str, LiveApprovalGate] = {}
    run_tasks: dict[str, asyncio.Task[None]] = {}
    run_approval_tokens: dict[str, str] = {}
    injected_agents = agent_factory or {}
    effective_run_timeout = (
        float(run_timeout_seconds)
        if run_timeout_seconds is not None
        else float(os.environ.get("TERMINATOR_RUN_TIMEOUT_SECONDS", "300"))
    )

    # Safe startup sweep: deletes orphaned files ONLY if account row is absent AND >24h old.
    # If ownership lookup fails, sweep does nothing at all.
    sweep_orphaned_session_files(session_dir or SESSION_FILES_DIR, store)

    app.state.repo = store
    app.state.event_bus = bus
    app.state.account_service = account_service
    app.state.run_messages = run_messages
    app.state.run_gates = run_gates
    app.state.run_tasks = run_tasks

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "storage_backend": store.backend_name,
            "frameworks": {
                "fake": {"available": True, "implemented": True},
                "baseline": {"available": True, "implemented": True},
                "adk": {"available": _module_installed("google.adk"), "implemented": True},
                "agent_framework": {
                    "available": _module_installed("agent_framework") and _module_installed("agent_framework_gemini"),
                    "implemented": True,
                },
            },
            "gemini_key_configured": bool(os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")),
            "encryption_key_configured": bool(os.environ.get("TERMINATOR_ENCRYPTION_KEY")),
        }

    # --- Accounts & Session Management (Addendum) ---

    @app.get("/api/accounts")
    async def list_accounts() -> dict[str, Any]:
        return {
            "accounts": account_service.list_platform_accounts(),
            "storage_backend": store.backend_name,
        }

    @app.post("/api/accounts/{platform}/extension-code")
    async def mint_extension_code(platform: str, request: Request, response: Response) -> dict[str, Any]:
        session_id = request.cookies.get("terminator_session_id") or secrets.token_urlsafe(24)
        try:
            data = account_service.mint_extension_code(platform, session_id=session_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        response.set_cookie(
            key="terminator_session_id",
            value=session_id,
            httponly=True,
            samesite="lax",
            max_age=3600,
        )
        return data

    @app.post("/api/accounts/connect/extension")
    async def connect_extension(body: ExtensionConnectRequest, request: Request) -> dict[str, Any]:
        session_id = request.cookies.get("terminator_session_id")
        if not session_id:
            raise HTTPException(
                status_code=403,
                detail="Missing browser session cookie. Request the pairing code from the same browser session.",
            )
        try:
            account = await account_service.connect_via_extension(
                code=body.code,
                platform=body.platform,
                cookies=body.cookies,
                session_id=session_id,
            )
            return {"account": account}
        except AccountServiceError as exc:
            status_code = 403 if "different browser session" in str(exc) else 400
            raise HTTPException(status_code=status_code, detail=str(exc)) from exc
        except (ValueError, CookieValidationError, EncryptionKeyError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/accounts/{platform}/connect/paste")
    async def connect_paste(platform: str, body: PasteConnectRequest) -> dict[str, Any]:
        try:
            account = await account_service.connect_via_paste(
                platform=platform,
                storage_state=body.storage_state,
            )
            return {"account": account}
        except (ValueError, CookieValidationError, EncryptionKeyError, AccountServiceError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.delete("/api/accounts/{platform}")
    async def disconnect_account(platform: str) -> dict[str, Any]:
        try:
            account = account_service.disconnect(platform)
            return {"account": account}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # --- Runs, SSE, Approval Gate, Stop ---

    @app.get("/api/runs")
    async def list_runs() -> dict[str, Any]:
        runs = [r.model_dump(mode="json") for r in store.list_runs()]
        return {"runs": runs, "storage_backend": store.backend_name}

    def _get_run_messages(run: RunRecord) -> list[dict[str, Any]]:
        msgs = run_messages.get(run.id)
        if msgs:
            return msgs
        return [{"role": "user", "text": run.objective, "timestamp": run.started_at.isoformat()}]

    @app.get("/api/runs/{run_id}")
    async def get_run(run_id: str) -> dict[str, Any]:
        run = store.get_run(run_id)
        if run is None:
            raise HTTPException(status_code=404, detail=f"Run not found: {run_id}")
        return {
            "run": run.model_dump(mode="json"),
            "steps": [s.model_dump(mode="json") for s in store.list_steps(run_id)],
            "approvals": [a.model_dump(mode="json") for a in store.list_approvals(run_id)],
            "results": [r.model_dump(mode="json") for r in store.list_results(run_id)],
            "messages": _get_run_messages(run),
        }

    @app.post("/api/runs/{run_id}/stop")
    async def stop_run(run_id: str) -> dict[str, Any]:
        """Halt the run loop cleanly WITHOUT touching stored account session state."""
        run = store.get_run(run_id)
        if run is None:
            raise HTTPException(status_code=404, detail=f"Run not found: {run_id}")
        task = run_tasks.get(run_id)
        gate = run_gates.get(run_id)
        if gate is not None:
            gate.cancel_all()
        if task is not None and not task.done():
            task.cancel()
            return {"run_id": run_id, "status": "stopping"}
        return {"run_id": run_id, "status": run.status}

    @app.post("/api/approvals/{approval_id}/decision")
    async def decide_approval(
        approval_id: str,
        body: ApprovalDecisionRequest,
        request: Request,
    ) -> dict[str, Any]:
        approval = store.get_approval(approval_id)
        if approval is None:
            raise HTTPException(status_code=404, detail=f"Approval not found: {approval_id}")

        # Wave 2 (2.1): require per-run token minted at run creation.
        expected_token = run_approval_tokens.get(approval.run_id)
        provided_token = request.headers.get("X-Run-Approval-Token") or body.approval_token or ""
        if not expected_token or not provided_token or not hmac.compare_digest(provided_token, expected_token):
            raise HTTPException(
                status_code=403,
                detail="Missing or invalid per-run approval token.",
            )

        gate = run_gates.get(approval.run_id)
        try:
            if gate is not None:
                consumed = await gate.resolve(approval_id, body.decision)
            else:
                consumed = store.consume_approval_atomically(approval_id, body.decision)
                await bus.publish(approval.run_id, "approval_decided", consumed.model_dump(mode="json"))
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

        return {"approval": consumed.model_dump(mode="json")}

    @app.get("/api/fixtures/test_page.html")
    async def serve_test_page() -> FileResponse:
        page_path = FIXTURES_DIR / "test_page.html"
        if not page_path.exists():
            raise HTTPException(status_code=404, detail="Fixture test_page.html not found.")
        return FileResponse(page_path, media_type="text/html")

    async def _execute_run(
        run_id: str,
        objective: str,
        agent: AgentRunner,
        step_budget: int,
        headless: bool,
        account_id: str | None,
        platform: str | None,
        storage_state: dict[str, Any] | None,
        *,
        resume_existing_approvals: bool = False,
    ) -> None:
        gate = LiveApprovalGate(
            run_id=run_id,
            repo=store,
            event_bus=bus,
            account_id=account_id,
        )
        if resume_existing_approvals:
            removed_canons = {
                canonicalize_item_url(r.target_url)
                for r in store.list_results(run_id)
                if r.verdict == "removed"
            }
            latest_decision_by_canon: dict[str, tuple[str | None, dict[str, Any]]] = {}
            for a in store.list_approvals(run_id):
                for t in a.targets or []:
                    u = t.get("url")
                    if isinstance(u, str) and u:
                        latest_decision_by_canon[canonicalize_item_url(u)] = (a.decision, t)
            to_hydrate = [
                target
                for canon, (decision, target) in latest_decision_by_canon.items()
                if decision == "approved" and canon not in removed_canons
            ]
            if to_hydrate:
                gate.hydrate_approved_targets(to_hydrate)
        run_gates[run_id] = gate

        async def emit_message(text: str, *, role: str = "assistant") -> None:
            msg = {"role": role, "text": text, "timestamp": utc_now().isoformat()}
            run_messages.setdefault(run_id, []).append(msg)
            await bus.publish(run_id, "message", msg)

        session: BrowserSession | None = None

        async def _close_browser_shielded() -> None:
            nonlocal session
            if session is not None:
                s = session
                session = None
                await asyncio.shield(s.__aexit__(None, None, None))

        async def _finalize_stopped() -> None:
            steps = store.list_steps(run_id)
            totals = {
                "steps": len(steps),
                "tool_calls": len(steps),
                "errors": sum(1 for s in steps if s.outcome == "error"),
                "latency_ms": sum(s.latency_ms for s in steps),
            }
            stopped = store.update_run_status(
                run_id,
                "stopped",
                finished_at=utc_now(),
                totals=totals,
                error_message="Stopped by user. Stored account state was not touched.",
            )
            await emit_message("Stopped by user. Stored account state was not touched.", role="assistant")
            await bus.publish(run_id, "run_status", stopped.model_dump(mode="json"))
            await bus.publish(run_id, "done", {"status": "stopped", "totals": totals})

        try:
            running = store.update_run_status(run_id, "running")
            await bus.publish(run_id, "run_status", running.model_dump(mode="json"))

            session = BrowserSession(
                headless=headless,
                config=DEFAULT_BROWSER_CONFIG,
                storage_state=storage_state,
            )
            await session.__aenter__()
            surface = UniversalToolSurface(session, approval_gate=gate)
            instrumented = InstrumentedToolSurface(
                surface,
                run_id=run_id,
                repo=store,
                event_bus=bus,
                step_budget=step_budget,
            )
            # Wave 5 (5.2): run-level timeout so a hung call never stays running forever.
            result = await asyncio.wait_for(
                agent.run(
                    objective=objective,
                    tools=instrumented,
                    emit_message=emit_message,
                ),
                timeout=effective_run_timeout,
            )

            # Item 3: Post-loop verifier runs using the same bound BrowserSession
            # BEFORE session teardown, writing verdict + evidence + verified_by='verifier'.
            # Deduplicate by canonical URL (keeping latest approval_id) so retries/resumes
            # never emit duplicate result cards for the same item.
            approved_approvals = [
                a for a in store.list_approvals(run_id) if a.decision == "approved"
            ]
            removed_canons = {
                canonicalize_item_url(r.target_url)
                for r in store.list_results(run_id)
                if r.verdict == "removed"
            }
            verify_by_canon: dict[str, dict[str, Any]] = {}
            for a in approved_approvals:
                for t in a.targets:
                    u = t.get("url")
                    if not isinstance(u, str) or not u:
                        continue
                    canon = canonicalize_item_url(u)
                    if canon in removed_canons:
                        continue
                    if gate.is_url_approved(u):
                        verify_by_canon[canon] = {**t, "approval_id": a.id}
            verify_list = list(verify_by_canon.values())
            if verify_list:
                await verify_targets(
                    session=session,
                    repo=store,
                    run_id=run_id,
                    targets=verify_list,
                    gate=gate,
                    event_bus=bus,
                )

            await _close_browser_shielded()

            # Wave 2 (2.2/2.3): granted count survives verification consumption.
            # When account_id is bound, slots were already reserved atomically at mint time.
            if platform and not account_id and gate.granted_count > 0:
                store.increment_account_daily_actions(platform, gate.granted_count)

            steps = store.list_steps(run_id)
            totals = {
                "steps": len(steps),
                "tool_calls": len(steps),
                "errors": sum(1 for s in steps if s.outcome == "error"),
                "tokens_in": result.tokens_in,
                "tokens_out": result.tokens_out,
                "latency_ms": sum(s.latency_ms for s in steps),
            }
            for res_rec in store.list_results(run_id):
                await bus.publish(run_id, "result", res_rec.model_dump(mode="json"))
            done = store.update_run_status(run_id, "completed", finished_at=utc_now(), totals=totals)
            await bus.publish(run_id, "run_status", done.model_dump(mode="json"))
            await bus.publish(run_id, "done", {"status": "completed", "totals": totals})
        except asyncio.CancelledError:
            # Wave 5 (5.3): shield browser close and terminal DB/SSE writes from a second cancel.
            try:
                await _close_browser_shielded()
            except asyncio.CancelledError:
                pass
            await asyncio.shield(_finalize_stopped())
        except asyncio.TimeoutError:
            steps = store.list_steps(run_id)
            totals = {
                "steps": len(steps),
                "tool_calls": len(steps),
                "errors": sum(1 for s in steps if s.outcome == "error"),
                "latency_ms": sum(s.latency_ms for s in steps),
            }
            msg = f"Run timed out after {effective_run_timeout:.1f}s."
            timed_out = store.update_run_status(
                run_id, "timeout", finished_at=utc_now(), totals=totals, error_message=msg
            )
            await emit_message(msg, role="error")
            await bus.publish(run_id, "run_status", timed_out.model_dump(mode="json"))
            await bus.publish(run_id, "done", {"status": "timeout", "totals": totals, "error": msg})
        except StepBudgetExceededError as exc:
            steps = store.list_steps(run_id)
            totals = {"steps": len(steps), "errors": sum(1 for s in steps if s.outcome == "error")}
            failed = store.update_run_status(
                run_id, "budget_exhausted", finished_at=utc_now(), totals=totals, error_message=str(exc)
            )
            await emit_message(f"Error: {exc}", role="error")
            await bus.publish(run_id, "run_status", failed.model_dump(mode="json"))
            await bus.publish(run_id, "done", {"status": "budget_exhausted", "error": str(exc)})
        except Exception as exc:
            # Explicit lifecycle rule: a failed run, timeout, challenge or crash NEVER deletes stored session state.
            steps = store.list_steps(run_id)
            totals = {
                "steps": len(steps),
                "tool_calls": len(steps),
                "errors": sum(1 for s in steps if s.outcome == "error"),
                "latency_ms": sum(s.latency_ms for s in steps),
            }
            failed = store.update_run_status(
                run_id, "failed", finished_at=utc_now(), totals=totals, error_message=str(exc)
            )
            await emit_message(f"Run failed: {exc}", role="error")
            await bus.publish(run_id, "run_status", failed.model_dump(mode="json"))
            await bus.publish(run_id, "done", {"status": "failed", "error": str(exc)})
        finally:
            try:
                await _close_browser_shielded()
            except Exception:
                pass
            gate.cancel_all()
            run_gates.pop(run_id, None)
            run_tasks.pop(run_id, None)

    def _resolve_agent(framework: FrameworkName, demo_url: str) -> AgentRunner:
        if framework in injected_agents:
            return injected_agents[framework]
        if framework == "fake":
            return FakeGotoObserveAgent(default_url=demo_url)
        if framework == "baseline":
            return DeterministicBaselineAgent(default_url=demo_url)
        if framework == "adk":
            if not _module_installed("google.adk"):
                raise HTTPException(
                    status_code=501,
                    detail="google-adk is not installed in this Python environment.",
                )
            if not (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")):
                raise HTTPException(
                    status_code=400,
                    detail="GEMINI_API_KEY (or GOOGLE_API_KEY) is not set in the server environment.",
                )
            return AdkAgentRunner()
        if framework == "agent_framework":
            if not (_module_installed("agent_framework") and _module_installed("agent_framework_gemini")):
                raise HTTPException(
                    status_code=501,
                    detail="agent-framework-core and agent-framework-gemini are required.",
                )
            if not (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")):
                raise HTTPException(
                    status_code=400,
                    detail="GEMINI_API_KEY (or GOOGLE_API_KEY) is not set in the server environment.",
                )
            return AgentFrameworkRunner()
        raise HTTPException(status_code=400, detail=f"Unsupported framework: {framework}")

    def _list_connected_platforms() -> list[str]:
        try:
            return [
                str(a["platform"])
                for a in account_service.list_platform_accounts()
                if a.get("status") in ("connected", "expiring_soon")
            ]
        except Exception:
            return []

    def _resolve_target_platform(objective: str, explicit_platform: str | None = None) -> str | None:
        if explicit_platform:
            return explicit_platform.strip().lower()
        return _detect_platform_from_objective(objective)

    @app.post("/api/runs", status_code=201)
    async def create_run(payload: CreateRunRequest, request: Request) -> JSONResponse:
        base_url = str(request.base_url).rstrip("/")
        demo_url = default_demo_url or f"{base_url}/api/fixtures/test_page.html"

        # Resolve framework first (never silently fall back).
        agent = _resolve_agent(payload.framework, demo_url)

        target_platform = _resolve_target_platform(payload.objective, payload.platform)
        needs_platform_prompt = (
            payload.framework in ("adk", "agent_framework")
            and payload.framework not in injected_agents
            and target_platform is None
            and not _has_explicit_url(payload.objective)
        )
        if needs_platform_prompt:
            now = utc_now()
            run = store.create_run(
                RunRecord(
                    framework=payload.framework,
                    model_version=agent.model_version,
                    objective=payload.objective.strip(),
                    account_id=None,
                    platform=None,
                    step_budget=payload.step_budget,
                    status="completed",
                    finished_at=now,
                    totals={"steps": 0, "tool_calls": 0, "errors": 0, "latency_ms": 0},
                )
            )
            question = _format_platform_question(_list_connected_platforms())
            run_messages[run.id] = [
                {"role": "user", "text": run.objective, "timestamp": run.started_at.isoformat()},
                {"role": "assistant", "text": question, "timestamp": now.isoformat()},
            ]
            run_approval_tokens[run.id] = secrets.token_urlsafe(24)
            resp_payload = run.model_dump(mode="json")
            resp_payload["approval_token"] = run_approval_tokens[run.id]
            return JSONResponse(status_code=201, content=resp_payload)

        # Addendum run binding: bind an account whenever a platform is specified or detected.
        bound_account_id: str | None = None
        bound_storage_state: dict[str, Any] | None = None
        if target_platform:
            try:
                acc, decrypted = account_service.resolve_for_run(target_platform)
                bound_account_id = acc.id
                bound_storage_state = decrypted
            except (ValueError, AccountServiceError) as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

        run = store.create_run(
            RunRecord(
                framework=payload.framework,
                model_version=agent.model_version,
                objective=payload.objective.strip(),
                account_id=bound_account_id,
                platform=target_platform,
                step_budget=payload.step_budget,
                status="pending",
            )
        )
        run_messages[run.id] = [
            {"role": "user", "text": run.objective, "timestamp": run.started_at.isoformat()}
        ]

        run_approval_tokens[run.id] = secrets.token_urlsafe(24)
        task = asyncio.create_task(
            _execute_run(
                run.id,
                run.objective,
                agent,
                payload.step_budget,
                payload.headless,
                bound_account_id,
                target_platform,
                bound_storage_state,
            )
        )
        run_tasks[run.id] = task

        resp_payload = run.model_dump(mode="json")
        resp_payload["approval_token"] = run_approval_tokens[run.id]
        return JSONResponse(status_code=201, content=resp_payload)

    @app.post("/api/runs/{run_id}/continue")
    async def continue_run(run_id: str, payload: ContinueRunRequest, request: Request) -> JSONResponse:
        """Continue conversation on an existing finished run with the same locked framework & account."""
        run = store.get_run(run_id)
        if run is None:
            raise HTTPException(status_code=404, detail=f"Run not found: {run_id}")
        if run.status in ("pending", "running", "awaiting_approval"):
            raise HTTPException(status_code=409, detail="Run is still active; wait or stop it first.")

        base_url = str(request.base_url).rstrip("/")
        demo_url = default_demo_url or f"{base_url}/api/fixtures/test_page.html"
        agent = _resolve_agent(run.framework, demo_url)

        follow_text = payload.message.strip()
        if run.id not in run_messages:
            run_messages[run.id] = _get_run_messages(run)
        prior_messages = list(run_messages[run.id])
        user_msg = {"role": "user", "text": follow_text, "timestamp": utc_now().isoformat()}
        run_messages[run.id].append(user_msg)

        target_platform = run.platform or _resolve_target_platform(follow_text)
        needs_platform_prompt = (
            run.framework in ("adk", "agent_framework")
            and run.framework not in injected_agents
            and target_platform is None
            and not _has_explicit_url(run.objective)
            and not _has_explicit_url(follow_text)
        )
        if needs_platform_prompt:
            question = _format_platform_question(_list_connected_platforms())
            run_messages[run.id].append(
                {"role": "assistant", "text": question, "timestamp": utc_now().isoformat()}
            )
            if run.id not in run_approval_tokens:
                run_approval_tokens[run.id] = secrets.token_urlsafe(24)
            resp_payload = run.model_dump(mode="json")
            resp_payload["approval_token"] = run_approval_tokens[run.id]
            return JSONResponse(status_code=200, content=resp_payload)

        bound_account_id: str | None = run.account_id
        bound_storage_state: dict[str, Any] | None = None
        if target_platform:
            try:
                acc, decrypted = account_service.resolve_for_run(target_platform)
                bound_account_id = acc.id
                bound_storage_state = decrypted
            except (ValueError, AccountServiceError) as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

        existing_steps = store.list_steps(run.id)
        existing_approvals = store.list_approvals(run.id)
        existing_results = store.list_results(run.id)
        add_budget = payload.step_budget or 40
        new_budget = len(existing_steps) + add_budget
        headless = (
            payload.headless
            if payload.headless is not None
            else (os.environ.get("TERMINATOR_HEADLESS", "false").lower() in ("1", "true", "yes"))
        )

        updated = store.update_run_status(
            run.id,
            "pending",
            step_budget=new_budget,
            clear_error=True,
            platform=target_platform,
            account_id=bound_account_id,
        )
        continuation_objective = _build_continuation_checkpoint(
            updated,
            existing_steps,
            existing_approvals,
            existing_results,
            prior_messages,
            follow_text,
        )
        if run.id not in run_approval_tokens:
            run_approval_tokens[run.id] = secrets.token_urlsafe(24)

        task = asyncio.create_task(
            _execute_run(
                run.id,
                continuation_objective,
                agent,
                new_budget,
                headless,
                bound_account_id,
                target_platform,
                bound_storage_state,
                resume_existing_approvals=True,
            )
        )
        run_tasks[run.id] = task

        resp_payload = updated.model_dump(mode="json")
        resp_payload["approval_token"] = run_approval_tokens[run.id]
        return JSONResponse(status_code=200, content=resp_payload)

    @app.get("/api/runs/{run_id}/events")
    async def stream_run_events(run_id: str, request: Request) -> StreamingResponse:
        run = store.get_run(run_id)
        if run is None:
            raise HTTPException(status_code=404, detail=f"Run not found: {run_id}")

        def _sse(event: str, data: dict[str, Any]) -> str:
            return f"event: {event}\ndata: {json.dumps(data)}\n\n"

        async def generator():
            # Wave 5 (5.1): subscribe FIRST so a 'done' event published during replay is never lost.
            async with bus.subscription(run_id) as queue:
                yield _sse("run_status", run.model_dump(mode="json"))
                for msg in _get_run_messages(run):
                    yield _sse("message", msg)
                for step in store.list_steps(run_id):
                    yield _sse("step", step.model_dump(mode="json"))
                for approval in store.list_approvals(run_id):
                    yield _sse("approval_requested", approval.model_dump(mode="json"))
                    if approval.decision is not None:
                        yield _sse("approval_decided", approval.model_dump(mode="json"))
                for result in store.list_results(run_id):
                    yield _sse("result", result.model_dump(mode="json"))

                latest = store.get_run(run_id)
                if latest and latest.status in ("completed", "stopped", "failed", "budget_exhausted", "timeout"):
                    yield _sse("done", {"status": latest.status, "totals": latest.totals, "error": latest.error_message})
                    return

                while True:
                    if await request.is_disconnected():
                        break
                    event = await queue.get()
                    yield _sse(event["type"], event["data"])
                    if event["type"] == "done":
                        break

        return StreamingResponse(
            generator(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    if FRONTEND_DIST_DIR.exists():
        assets_dir = FRONTEND_DIST_DIR / "assets"
        if assets_dir.exists():
            app.mount("/assets", StaticFiles(directory=assets_dir), name="assets")

        @app.get("/{full_path:path}")
        async def serve_spa(full_path: str) -> FileResponse:
            dist_root = FRONTEND_DIST_DIR.resolve()
            candidate = (dist_root / full_path).resolve()
            if full_path and candidate.is_relative_to(dist_root) and candidate.is_file():
                return FileResponse(candidate)
            return FileResponse(dist_root / "index.html")

    return app


_default_app: FastAPI | None = None


def __getattr__(name: str) -> Any:
    """Lazily construct default ASGI app for `uvicorn backend.api.app:app`.

    Prevents tests importing `create_app` from accidentally connecting to the
    developer's live `.env` Supabase project during test collection.
    """
    global _default_app
    if name == "app":
        if _default_app is None:
            _default_app = create_app()
        return _default_app
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
