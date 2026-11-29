-- ==============================================================================
-- F.R.I.D.A.Y. SECURITY-HARDENED SUPABASE SCHEMA MIGRATION
-- ==============================================================================
-- PURPOSE:
-- Provision and harden persistence for F.R.I.D.A.Y.'s private assistant assets:
-- 1. tools (staged/deployed Python tool source code)
-- 2. tasks_db (scheduled tasks and reminders)
-- 3. long_term_memory (user profiles, episodic facts, preferences)
-- 4. experiences (self-learning error signatures and lessons)
-- 5. system_adaptations (autonomous architecture tuning ledger)
-- 6. chat_history (verbatim conversation transcripts)
--
-- SECURITY ARCHITECTURE & BYPASSRLS NOTICE:
-- - In Supabase PostgreSQL, the 'service_role' has the BYPASSRLS role attribute.
--   PostgreSQL bypasses RLS policies entirely for roles with BYPASSRLS unless
--   FORCE ROW LEVEL SECURITY is explicitly set on a table.
-- - Consequently, RLS policies do NOT filter or restrict 'service_role'.
-- - The actual security boundary protecting private data is:
--     a) REVOKE ALL table-level and column-level privileges from PUBLIC, anon, and authenticated.
--     b) ENABLE ROW LEVEL SECURITY on all six tables (default-deny for non-bypass roles).
--     c) ZERO permissive policies defined for anon or authenticated roles.
-- - An explicit policy FOR ALL TO service_role is provided as defense-in-depth solely
--   as a contingency in case FORCE ROW LEVEL SECURITY is ever applied to these tables.
--
-- NON-DESTRUCTIVE & RERUNNABLE:
-- - Uses CREATE TABLE IF NOT EXISTS and CREATE INDEX IF NOT EXISTS.
-- - Reconciles existing 'chat_history' table (adds speaker, role, text; backfills from
--   legacy sender/message columns without dropping them).
-- - Drops legacy unsafe policies by name and any policies exposing tables to anon/public.
-- - Drops and recreates backend policies cleanly to ensure idempotency.
-- - Zero DROP TABLE, zero TRUNCATE, zero data loss.
--
-- DO NOT EXECUTE AUTOMATICALLY. Review and run manually in: Supabase SQL Editor.
-- ==============================================================================

-- ------------------------------------------------------------------------------
-- 1. TABLE DEFINITIONS & NON-DESTRUCTIVE RECONCILIATION
-- ------------------------------------------------------------------------------

