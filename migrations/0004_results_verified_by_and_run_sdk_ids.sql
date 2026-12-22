-- Terminator v2 Migration 0004: verifier provenance, 'unknown' verdict, run temperature & SDK IDs.

ALTER TABLE results ADD COLUMN IF NOT EXISTS verified_by TEXT NOT NULL DEFAULT 'verifier';

ALTER TABLE results DROP CONSTRAINT IF EXISTS results_verdict_check;
ALTER TABLE results ADD CONSTRAINT results_verdict_check CHECK (
    verdict IN ('removed', 'still_visible', 'unknown', 'unverified', 'rejected', 'failed')
);

ALTER TABLE runs ADD COLUMN IF NOT EXISTS temperature DOUBLE PRECISION NOT NULL DEFAULT 0.0;
ALTER TABLE runs ADD COLUMN IF NOT EXISTS sdk_response_id TEXT;
ALTER TABLE runs ADD COLUMN IF NOT EXISTS sdk_session_id TEXT;
