# Terminator v2

A local single-user tool that erases your own posts from social platforms by driving the real site with an LLM agent behind eleven platform-agnostic tools, comparing **Google ADK**, **Microsoft Agent Framework**, and a **deterministic control baseline** on the same model at `temperature=0.0`.

---

## Running it from scratch

### Prerequisites (Windows PowerShell)

Tested versions on this machine:
- **Python 3.12+** (`python --version` → `Python 3.12.10`)
- **Node.js 20+** & **npm** (`node --version` → `v25.8.1`, `npm --version` → `11.11.0`)
- **Chromium for Playwright** (installed in step 3 below)

### 1. Clone and create virtual environment

```powershell
git clone https://github.com/SELVAx1/Terminator.v2.git
cd "Terminator.v2"
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev,db,adk]"
.\.venv\Scripts\python.exe -m pip install --pre "agent-framework-core>=1.24.0,<2" "agent-framework-gemini>=1.0.0b261112,<2"
.\.venv\Scripts\playwright.exe install chromium
npm --prefix frontend install
npm --prefix frontend run build
```

> **Note on Microsoft Agent Framework:** Do **not** install the `agent-framework` meta package (it pulls 30+ integrations). Install only `agent-framework-core` and the pre-release native Gemini provider `agent-framework-gemini` declared in `agent-framework-core`'s metadata (`--pre` is required).

### 2. Configure `.env`

```powershell
Copy-Item .env.example .env
```

The backend, migration runner, and scripts load `.env` automatically (`python-dotenv`, `override=False`). Every key:

| Key | Purpose |
| --- | --- |
| `GEMINI_API_KEY` | Free-tier Gemini API key used identically by both ADK and Agent Framework (`GOOGLE_API_KEY` is also honored). |
| `TERMINATOR_MODEL` | Constant model ID used by both LLM arms (default: `gemini-3.5-flash-lite`). |
| `SUPABASE_URL` | Supabase project URL for persistence (optional for local demo; without it the UI visibly displays `STORE: MEMORY`). |
| `SUPABASE_SERVICE_ROLE_KEY` | Supabase legacy `service_role` JWT key (`eyJ...`). Note: `supabase-py 2.11.0` rejects the newer `sb_secret_...` key format; use the legacy JWT or upgrade `supabase`. |
| `SUPABASE_DB_URL` | Direct Postgres URI used **only** by `python -m backend.db.migrations`. On IPv4-only networks, copy the **Session pooler** URI (port `5432`, not `6543`) from Supabase Dashboard → Connect. |
| `TERMINATOR_ENCRYPTION_KEY` | Fernet key encrypting `accounts.encrypted_session_state`. No key means the app refuses to store session state (never writes plaintext). **Rotating this key invalidates all stored encrypted sessions**, causing them to report `needs reconnect` until you reconnect each account. |

Generate a Fernet key:

```powershell
.\.venv\Scripts\python.exe -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

### 3. Apply database migrations (if using Supabase)

Migrations are never pasted by hand into the SQL Editor:

```powershell
.\.venv\Scripts\python.exe -m backend.db.migrations
```

This applies `migrations/0001_initial_schema.sql` through `0004_results_verified_by_and_run_sdk_ids.sql` transactionally and records version + SHA-256 checksum in `schema_migrations`.

### 4. First run with no account at all (fixture + Fake agent)

Start the server (serves both API and built React UI from `frontend/dist`):

```powershell
.\.venv\Scripts\python.exe -m uvicorn backend.api.app:app --host 127.0.0.1 --port 8000
```

Open **http://127.0.0.1:8000**:
1. Select **Fake** in the top framework switch.
2. Type `Inspect the local test page` and press **Enter**.
3. Watch `goto` and `observe` stream live over SSE; click either step line to expand its `tool`, `args`, `ref_or_url`, `latency_ms`, `outcome`, and pruned accessibility tree.

### 5. Connect an account (two routes)

Use the **Sessions** panel on the left — click **Connect** on any of the four platforms (`X`, `Instagram`, `Facebook`, `Reddit`):

- **Route 1 — Chrome MV3 Extension (primary, manual unpacked install):**
  1. Open `chrome://extensions`, enable **Developer mode**, click **Load unpacked**, and select the repo's `extension/` directory.
  2. In Terminator v2, click **Connect** → **Extension** tab to mint a single-use, 5-minute pairing code bound to your browser session cookie (`terminator_session_id`).
  3. Open the **Terminator v2 Connector** extension popup, pick the matching platform, paste the code, and click **Send session cookies**.
