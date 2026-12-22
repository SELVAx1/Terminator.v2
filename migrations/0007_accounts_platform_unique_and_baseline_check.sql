-- Terminator v2 Migration 0007:
-- 1. Add direct UNIQUE index on accounts(platform) so PostgREST upsert(on_conflict='platform')
--    matches a unique constraint instead of failing with 42P10 (functional index on lower(platform)
--    does not match ON CONFLICT (platform)).
-- 2. Allow 'baseline' in runs.framework CHECK constraint.

UPDATE accounts SET platform = LOWER(platform) WHERE platform <> LOWER(platform);
CREATE UNIQUE INDEX IF NOT EXISTS idx_accounts_platform_exact ON accounts (platform);

ALTER TABLE runs DROP CONSTRAINT IF EXISTS runs_framework_check;
ALTER TABLE runs ADD CONSTRAINT runs_framework_check CHECK (
    framework IN ('fake', 'baseline', 'adk', 'agent_framework')
);
