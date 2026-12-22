-- Terminator v2 Migration 0005: atomic Postgres daily action counters and reservations (Wave 2.3).

CREATE OR REPLACE FUNCTION increment_daily_actions(p_platform TEXT, p_delta INTEGER DEFAULT 1)
RETURNS INTEGER
LANGUAGE sql
AS $$
    UPDATE accounts
    SET
        daily_action_count = CASE
            WHEN daily_action_date = CURRENT_DATE THEN daily_action_count + p_delta
            ELSE p_delta
        END,
        daily_action_date = CURRENT_DATE,
        updated_at = NOW()
    WHERE LOWER(platform) = LOWER(p_platform)
    RETURNING daily_action_count;
$$;

CREATE OR REPLACE FUNCTION reserve_daily_actions(p_account_id UUID, p_delta INTEGER DEFAULT 1)
RETURNS BOOLEAN
LANGUAGE plpgsql
AS $$
DECLARE
    v_updated INTEGER;
BEGIN
    UPDATE accounts
    SET
        daily_action_count = CASE
            WHEN daily_action_date = CURRENT_DATE THEN daily_action_count + p_delta
            ELSE p_delta
        END,
        daily_action_date = CURRENT_DATE,
        updated_at = NOW()
    WHERE id = p_account_id
      AND (
          CASE
              WHEN daily_action_date = CURRENT_DATE THEN daily_action_count
              ELSE 0
          END
      ) + p_delta <= daily_action_limit;
    GET DIAGNOSTICS v_updated = ROW_COUNT;
    RETURN v_updated = 1;
END;
$$;

CREATE OR REPLACE FUNCTION release_daily_actions(p_account_id UUID, p_delta INTEGER DEFAULT 1)
RETURNS INTEGER
LANGUAGE sql
AS $$
    UPDATE accounts
    SET
        daily_action_count = CASE
            WHEN daily_action_date = CURRENT_DATE THEN GREATEST(0, daily_action_count - p_delta)
            ELSE 0
        END,
        updated_at = NOW()
    WHERE id = p_account_id
    RETURNING daily_action_count;
$$;