- **Route 2 — Paste `storageState` JSON (fallback):**
  Click **Connect** → **Paste storageState** tab and paste a Playwright `storageState` JSON object containing that platform's cookies.

Required auth cookies and domain allowlists (primary expiry cookie in **bold**):

| Platform | Required cookies | Allowlist |
| --- | --- | --- |
| X | **`auth_token`**, `ct0`, `twid` | `.x.com`, `x.com`, `.twitter.com`, `twitter.com` |
| Instagram | **`sessionid`**, `csrftoken`, `ds_user_id` | `.instagram.com`, `instagram.com` |
| Facebook | **`c_user`**, `xs`, `datr` | `.facebook.com`, `facebook.com` |
| Reddit | **`reddit_session`** | `.reddit.com`, `reddit.com` |

Before anything is stored, validation rejects missing/empty cookies, foreign domains, and primary cookies with under 10 minutes left (expiry capped at 90 days, 30-day fallback if absent), and a throwaway headless Chromium health probe confirms the session loads logged in.

**What `needs reconnect` means:** either the stored Fernet ciphertext cannot be decrypted (corrupt data or rotated key) or the primary cookie's stored expiry date has passed. Neither deletes your stored row or ciphertext; only explicit **Disconnect** or the 24-hour orphan file sweep deletes stored state.

### 6. A real run

1. Start the backend (`uvicorn` command above; if editing UI files, rebuild with `npm --prefix frontend run build` or run `npm --prefix frontend run dev` on port `5173`).
2. Open **http://127.0.0.1:8000**.
3. Pick **ADK** or **Agent Framework** in the top header (it locks once the run starts).
4. Type a sentence objective (e.g. `Clean up my replies on X from 2019`) and press **Enter**.
5. When the inline **Approval Required** card appears, inspect each real URL/preview and click **Approve** with a pointer click (`Enter`, `Space`, and `A` never approve; `R` rejects).
6. After the agent loop finishes, the post-run verifier checks each approved target on the same browser session and writes verdicts (`removed`, `still_visible`, `unknown`) to `results` with `verified_by='verifier'`. Benchmark runs append to `bench/records.jsonl`; live UI runs store trace rows in `run_steps` / `approvals` / `results` (Supabase or visible `STORE: MEMORY`).

### 7. Where to look when it breaks

- **Step log (centre column):** click any step row to inspect exact `tool`, `args`, `ref_or_url`, `latency_ms`, `outcome`, and error message (including `StaleRefError` reasons or HTTP 429/503 responses).
- **Run record:** `GET /api/runs/<run_id>` (or `bench/records.jsonl` for benchmark runs).
- **Session status row (left panel):** shows `connected`, `expiring soon`, `needs reconnect` (with expiry date or decrypt error), `not connected`, and daily action usage (`used / limit`).

---

## What it is

A local browser automation workbench and orchestration benchmark. Every browser step is read from Chromium's pruned Accessibility Tree (`observe()`), keyed by stable refs with zero CSS/XPath exposure, and guarded against DOM drift (`StaleRefError`).

## What it is not

No authentication layer, no users table, active run state (`run_tasks`, `run_gates`, `run_messages`) is held in process memory, CORS is pinned to localhost origins (`127.0.0.1`/`localhost` on ports `5173` and `8000`), single-tenant, and no hosted deployment.

## The three arms

1. **`baseline`** — deterministic 5-stage pipeline (`goto` → `observe` → keyword match → `request_removal` → two-step delete with single stale-ref re-observe). Exists as the control: without it you can only say the two LLM frameworks differed, not whether either beat plain code.
2. **`adk`** — Google ADK (`LlmAgent`, `FunctionTool`, `Runner`, `InMemorySessionService`, `run_async`).
3. **`agent_framework`** — Microsoft Agent Framework (`agent_framework.Agent`, `tool`, native `agent_framework_gemini.GeminiChatClient`).

