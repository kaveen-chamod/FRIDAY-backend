-- ==============================================================================
-- F.R.I.D.A.Y. SUPABASE SECURITY & COMPATIBILITY VERIFICATION SUITE
-- ==============================================================================
-- Run these read-only verification queries and rollback-safe simulation tests
-- in: Supabase Dashboard -> SQL Editor
-- following the execution of docs/supabase_schema_migration.sql.
-- ==============================================================================

-- ------------------------------------------------------------------------------
-- 1. VERIFY ROW LEVEL SECURITY STATUS ON ALL SIX TABLES
-- ------------------------------------------------------------------------------
-- Expected: rowsecurity = true for all 6 tables.
SELECT schemaname, tablename, rowsecurity
FROM pg_tables
WHERE schemaname = 'public'
  AND tablename IN ('tools', 'tasks_db', 'long_term_memory', 'experiences', 'system_adaptations', 'chat_history')
ORDER BY tablename;


-- ------------------------------------------------------------------------------
-- 2. VERIFY TABLE-LEVEL PRIVILEGES
-- ------------------------------------------------------------------------------
-- Expected: ZERO rows returned for 'anon', 'authenticated', 'PUBLIC', or 'public'.
-- Only 'service_role' (and postgres/superuser) should hold table privileges.
SELECT grantee, table_name, privilege_type
FROM information_schema.role_table_grants
WHERE table_schema = 'public'
  AND table_name IN ('tools', 'tasks_db', 'long_term_memory', 'experiences', 'system_adaptations', 'chat_history')
  AND grantee IN ('anon', 'authenticated', 'PUBLIC', 'public')
ORDER BY table_name, grantee, privilege_type;


-- ------------------------------------------------------------------------------
-- 3. VERIFY COLUMN-LEVEL PRIVILEGES
-- ------------------------------------------------------------------------------
-- Expected: ZERO rows returned for 'anon', 'authenticated', 'PUBLIC', or 'public'.
SELECT grantee, table_name, column_name, privilege_type
FROM information_schema.column_privileges
WHERE table_schema = 'public'
  AND table_name IN ('tools', 'tasks_db', 'long_term_memory', 'experiences', 'system_adaptations', 'chat_history')
  AND grantee IN ('anon', 'authenticated', 'PUBLIC', 'public')
ORDER BY table_name, column_name, grantee;


-- ------------------------------------------------------------------------------
-- 4. AUDIT ACTIVE RLS POLICIES
-- ------------------------------------------------------------------------------
-- Expected: Exactly 1 policy per table targeting 'service_role'.
-- ZERO policies targeting 'anon', 'authenticated', or 'public'.
SELECT tablename, policyname, roles, cmd, qual, with_check
FROM pg_policies
WHERE schemaname = 'public'
  AND tablename IN ('tools', 'tasks_db', 'long_term_memory', 'experiences', 'system_adaptations', 'chat_history')
ORDER BY tablename, policyname;


-- ------------------------------------------------------------------------------
-- 5. VERIFY RECONCILED COLUMNS, DATA TYPES, DEFAULTS, AND NULLABILITY
-- ------------------------------------------------------------------------------
-- Expected:
-- - chat_history: id (UUID), session_id (TEXT), speaker (TEXT NOT NULL),
--   role (TEXT NOT NULL, default 'GUEST'), text (TEXT NOT NULL, default ''), created_at.
--   Legacy columns 'sender' and 'message' preserved.
-- - tools: name (TEXT PK), source, capability, metadata (JSONB), status, created_at, updated_at.
-- - tasks_db: task_id (TEXT PK), trigger_time, task_description, is_completed, repeat_interval, created_at.
-- - long_term_memory: key (TEXT PK), data (JSONB), updated_at.
-- - experiences: experience_id (TEXT PK), domain, problem_signature, lesson_learned, etc.
-- - system_adaptations: version (INTEGER PK), config_json, metrics_json, rationale, status, created_at.
SELECT table_name, column_name, data_type, column_default, is_nullable
FROM information_schema.columns
WHERE table_schema = 'public'
  AND table_name IN ('tools', 'tasks_db', 'long_term_memory', 'experiences', 'system_adaptations', 'chat_history')
ORDER BY table_name, ordinal_position;


-- ------------------------------------------------------------------------------
-- 6. AUDIT DATABASE ROLES & BYPASSRLS STATUS
-- ------------------------------------------------------------------------------
-- Expected:
-- - 'service_role': rolbypassrls = true
-- - 'anon': rolbypassrls = false
-- - 'authenticated': rolbypassrls = false
SELECT rolname, rolsuper, rolbypassrls
FROM pg_roles
WHERE rolname IN ('anon', 'authenticated', 'service_role')
ORDER BY rolname;


-- ------------------------------------------------------------------------------
-- 7. SIMULATION TESTS (TRANSACTION-PROTECTED — ZERO RESIDUAL DATA)
-- ------------------------------------------------------------------------------
-- Executed inside a transaction that is ALWAYS ROLLED BACK.
-- Guarantees no probe data is committed or retained in production tables.