-- 1.1 Tools Registry: Stores dynamic tools created by ToolMaker
CREATE TABLE IF NOT EXISTS public.tools (
    name TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    capability TEXT NOT NULL DEFAULT '',
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    status TEXT NOT NULL DEFAULT 'staged',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_tools_status ON public.tools(status);
CREATE INDEX IF NOT EXISTS idx_tools_updated_at ON public.tools(updated_at DESC);


-- 1.2 Scheduled Tasks: Proactive reminders, recurring events, timed triggers
CREATE TABLE IF NOT EXISTS public.tasks_db (
    task_id TEXT PRIMARY KEY,
    trigger_time TIMESTAMPTZ NOT NULL,
    task_description TEXT NOT NULL,
    is_completed BOOLEAN NOT NULL DEFAULT FALSE,
    repeat_interval TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_tasks_due ON public.tasks_db(is_completed, trigger_time ASC);


-- 1.3 Long Term Memory: User profiles, personal preferences, episodic facts
CREATE TABLE IF NOT EXISTS public.long_term_memory (
    key TEXT PRIMARY KEY,
    data JSONB NOT NULL DEFAULT '{}'::jsonb,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);


-- 1.4 Experiences: Self-learning error signatures, lessons learned, solutions
CREATE TABLE IF NOT EXISTS public.experiences (
    experience_id TEXT PRIMARY KEY,
    domain TEXT NOT NULL DEFAULT 'general',
    problem_signature TEXT NOT NULL,
    context_summary TEXT NOT NULL DEFAULT '',
    action_taken TEXT NOT NULL DEFAULT '',
    outcome TEXT NOT NULL DEFAULT 'SUCCESS',
    lesson_learned TEXT NOT NULL,
    confidence DOUBLE PRECISION NOT NULL DEFAULT 1.0,
    repeat_count INTEGER NOT NULL DEFAULT 1,
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_experiences_domain ON public.experiences(domain);
CREATE INDEX IF NOT EXISTS idx_experiences_signature ON public.experiences(problem_signature);
CREATE INDEX IF NOT EXISTS idx_experiences_rank ON public.experiences(repeat_count DESC, updated_at DESC);


-- 1.5 System Adaptations: Autonomous architecture tuning, telemetry & rationale
CREATE TABLE IF NOT EXISTS public.system_adaptations (
    version INTEGER PRIMARY KEY,
    config_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    metrics_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    rationale TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_system_adaptations_version ON public.system_adaptations(version DESC);


-- 1.6 Conversation History: Verbatim dialog between user and assistant
CREATE TABLE IF NOT EXISTS public.chat_history (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL DEFAULT '',
    speaker TEXT NOT NULL DEFAULT 'User',
    role TEXT NOT NULL DEFAULT 'GUEST',
    text TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_chat_history_created ON public.chat_history(created_at DESC);


-- ------------------------------------------------------------------------------
-- 2. RECONCILE EXISTING CHAT_HISTORY SCHEMA WITHOUT DATA LOSS
-- ------------------------------------------------------------------------------
-- The pre-existing remote chat_history table contained columns 'sender' and 'message'
-- but lacked 'speaker', 'role', and 'text'.
-- This block safely adds missing columns, backfills data, configures defaults,
-- and applies NOT NULL constraints without dropping or renaming legacy columns.

ALTER TABLE public.chat_history ADD COLUMN IF NOT EXISTS speaker TEXT;
ALTER TABLE public.chat_history ADD COLUMN IF NOT EXISTS role TEXT DEFAULT 'GUEST';
ALTER TABLE public.chat_history ADD COLUMN IF NOT EXISTS text TEXT;

-- Backfill speaker and text from legacy columns if present
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM information_schema.columns 
        WHERE table_schema = 'public' AND table_name = 'chat_history' AND column_name = 'sender'
    ) THEN
        UPDATE public.chat_history SET speaker = sender WHERE speaker IS NULL AND sender IS NOT NULL;
    END IF;

    IF EXISTS (
        SELECT 1 FROM information_schema.columns 
        WHERE table_schema = 'public' AND table_name = 'chat_history' AND column_name = 'message'
    ) THEN
        UPDATE public.chat_history SET text = message WHERE text IS NULL AND message IS NOT NULL;
    END IF;

    -- Ensure no NULL records remain before applying NOT NULL constraints
    UPDATE public.chat_history SET speaker = 'User' WHERE speaker IS NULL;
    UPDATE public.chat_history SET role = 'GUEST' WHERE role IS NULL;
    UPDATE public.chat_history SET text = '' WHERE text IS NULL;
END $$;

-- Configure defaults and apply NOT NULL constraints
ALTER TABLE public.chat_history ALTER COLUMN speaker SET DEFAULT 'User';
ALTER TABLE public.chat_history ALTER COLUMN speaker SET NOT NULL;
ALTER TABLE public.chat_history ALTER COLUMN role SET DEFAULT 'GUEST';
ALTER TABLE public.chat_history ALTER COLUMN role SET NOT NULL;
ALTER TABLE public.chat_history ALTER COLUMN text SET DEFAULT '';
ALTER TABLE public.chat_history ALTER COLUMN text SET NOT NULL;


-- ------------------------------------------------------------------------------
-- 3. TARGETED RLS POLICY CLEANUP (IDEMPOTENT & AUDITABLE)
-- ------------------------------------------------------------------------------
-- 3.1 Drop known legacy open policies by name:
DROP POLICY IF EXISTS "Allow API key access to tools" ON public.tools;
DROP POLICY IF EXISTS "Allow API key access to tasks_db" ON public.tasks_db;
DROP POLICY IF EXISTS "Allow API key access to long_term_memory" ON public.long_term_memory;
DROP POLICY IF EXISTS "Allow API key access to experiences" ON public.experiences;
DROP POLICY IF EXISTS "Allow API key access to system_adaptations" ON public.system_adaptations;
DROP POLICY IF EXISTS "Allow API key access to chat_history" ON public.chat_history;

-- 3.2 Drop previous versions of our own backend service_role policies to allow clean reruns:
DROP POLICY IF EXISTS "backend_service_role_tools" ON public.tools;
DROP POLICY IF EXISTS "backend_service_role_tasks" ON public.tasks_db;
DROP POLICY IF EXISTS "backend_service_role_ltm" ON public.long_term_memory;
DROP POLICY IF EXISTS "backend_service_role_experiences" ON public.experiences;
DROP POLICY IF EXISTS "backend_service_role_adaptations" ON public.system_adaptations;
DROP POLICY IF EXISTS "backend_service_role_chat_history" ON public.chat_history;

-- 3.3 Audit and remove any policies that grant access to 'anon', 'authenticated', or 'public'
-- on these six tables, while leaving unrelated application tables and administrative policies untouched.
DO $$
DECLARE
    pol RECORD;
BEGIN
    FOR pol IN
        SELECT policyname, tablename, roles
        FROM pg_policies
        WHERE schemaname = 'public'
          AND tablename IN ('tools', 'tasks_db', 'long_term_memory', 'experiences', 'system_adaptations', 'chat_history')
          AND (
              'anon' = ANY(roles)
              OR 'authenticated' = ANY(roles)
              OR 'public' = ANY(roles)
              OR roles = '{public}'
          )
    LOOP
        RAISE NOTICE 'Removing public/anon/authenticated policy: "%" on table "%"', pol.policyname, pol.tablename;
        EXECUTE format('DROP POLICY IF EXISTS %I ON public.%I', pol.policyname, pol.tablename);
    END LOOP;
END $$;


-- ------------------------------------------------------------------------------
-- 4. ENABLE ROW LEVEL SECURITY (RLS) ON ALL SIX TABLES
-- ------------------------------------------------------------------------------
-- Activating RLS places each table into a default-deny posture for all roles
-- that do not have the BYPASSRLS attribute (such as anon and authenticated).

ALTER TABLE public.tools ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.tasks_db ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.long_term_memory ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.experiences ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.system_adaptations ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.chat_history ENABLE ROW LEVEL SECURITY;


-- ------------------------------------------------------------------------------
-- 5. HARDEN TABLE AND COLUMN PRIVILEGES (LEAST PRIVILEGE)
-- ------------------------------------------------------------------------------
-- 5.1 Revoke all table-level privileges from PUBLIC, anon, and authenticated:
REVOKE ALL PRIVILEGES ON TABLE public.tools FROM PUBLIC, anon, authenticated;
REVOKE ALL PRIVILEGES ON TABLE public.tasks_db FROM PUBLIC, anon, authenticated;
REVOKE ALL PRIVILEGES ON TABLE public.long_term_memory FROM PUBLIC, anon, authenticated;
REVOKE ALL PRIVILEGES ON TABLE public.experiences FROM PUBLIC, anon, authenticated;
REVOKE ALL PRIVILEGES ON TABLE public.system_adaptations FROM PUBLIC, anon, authenticated;
REVOKE ALL PRIVILEGES ON TABLE public.chat_history FROM PUBLIC, anon, authenticated;

-- 5.2 Dynamically revoke any existing column-level privileges on the six private tables:
-- Scoped strictly to the six F.R.I.D.A.Y. tables in public schema; does not touch other tables.
DO $$
DECLARE
    col_priv RECORD;
    target_grantee TEXT;
BEGIN
    FOR col_priv IN
        SELECT table_name, column_name, grantee, privilege_type
        FROM information_schema.column_privileges
        WHERE table_schema = 'public'
          AND table_name IN ('tools', 'tasks_db', 'long_term_memory', 'experiences', 'system_adaptations', 'chat_history')
          AND grantee IN ('PUBLIC', 'public', 'anon', 'authenticated')
    LOOP
        target_grantee := CASE WHEN UPPER(col_priv.grantee) = 'PUBLIC' THEN 'PUBLIC' ELSE quote_ident(col_priv.grantee) END;
        EXECUTE format(
            'REVOKE %s (%I) ON TABLE public.%I FROM %s',
            col_priv.privilege_type,
            col_priv.column_name,
            col_priv.table_name,
            target_grantee
        );
        RAISE NOTICE 'Revoked column privilege % on public.%.% from %',
            col_priv.privilege_type, col_priv.table_name, col_priv.column_name, col_priv.grantee;
    END LOOP;
END $$;

-- 5.3 Grant full table privileges strictly to the trusted backend service_role:
GRANT ALL PRIVILEGES ON TABLE public.tools TO service_role;
GRANT ALL PRIVILEGES ON TABLE public.tasks_db TO service_role;
GRANT ALL PRIVILEGES ON TABLE public.long_term_memory TO service_role;
GRANT ALL PRIVILEGES ON TABLE public.experiences TO service_role;
GRANT ALL PRIVILEGES ON TABLE public.system_adaptations TO service_role;
GRANT ALL PRIVILEGES ON TABLE public.chat_history TO service_role;


-- ------------------------------------------------------------------------------
-- 6. CONTINGENCY SERVICE_ROLE POLICIES (DEFENSE-IN-DEPTH)
-- ------------------------------------------------------------------------------
-- NOTE: In standard Supabase configurations, 'service_role' has BYPASSRLS and
-- ignores RLS policies. These policies serve as a contingency grant in the event
-- that FORCE ROW LEVEL SECURITY is enabled on any of these tables.
-- Zero policies are granted to 'anon' or 'authenticated', maintaining complete denial.

CREATE POLICY "backend_service_role_tools"
    ON public.tools FOR ALL TO service_role USING (true) WITH CHECK (true);

CREATE POLICY "backend_service_role_tasks"
    ON public.tasks_db FOR ALL TO service_role USING (true) WITH CHECK (true);

CREATE POLICY "backend_service_role_ltm"
    ON public.long_term_memory FOR ALL TO service_role USING (true) WITH CHECK (true);

CREATE POLICY "backend_service_role_experiences"
    ON public.experiences FOR ALL TO service_role USING (true) WITH CHECK (true);

CREATE POLICY "backend_service_role_adaptations"
    ON public.system_adaptations FOR ALL TO service_role USING (true) WITH CHECK (true);

CREATE POLICY "backend_service_role_chat_history"
    ON public.chat_history FOR ALL TO service_role USING (true) WITH CHECK (true);


-- ------------------------------------------------------------------------------
-- 7. RELOAD POSTGREST CACHE
-- ------------------------------------------------------------------------------
NOTIFY pgrst, 'reload schema';
