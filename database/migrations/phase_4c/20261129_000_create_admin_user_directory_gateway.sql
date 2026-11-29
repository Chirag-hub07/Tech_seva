-- =============================================================================
-- Migration: 20261129_000_create_admin_user_directory_gateway.sql
-- Module: Phase 4C.1 - Narrowly Scoped Administrator User-Directory Gateway
-- Safety: Owned by postgres, SECURITY DEFINER with fixed search_path.
--         Verifies short-lived actor claims via auth_internal.verify_actor_claim,
--         returns only non-secret directory fields, and derives patient_ids
--         exclusively from public.clinician_patient_assignments.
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

-- 1. Narrowly Scoped Administrator User-Directory Gateway Function
CREATE OR REPLACE FUNCTION public.list_auth_users_for_admin()
RETURNS TABLE (
    id UUID,
    email VARCHAR,
    role VARCHAR,
    patient_ids BIGINT[],
    created_at TIMESTAMPTZ
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v_claim RECORD;
BEGIN
    -- Verify short-lived actor claim and authoritative administrator account status
    SELECT * INTO v_claim
    FROM auth_internal.verify_actor_claim(
        'LIST_USERS',
        'USER_DIRECTORY',
        'ALL'
    );

    IF v_claim.role != 'administrator' THEN
        RAISE EXCEPTION 'FORBIDDEN_ROLE: Only administrators can list the user directory, got "%".', v_claim.role
            USING ERRCODE = '28000';
    END IF;

    RETURN QUERY
    SELECT
        u.id,
        u.email::VARCHAR,
        LOWER(NULLIF(u.raw_app_meta_data->>'role', ''))::VARCHAR AS role,
        COALESCE(
            (
                SELECT ARRAY_AGG(cpa.patient_id ORDER BY cpa.patient_id ASC)
                FROM public.clinician_patient_assignments cpa
                WHERE cpa.clinician_id = u.id
                  AND cpa.revoked_at IS NULL
            ),
            ARRAY[]::BIGINT[]
        ) AS patient_ids,
        u.created_at
    FROM auth.users u
    WHERE u.deleted_at IS NULL
    ORDER BY u.created_at DESC NULLS LAST;
END;
$$;

ALTER FUNCTION public.list_auth_users_for_admin() OWNER TO postgres;

REVOKE ALL ON FUNCTION public.list_auth_users_for_admin() FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.list_auth_users_for_admin() TO exacerbalert_backend;

COMMIT;
