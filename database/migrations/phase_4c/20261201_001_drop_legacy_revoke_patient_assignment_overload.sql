-- =============================================================================
-- Migration: 20261201_001_drop_legacy_revoke_patient_assignment_overload.sql
-- Module: Phase 4C - Remove Legacy Claimless Assignment Revocation Overload (SEC-02)
-- Safety: Idempotent. Drops ONLY the exact Phase 3B four-argument overload
--         public.revoke_patient_assignment(BIGINT, UUID, VARCHAR, VARCHAR).
--
-- Background:
--   Phase 3B created revoke_patient_assignment(BIGINT, UUID, VARCHAR, VARCHAR), which trusts a
--   caller-supplied revoking-administrator UUID and performs NO actor-claim verification.
--   Phase 3C introduced the protected overload revoke_patient_assignment(BIGINT, VARCHAR, VARCHAR),
--   which derives the actor exclusively from a verified actor claim. Because the argument lists
--   differ, Phase 3C's CREATE OR REPLACE created a second overload instead of replacing the first,
--   leaving the claimless overload executable by exacerbalert_backend.
--
-- Prerequisite: Phase 3B and Phase 3C migrations have been applied.
-- The protected three-argument overload and its privileges are preserved unchanged.
-- =============================================================================

BEGIN;

-- 0. Verification of Authoritative Migration Executor
DO $$
BEGIN
    IF NOT pg_has_role(current_user, 'postgres', 'MEMBER') THEN
        RAISE EXCEPTION 'MIGRATION_HALTED: Migration executor "%" must be a member of "postgres".', current_user;
    END IF;
    RAISE NOTICE 'Migration executor "%" confirmed as member of authoritative role "postgres".', current_user;
END $$;

-- 1. Prerequisite: the protected Phase 3C overload must exist before the legacy overload is removed,
--    so assignment revocation is never left without a protected gateway.
DO $$
BEGIN
    IF pg_catalog.to_regprocedure('public.revoke_patient_assignment(bigint, character varying, character varying)') IS NULL THEN
        RAISE EXCEPTION 'MIGRATION_HALTED: Protected overload public.revoke_patient_assignment(BIGINT, VARCHAR, VARCHAR) does not exist. Apply the Phase 3C migrations first.';
    END IF;
END $$;

-- 2. Drop ONLY the exact legacy four-argument overload (explicit argument types).
DROP FUNCTION IF EXISTS public.revoke_patient_assignment(BIGINT, UUID, VARCHAR, VARCHAR);

-- 3. Post-condition verification (fails the migration, rolling back, if any check does not hold).
DO $$
DECLARE
    v_protected regprocedure := pg_catalog.to_regprocedure(
        'public.revoke_patient_assignment(bigint, character varying, character varying)'
    );
    v_overload_count INTEGER;
BEGIN
    IF pg_catalog.to_regprocedure(
        'public.revoke_patient_assignment(bigint, uuid, character varying, character varying)'
    ) IS NOT NULL THEN
        RAISE EXCEPTION 'MIGRATION_FAILED: Legacy overload revoke_patient_assignment(BIGINT, UUID, VARCHAR, VARCHAR) still exists.';
    END IF;

    SELECT count(*) INTO v_overload_count
    FROM pg_catalog.pg_proc p
    WHERE p.proname = 'revoke_patient_assignment'
      AND p.pronamespace = 'public'::regnamespace;

    IF v_overload_count <> 1 OR v_protected IS NULL THEN
        RAISE EXCEPTION 'MIGRATION_FAILED: Expected exactly one revoke_patient_assignment overload (BIGINT, VARCHAR, VARCHAR), found %.', v_overload_count;
    END IF;

    IF NOT pg_catalog.has_function_privilege('exacerbalert_backend', v_protected, 'EXECUTE') THEN
        RAISE EXCEPTION 'MIGRATION_FAILED: exacerbalert_backend lost EXECUTE on the protected revoke_patient_assignment overload.';
    END IF;

    RAISE NOTICE 'Legacy claimless revoke_patient_assignment overload removed; protected overload preserved.';
END $$;

COMMIT;
