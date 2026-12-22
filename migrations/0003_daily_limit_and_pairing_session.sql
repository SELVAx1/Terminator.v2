-- Terminator v2 Migration 0003: daily_action_limit and session-bound pairing codes.

ALTER TABLE accounts ADD COLUMN IF NOT EXISTS daily_action_limit INTEGER NOT NULL DEFAULT 30;
ALTER TABLE extension_codes ADD COLUMN IF NOT EXISTS session_id TEXT;
