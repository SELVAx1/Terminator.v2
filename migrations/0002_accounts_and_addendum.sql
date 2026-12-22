-- Terminator v2 Migration 0002: Addendum (accounts, extension pairing codes, run binding, verdicts)
-- Applied strictly through backend.db.migrations runner.

-- Extend accounts table to support 4 canonical platforms (one row per platform),
-- handle, daily action count, and explicit status vocabulary including needs_reconnect.
ALTER TABLE accounts ADD COLUMN IF NOT EXISTS handle TEXT;
ALTER TABLE accounts ADD COLUMN IF NOT EXISTS daily_action_count INTEGER NOT NULL DEFAULT 0;
ALTER TABLE accounts ADD COLUMN IF NOT EXISTS daily_action_date DATE;
ALTER TABLE accounts ADD COLUMN IF NOT EXISTS last_error TEXT;

-- Normalize legacy platform names to lowercase and enforce one row per platform.
UPDATE accounts SET platform = LOWER(platform);
CREATE UNIQUE INDEX IF NOT EXISTS idx_accounts_platform_unique ON accounts (LOWER(platform));

ALTER TABLE accounts DROP CONSTRAINT IF EXISTS accounts_status_check;
ALTER TABLE accounts ADD CONSTRAINT accounts_status_check CHECK (
    status IN (
        'connected',
        'expiring_soon',
        'needs_reconnect',
        'not_connected',
        'expired',
        'disconnected',
        'error'
    )
);

-- Single-use 5-minute pairing codes issued to the Chrome MV3 extension.
CREATE TABLE IF NOT EXISTS extension_codes (
    code        TEXT PRIMARY KEY,
    platform    TEXT NOT NULL CHECK (platform IN ('x', 'instagram', 'facebook', 'reddit')),
    minted_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at  TIMESTAMPTZ NOT NULL,
    consumed_at TIMESTAMPTZ
);

-- Bind every run explicitly to an account and platform with step budget.
ALTER TABLE runs ADD COLUMN IF NOT EXISTS account_id UUID REFERENCES accounts(id) ON DELETE SET NULL;
ALTER TABLE runs ADD COLUMN IF NOT EXISTS platform TEXT;
ALTER TABLE runs ADD COLUMN IF NOT EXISTS step_budget INTEGER NOT NULL DEFAULT 40;

ALTER TABLE runs DROP CONSTRAINT IF EXISTS runs_status_check;
ALTER TABLE runs ADD CONSTRAINT runs_status_check CHECK (
    status IN (
        'pending',
        'running',
        'awaiting_approval',
        'completed',
        'stopped',
        'failed',
        'budget_exhausted',
        'timeout'
    )
);

-- Results verdicts: removed, still_visible, unverified, rejected (plus legacy failed).
ALTER TABLE results DROP CONSTRAINT IF EXISTS results_verdict_check;
ALTER TABLE results ADD CONSTRAINT results_verdict_check CHECK (
    verdict IN ('removed', 'still_visible', 'unverified', 'rejected', 'failed')
);