BEGIN;

-- 7.1 Verify 'anon' role cannot perform SELECT, INSERT, UPDATE, or DELETE on private tables
DO $$
DECLARE
    probe_anon_uuid UUID := gen_random_uuid();
BEGIN
    SET LOCAL ROLE anon;

    -- Probe SELECT on all 6 tables
    BEGIN
        PERFORM * FROM public.tools LIMIT 1;
        RAISE EXCEPTION 'SECURITY BREACH: anon was able to SELECT from public.tools!';
    EXCEPTION WHEN insufficient_privilege THEN NULL; END;

    BEGIN
        PERFORM * FROM public.tasks_db LIMIT 1;
        RAISE EXCEPTION 'SECURITY BREACH: anon was able to SELECT from public.tasks_db!';
    EXCEPTION WHEN insufficient_privilege THEN NULL; END;

    BEGIN
        PERFORM * FROM public.long_term_memory LIMIT 1;
        RAISE EXCEPTION 'SECURITY BREACH: anon was able to SELECT from public.long_term_memory!';
    EXCEPTION WHEN insufficient_privilege THEN NULL; END;

    BEGIN
        PERFORM * FROM public.experiences LIMIT 1;
        RAISE EXCEPTION 'SECURITY BREACH: anon was able to SELECT from public.experiences!';
    EXCEPTION WHEN insufficient_privilege THEN NULL; END;

    BEGIN
        PERFORM * FROM public.system_adaptations LIMIT 1;
        RAISE EXCEPTION 'SECURITY BREACH: anon was able to SELECT from public.system_adaptations!';
    EXCEPTION WHEN insufficient_privilege THEN NULL; END;

    BEGIN
        PERFORM * FROM public.chat_history LIMIT 1;
        RAISE EXCEPTION 'SECURITY BREACH: anon was able to SELECT from public.chat_history!';
    EXCEPTION WHEN insufficient_privilege THEN NULL; END;

    -- Probe INSERT into chat_history (valid UUID for id, valid text for session_id, speaker, text, and legacy sender/message)
    BEGIN
        INSERT INTO public.chat_history (id, session_id, speaker, role, text, sender, message) 
        VALUES (probe_anon_uuid, 'test_session', 'anon_probe', 'GUEST', 'test message', 'anon_probe', 'test message');
        RAISE EXCEPTION 'SECURITY BREACH: anon was able to INSERT into public.chat_history!';
    EXCEPTION WHEN insufficient_privilege THEN NULL; END;

    -- Probe UPDATE on tools
    BEGIN
        UPDATE public.tools SET status = 'compromised' WHERE name = 'probe_nonexistent_tool';
        RAISE EXCEPTION 'SECURITY BREACH: anon was able to UPDATE public.tools!';
    EXCEPTION WHEN insufficient_privilege THEN NULL; END;

    -- Probe DELETE on tasks_db
    BEGIN
        DELETE FROM public.tasks_db WHERE task_id = 'probe_nonexistent_task';
        RAISE EXCEPTION 'SECURITY BREACH: anon was able to DELETE from public.tasks_db!';
    EXCEPTION WHEN insufficient_privilege THEN NULL; END;

    RAISE NOTICE 'CHECK 1 PASSED: anon role was properly denied all SELECT, INSERT, UPDATE, DELETE access.';
END $$;


-- 7.2 Verify 'authenticated' role cannot perform SELECT, INSERT, UPDATE, or DELETE on private tables
DO $$
DECLARE
    probe_auth_task_id TEXT := 'probe_auth_' || replace(gen_random_uuid()::text, '-', '');
BEGIN
    SET LOCAL ROLE authenticated;

    -- Probe SELECT
    BEGIN
        PERFORM * FROM public.long_term_memory LIMIT 1;
        RAISE EXCEPTION 'SECURITY BREACH: authenticated was able to SELECT from public.long_term_memory!';
    EXCEPTION WHEN insufficient_privilege THEN NULL; END;

    -- Probe INSERT
    BEGIN
        INSERT INTO public.tasks_db (task_id, trigger_time, task_description) 
        VALUES (probe_auth_task_id, now(), 'unauthorized task');
        RAISE EXCEPTION 'SECURITY BREACH: authenticated was able to INSERT into public.tasks_db!';
    EXCEPTION WHEN insufficient_privilege THEN NULL; END;

    -- Probe UPDATE
    BEGIN
        UPDATE public.system_adaptations SET status = 'compromised' WHERE version = -999999;
        RAISE EXCEPTION 'SECURITY BREACH: authenticated was able to UPDATE public.system_adaptations!';
    EXCEPTION WHEN insufficient_privilege THEN NULL; END;

    -- Probe DELETE
    BEGIN
        DELETE FROM public.experiences WHERE experience_id = 'probe_nonexistent_exp';
        RAISE EXCEPTION 'SECURITY BREACH: authenticated was able to DELETE from public.experiences!';
    EXCEPTION WHEN insufficient_privilege THEN NULL; END;

    RAISE NOTICE 'CHECK 2 PASSED: authenticated role was properly denied all SELECT, INSERT, UPDATE, DELETE access.';
