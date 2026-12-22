-- Terminator v2 Migration 0006: grant service_role privileges on all app tables and RPCs.
-- Guarded with pg_roles check so migrations still apply cleanly on vanilla Postgres.

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role') THEN
        GRANT USAGE ON SCHEMA public TO service_role;
        GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE
            public.schema_migrations,
            public.accounts,
            public.runs,
            public.run_steps,
            public.approvals,
            public.results,
            public.extension_codes
        TO service_role;
        GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO service_role;
        GRANT EXECUTE ON FUNCTION
            public.increment_daily_actions(TEXT, INTEGER),
            public.reserve_daily_actions(UUID, INTEGER),
            public.release_daily_actions(UUID, INTEGER)
        TO service_role;
    END IF;
END;
$$;
