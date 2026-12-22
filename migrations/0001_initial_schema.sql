-- Terminator v2 initial schema (Migration 0001)
-- Applied strictly through backend.db.migrations runner with checksums recorded.

CREATE TABLE IF NOT EXISTS schema_migrations (
    version     TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    checksum    TEXT NOT NULL,
    applied_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS accounts (
    id                      UUID PRIMARY KEY,
    platform                TEXT NOT NULL,
    label                   TEXT NOT NULL,
    encrypted_session_state BYTEA,
    expiry                  TIMESTAMPTZ,
    status                  TEXT NOT NULL CHECK (status IN ('connected', 'expired', 'disconnected', 'error')),
    created_at              TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at              TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS runs (
    id            UUID PRIMARY KEY,
    framework     TEXT NOT NULL CHECK (framework IN ('fake', 'adk', 'agent_framework')),
    model_version TEXT NOT NULL,
    objective     TEXT NOT NULL,
    started_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at   TIMESTAMPTZ,
    status        TEXT NOT NULL CHECK (status IN ('pending', 'running', 'awaiting_approval', 'completed', 'failed', 'budget_exhausted', 'timeout')),
    totals        JSONB NOT NULL DEFAULT '{}'::JSONB,
    error_message TEXT
);

CREATE TABLE IF NOT EXISTS run_steps (
    id          UUID PRIMARY KEY,
    run_id      UUID NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    step_index  INTEGER NOT NULL,
    tool        TEXT NOT NULL,
    args        JSONB NOT NULL DEFAULT '{}'::JSONB,
    ref_or_url  TEXT,
    latency_ms  INTEGER NOT NULL DEFAULT 0,
    outcome     TEXT NOT NULL CHECK (outcome IN ('ok', 'error', 'pending_approval', 'rejected', 'approved')),
    detail      JSONB NOT NULL DEFAULT '{}'::JSONB,
    tokens_in   INTEGER NOT NULL DEFAULT 0,
    tokens_out  INTEGER NOT NULL DEFAULT 0,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (run_id, step_index)
);

CREATE INDEX IF NOT EXISTS idx_run_steps_run_id ON run_steps(run_id, step_index);

CREATE TABLE IF NOT EXISTS approvals (
    id           UUID PRIMARY KEY,
    run_id       UUID NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    account_id   UUID REFERENCES accounts(id) ON DELETE SET NULL,
    action       TEXT NOT NULL,
    targets      JSONB NOT NULL,
    minted_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at   TIMESTAMPTZ NOT NULL,
    consumed_at  TIMESTAMPTZ,
    decision     TEXT CHECK (decision IN ('approved', 'rejected', 'expired'))
);

CREATE INDEX IF NOT EXISTS idx_approvals_run_id ON approvals(run_id);

CREATE TABLE IF NOT EXISTS results (
    id          UUID PRIMARY KEY,
    run_id      UUID NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    approval_id UUID REFERENCES approvals(id) ON DELETE SET NULL,
    target_url  TEXT NOT NULL,
    platform    TEXT NOT NULL,
    verdict     TEXT NOT NULL CHECK (verdict IN ('removed', 'failed', 'rejected', 'unverified')),
    evidence    TEXT,
    verified_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_results_run_id ON results(run_id);
