"""FastAPI server exposing runs, SSE step streaming, approval gate, and accounts."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
from pathlib import Path
from typing import Any, Literal

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from backend.agents.adk_agent import AdkAgentRunner
from backend.agents.approval_gate import LiveApprovalGate
from backend.agents.base import AgentRunner
from backend.agents.events import RunEventBus
from backend.agents.fake_agent import FakeGotoObserveAgent
from backend.agents.instrumented_tools import InstrumentedToolSurface, StepBudgetExceededError
from backend.db.models import FrameworkName, RunRecord, utc_now
from backend.db.repository import RunRepository, create_repository_from_env
from backend.tools.browser import BrowserSession
from backend.tools.surface import UniversalToolSurface

ROOT_DIR = Path(__file__).resolve().parent.parent.parent
FIXTURES_DIR = ROOT_DIR / "fixtures"
FRONTEND_DIST_DIR = ROOT_DIR / "frontend" / "dist"

# Automatically load .env from repo root without overriding explicit process env vars.
load_dotenv(ROOT_DIR / ".env", override=False)


class CreateRunRequest(BaseModel):
    objective: str = Field(..., min_length=1, max_length=2000)
    framework: FrameworkName = "adk"
    step_budget: int = Field(default=40, ge=1, le=200)
    headless: bool = True


class ApprovalDecisionRequest(BaseModel):
    decision: Literal["approved", "rejected"]


def _module_installed(name: str) -> bool:
    return importlib.util.find_spec(name) is not None


def create_app(
    *,
    repo: RunRepository | None = None,
    event_bus: RunEventBus | None = None,
    default_demo_url: str | None = None,
    agent_factory: dict[str, AgentRunner] | None = None,
) -> FastAPI:
    app = FastAPI(title="Terminator v2", version="0.3.0")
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
    bus = event_bus or RunEventBus()
    run_messages: dict[str, list[dict[str, Any]]] = {}
    run_gates: dict[str, LiveApprovalGate] = {}
    background_tasks: set[asyncio.Task[None]] = set()
    injected_agents = agent_factory or {}

    app.state.repo = store
    app.state.event_bus = bus
    app.state.run_messages = run_messages
    app.state.run_gates = run_gates

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "storage_backend": store.backend_name,
            "frameworks": {
                "fake": {"available": True, "implemented": True},
                "adk": {"available": _module_installed("google.adk"), "implemented": True},
                "agent_framework": {"available": _module_installed("agent_framework"), "implemented": False},
            },
            "gemini_key_configured": bool(os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")),
        }

    @app.get("/api/accounts")
    async def list_accounts() -> dict[str, Any]:
        accounts = [a.model_dump(mode="json") for a in store.list_accounts()]
        return {"accounts": accounts, "storage_backend": store.backend_name}

    @app.get("/api/runs")
    async def list_runs() -> dict[str, Any]:
        runs = [r.model_dump(mode="json") for r in store.list_runs()]
        return {"runs": runs, "storage_backend": store.backend_name}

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
            "messages": run_messages.get(run_id, []),
        }

    @app.post("/api/approvals/{approval_id}/decision")
    async def decide_approval(approval_id: str, body: ApprovalDecisionRequest) -> dict[str, Any]:
        approval = store.get_approval(approval_id)
        if approval is None:
            raise HTTPException(status_code=404, detail=f"Approval not found: {approval_id}")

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
    ) -> None:
        gate = LiveApprovalGate(run_id=run_id, repo=store, event_bus=bus)
        run_gates[run_id] = gate

        async def emit_message(text: str, *, role: str = "assistant") -> None:
            msg = {"role": role, "text": text, "timestamp": utc_now().isoformat()}
            run_messages.setdefault(run_id, []).append(msg)
            await bus.publish(run_id, "message", msg)

        try:
            running = store.update_run_status(run_id, "running")
            await bus.publish(run_id, "run_status", running.model_dump(mode="json"))

            async with BrowserSession(headless=headless) as session:
                surface = UniversalToolSurface(session, approval_gate=gate)
                instrumented = InstrumentedToolSurface(
                    surface,
                    run_id=run_id,
                    repo=store,
                    event_bus=bus,
                    step_budget=step_budget,
                )
                result = await agent.run(
                    objective=objective,
                    tools=instrumented,
                    emit_message=emit_message,
                )

            steps = store.list_steps(run_id)
            totals = {
                "steps": len(steps),
                "tool_calls": len(steps),
                "errors": sum(1 for s in steps if s.outcome == "error"),
                "tokens_in": result.tokens_in,
                "tokens_out": result.tokens_out,
                "latency_ms": sum(s.latency_ms for s in steps),
            }
            done = store.update_run_status(run_id, "completed", finished_at=utc_now(), totals=totals)
            await bus.publish(run_id, "run_status", done.model_dump(mode="json"))
            await bus.publish(run_id, "done", {"status": "completed", "totals": totals})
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
            gate.cancel_all()
            run_gates.pop(run_id, None)

    @app.post("/api/runs", status_code=201)
    async def create_run(payload: CreateRunRequest, request: Request) -> JSONResponse:
        base_url = str(request.base_url).rstrip("/")
        demo_url = default_demo_url or f"{base_url}/api/fixtures/test_page.html"

        agent: AgentRunner
        if payload.framework in injected_agents:
            agent = injected_agents[payload.framework]
        elif payload.framework == "fake":
            agent = FakeGotoObserveAgent(default_url=demo_url)
        elif payload.framework == "adk":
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
            agent = AdkAgentRunner()
        else:
            # Never silently fall back to another framework.
            raise HTTPException(
                status_code=501,
                detail=(
                    f"Framework '{payload.framework}' is not wired yet. "
                    "Agent Framework arm starts in Phase 4 after Phase 3 completes one real removal with an approval card."
                ),
            )

        run = store.create_run(
            RunRecord(
                framework=payload.framework,
                model_version=agent.model_version,
                objective=payload.objective.strip(),
                status="pending",
            )
        )
        run_messages[run.id] = [
            {"role": "user", "text": run.objective, "timestamp": run.started_at.isoformat()}
        ]

        task = asyncio.create_task(
            _execute_run(run.id, run.objective, agent, payload.step_budget, payload.headless)
        )
        background_tasks.add(task)
        task.add_done_callback(background_tasks.discard)

        return JSONResponse(status_code=201, content=run.model_dump(mode="json"))

    @app.get("/api/runs/{run_id}/events")
    async def stream_run_events(run_id: str, request: Request) -> StreamingResponse:
        run = store.get_run(run_id)
        if run is None:
            raise HTTPException(status_code=404, detail=f"Run not found: {run_id}")

        def _sse(event: str, data: dict[str, Any]) -> str:
            return f"event: {event}\ndata: {json.dumps(data)}\n\n"

        async def generator():
            yield _sse("run_status", run.model_dump(mode="json"))
            for msg in run_messages.get(run_id, []):
                yield _sse("message", msg)
            for step in store.list_steps(run_id):
                yield _sse("step", step.model_dump(mode="json"))
            for approval in store.list_approvals(run_id):
                yield _sse("approval_requested", approval.model_dump(mode="json"))
                if approval.decision is not None:
                    yield _sse("approval_decided", approval.model_dump(mode="json"))

            latest = store.get_run(run_id)
            if latest and latest.status in ("completed", "failed", "budget_exhausted", "timeout"):
                yield _sse("done", {"status": latest.status, "totals": latest.totals, "error": latest.error_message})
                return

            async for event in bus.subscribe(run_id):
                if await request.is_disconnected():
                    break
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
            candidate = FRONTEND_DIST_DIR / full_path
            if full_path and candidate.is_file():
                return FileResponse(candidate)
            return FileResponse(FRONTEND_DIST_DIR / "index.html")

    return app


app = create_app()