All LLM arms share the exact same 11 tools, canonical descriptions (`backend/agents/tool_descriptions.py`), `SHARED_SYSTEM_PROMPT`, `InstrumentedToolSurface`, model ID (`gemini-3.5-flash-lite`), and `temperature=0.0`.

## The invariant

**The agent decides how; the gate decides whether.**

There is no delete tool and no approve/mint/extend tool. `request_removal(targets)` pauses the run and surfaces a human approval card. Inside `UniversalToolSurface.click()`, destructive accessible names (`delete`, `remove`, `discard`, `confirm delete`) are blocked unless the current URL holds an unconsumed approval: menu click transitions `unarmed → armed`, confirm click inside a dialog transitions `armed → acted`, and approval is **consumed only when `record_verification(..., verdict="removed")` succeeds**. Verification failure returns the target to `armed` with recorded evidence. Ordinary non-destructive dialogs (cookie banners, overlays) are never blocked.

## The three modes

- **Unit tests (`pytest`)** — prove tool contracts, DOM drift detection, cookie/encryption/lifecycle rules, approval state machine, verifier logic, and UI pointer-only approval. Must **not** be quoted as LLM performance.
- **Live (`mode="live"`)** — real browser against real accounts for demo-grade side-by-side runs (`n=1` pass per arm). Proves real-world navigation/approval flow and decision metrics. Must **not** be used for latency, cold start, or spread claims.
- **Replay (`mode="replay"`)** — serves recorded `observe()` snapshots (`bench/recordings/*.json`) byte-identically to all three arms with deterministic injected failures (`bench/cases.jsonl`). Used for repeats, spread, latency p50/p95, and cold start.

## The metric split

Live latency includes network jitter, CDN load, and third-party platform throttling that differ from run to run; `backend/bench/report.py` therefore **omits latency, cold start, and spread for `mode="live"`** and never averages across modes.

## Exact commands

```powershell
# Unit & integration tests (ADK & Agent Framework SDK tests fail, never skip, if absent;
# only the 2 built-UI tests skip when frontend/dist is missing)
.\.venv\Scripts\python.exe -m pytest -v

# Record real observe() snapshots + screenshots from fixtures/test_page.html into bench/recordings/
.\.venv\Scripts\python.exe scripts/run_benchmark.py --record

# Run sequential three-arm replay benchmark (3 repeats, fixed case order, idempotent)
.\.venv\Scripts\python.exe scripts/run_benchmark.py --mode replay --repeats 3

# Run sequential live benchmark against the local fixture browser
.\.venv\Scripts\python.exe scripts/run_benchmark.py --mode live --repeats 1

# Emit Markdown comparison table + raw JSON rows grouped strictly by mode
.\.venv\Scripts\python.exe -m backend.bench.report

# Run the live server
.\.venv\Scripts\python.exe -m uvicorn backend.api.app:app --host 127.0.0.1 --port 8000
```

## Known limits

- **Free-tier Gemini quota:** `gemini-3.5-flash-lite` enforces `15 RPM` (`GenerateRequestsPerMinutePerProjectPerModel-FreeTier`) and experiences occasional `503 UNAVAILABLE` high-demand spikes. Back-to-back multi-step agent runs trigger `429 RESOURCE_EXHAUSTED`, recorded transparently as failures.
- **`n=1` on live:** live runs are a single pass per arm and are reported as such.
- **Replay fidelity:** recorded snapshots capture exact accessibility trees and deterministic fault injection (`stale_ref_after_observe`, `target_already_gone`, `approval_denied`, `partial_grid_unknown`), but cannot simulate arbitrary live JS hydration races.
- **Live session recordings privacy:** fixture recordings live in `bench/recordings/*.json`; any live account recording (`bench/recordings/live_*.json`) is gitignored so personal handles and post text are never committed to git.
- **`unknown` is a valid verdict:** absence is proven **only** when the permalink redirects/404s, the profile's stated post count is readable and non-zero, rendered post anchors equal that count, and the target is absent. Partial grids, unreadable counts, and zero counts produce `unknown` rather than a false `removed`. Currently the verifier reads `[data-post-count]` and `a[data-post-anchor]` markers that exist only on the test fixture; real social accounts return `unknown` until per-platform adapters are added.