END $$;


-- 7.3 Verify 'service_role' has full operational CRUD access across ALL SIX TABLES
DO $$
DECLARE
    probe_id TEXT := 'probe_check_' || replace(gen_random_uuid()::text, '-', '');
    probe_chat_id UUID := gen_random_uuid();
    probe_ver INTEGER := -999999;
BEGIN
    SET LOCAL ROLE service_role;

    -- Table 1: tools (SELECT, INSERT, UPDATE, DELETE)
    PERFORM * FROM public.tools LIMIT 1;
    INSERT INTO public.tools (name, source, capability, status)
    VALUES (probe_id, '# probe source', 'test_cap', 'staged');
    PERFORM * FROM public.tools WHERE name = probe_id;
    UPDATE public.tools SET status = 'verified' WHERE name = probe_id;
    DELETE FROM public.tools WHERE name = probe_id;
    RAISE NOTICE '  - Table 1/6 (public.tools): Full CRUD verified.';

    -- Table 2: tasks_db (SELECT, INSERT, UPDATE, DELETE)
    PERFORM * FROM public.tasks_db LIMIT 1;
    INSERT INTO public.tasks_db (task_id, trigger_time, task_description, is_completed)
    VALUES (probe_id, now(), 'probe task description', false);
    PERFORM * FROM public.tasks_db WHERE task_id = probe_id;
    UPDATE public.tasks_db SET is_completed = true WHERE task_id = probe_id;
    DELETE FROM public.tasks_db WHERE task_id = probe_id;
    RAISE NOTICE '  - Table 2/6 (public.tasks_db): Full CRUD verified.';

    -- Table 3: long_term_memory (SELECT, INSERT, UPDATE, DELETE)
    PERFORM * FROM public.long_term_memory LIMIT 1;
    INSERT INTO public.long_term_memory (key, data)
    VALUES (probe_id, '{"probe_active": true}'::jsonb);
    PERFORM * FROM public.long_term_memory WHERE key = probe_id;
    UPDATE public.long_term_memory SET data = '{"probe_active": false}'::jsonb WHERE key = probe_id;
    DELETE FROM public.long_term_memory WHERE key = probe_id;
    RAISE NOTICE '  - Table 3/6 (public.long_term_memory): Full CRUD verified.';

    -- Table 4: experiences (SELECT, INSERT, UPDATE, DELETE)
    PERFORM * FROM public.experiences LIMIT 1;
    INSERT INTO public.experiences (experience_id, domain, problem_signature, lesson_learned)
    VALUES (probe_id, 'verification_test', 'probe_sig', 'probe_lesson');
    PERFORM * FROM public.experiences WHERE experience_id = probe_id;
    UPDATE public.experiences SET repeat_count = 5 WHERE experience_id = probe_id;
    DELETE FROM public.experiences WHERE experience_id = probe_id;
    RAISE NOTICE '  - Table 4/6 (public.experiences): Full CRUD verified.';

    -- Table 5: system_adaptations (SELECT, INSERT, UPDATE, DELETE)
    PERFORM * FROM public.system_adaptations LIMIT 1;
    INSERT INTO public.system_adaptations (version, config_json, metrics_json, rationale, status)
    VALUES (probe_ver, '{"test": 1}'::jsonb, '{}'::jsonb, 'probe rationale', 'active');
    PERFORM * FROM public.system_adaptations WHERE version = probe_ver;
    UPDATE public.system_adaptations SET status = 'archived' WHERE version = probe_ver;
    DELETE FROM public.system_adaptations WHERE version = probe_ver;
    RAISE NOTICE '  - Table 5/6 (public.system_adaptations): Full CRUD verified.';

    -- Table 6: chat_history (SELECT, INSERT, UPDATE, DELETE)
    -- Uses valid UUID for id, valid text for session_id, speaker, role, text, and legacy sender/message
    PERFORM * FROM public.chat_history LIMIT 1;
    INSERT INTO public.chat_history (id, session_id, speaker, role, text, sender, message)
    VALUES (probe_chat_id, 'probe_session', 'probe_speaker', 'GUEST', 'probe text message', 'probe_speaker', 'probe text message');
    PERFORM * FROM public.chat_history WHERE id = probe_chat_id;
    UPDATE public.chat_history SET text = 'updated probe text' WHERE id = probe_chat_id;
    DELETE FROM public.chat_history WHERE id = probe_chat_id;
    RAISE NOTICE '  - Table 6/6 (public.chat_history): Full CRUD verified.';

    RAISE NOTICE 'CHECK 3 PASSED: Full CRUD (SELECT, INSERT, UPDATE, DELETE) verified across ALL SIX private tables.';
END $$;

-- ALWAYS ROLL BACK THE TRANSACTION TO LEAVE ZERO TRACE
ROLLBACK;
