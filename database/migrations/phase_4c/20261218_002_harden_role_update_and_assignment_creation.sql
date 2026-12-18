-- =============================================================================
-- Migration: 20261218_002_harden_role_update_and_assignment_creation.sql
-- Module: Phase 4C - Gateway Correctness Hardening (SEC-07, BUG-09)
-- Safety: Idempotent (CREATE OR REPLACE with identical signatures). Owned by postgres,
--         SECURITY DEFINER with fixed search_path; privileges re-affirmed unchanged.
--
-- Changes relative to Phase 3C (20261128_002_create_protected_write_functions.sql):
--   1. public.update_user_role: the requested role must equal the "new_role" field of the verified
--      actor claim (raises NEW_ROLE_MISMATCH, SQLSTATE 28000). Previously only the target user was bound.
--   2. public.create_patient_assignment: FOUND is captured immediately after the target-clinician
--      SELECT, so a missing clinician raises TARGET_CLINICIAN_NOT_FOUND in both lock orders. Previously
--      a later PERFORM reset FOUND and the error surfaced as TARGET_NOT_A_CLINICIAN.
-- All other behaviour of both functions is unchanged.
--
-- Prerequisite: Phase 3B and Phase 3C migrations have been applied.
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

-- -----------------------------------------------------------------------------
-- Function 1: Protected Patient Assignment Creation (BUG-09 fix)
-- -----------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION public.create_patient_assignment(
    p_clinician_id UUID,
    p_patient_id BIGINT,
    p_client_ip VARCHAR DEFAULT NULL,
    p_user_agent VARCHAR DEFAULT NULL
)
RETURNS public.clinician_patient_assignments
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v_claim RECORD;
    v_admin_id UUID;
    v_admin_email VARCHAR;
    v_record public.clinician_patient_assignments;
    v_target_role VARCHAR;
    v_target_banned TIMESTAMPTZ;
    v_target_deleted TIMESTAMPTZ;
    v_res_id VARCHAR;
    v_first_id UUID;
    v_second_id UUID;
    v_target_found BOOLEAN := FALSE;
BEGIN
    -- 1. Authoritative Claim Verification
    -- Expected action: CREATE_ASSIGNMENT, resource: ASSIGNMENT:clinician_id:patient_id
    -- Pass p_lock_actor := FALSE to defer actor locking so both auth.users rows
    -- (Administrator and Clinician) are locked in deterministic ascending UUID order.
    v_res_id := p_clinician_id::text || ':' || p_patient_id::text;
    SELECT * INTO v_claim
    FROM auth_internal.verify_actor_claim(
        'CREATE_ASSIGNMENT',
        'ASSIGNMENT',
        v_res_id,
        p_patient_id,
        p_clinician_id,
        p_lock_actor := FALSE
    );

    v_admin_id := v_claim.sub;

    -- Verify actor holds administrator role
    IF v_claim.role != 'administrator' THEN
        RAISE EXCEPTION 'FORBIDDEN_ROLE: Only administrators can create patient assignments, got "%".', v_claim.role USING ERRCODE = '28000';
    END IF;

    -- 2. Deterministic Same-Table Locking on auth.users in Ascending UUID Order
    -- Locks both Administrator and Target Clinician FOR SHARE in LEAST() then GREATEST() order
    -- to prevent lock-inversion deadlocks across mixed gateway operations.
    v_first_id := LEAST(v_admin_id, p_clinician_id);
    v_second_id := GREATEST(v_admin_id, p_clinician_id);

    IF v_first_id = v_admin_id THEN
        -- Lock Administrator first (FOR SHARE and verify)
        PERFORM auth_internal.verify_actor_account_state(v_admin_id, v_claim.role, FALSE);

        -- Lock Target Clinician second (FOR SHARE and verify)
        SELECT
            (u.raw_app_meta_data->>'role')::VARCHAR,
            u.banned_until,
            u.deleted_at
        INTO v_target_role, v_target_banned, v_target_deleted
        FROM auth.users u
        WHERE u.id = p_clinician_id
        FOR SHARE;
        -- Capture FOUND here: a later PERFORM would overwrite it (SEC audit BUG-09).
        v_target_found := FOUND;
    ELSE
        -- Lock Target Clinician first (FOR SHARE and verify)
        SELECT
            (u.raw_app_meta_data->>'role')::VARCHAR,
            u.banned_until,
            u.deleted_at
        INTO v_target_role, v_target_banned, v_target_deleted
        FROM auth.users u
        WHERE u.id = p_clinician_id
        FOR SHARE;
        -- Capture FOUND here: a later PERFORM would overwrite it (SEC audit BUG-09).
        v_target_found := FOUND;

        -- Lock Administrator second (FOR SHARE and verify)
        PERFORM auth_internal.verify_actor_account_state(v_admin_id, v_claim.role, FALSE);
    END IF;

    IF NOT v_target_found THEN
        RAISE EXCEPTION 'TARGET_CLINICIAN_NOT_FOUND: User with ID % does not exist.', p_clinician_id;
    END IF;

    IF v_target_deleted IS NOT NULL THEN
        RAISE EXCEPTION 'TARGET_CLINICIAN_DELETED: Target clinician % is deleted.', p_clinician_id;
    END IF;

    IF v_target_banned IS NOT NULL AND v_target_banned > pg_catalog.clock_timestamp() THEN
        RAISE EXCEPTION 'TARGET_CLINICIAN_BANNED: Target clinician % is banned.', p_clinician_id;
    END IF;

    IF v_target_role IS NULL OR v_target_role != 'clinician' THEN
        RAISE EXCEPTION 'TARGET_NOT_A_CLINICIAN: User % has role "%", must be clinician.', p_clinician_id, v_target_role;
    END IF;

    -- 3. Verify target patient exists and lock FOR SHARE to prevent concurrent deletion
    IF NOT EXISTS (SELECT 1 FROM public.patients WHERE id = p_patient_id FOR SHARE) THEN
        RAISE EXCEPTION 'PATIENT_NOT_FOUND: Patient with ID % does not exist.', p_patient_id;
    END IF;

    -- 4. Verify no active duplicate assignment exists
    IF EXISTS (
        SELECT 1 FROM public.clinician_patient_assignments
        WHERE clinician_id = p_clinician_id
          AND patient_id = p_patient_id
          AND revoked_at IS NULL
    ) THEN
        RAISE EXCEPTION 'DUPLICATE_ACTIVE_ASSIGNMENT: Active assignment already exists for clinician % and patient %.', p_clinician_id, p_patient_id USING ERRCODE = '23505';
    END IF;

    -- 5. Fetch administrator email for audit log
    SELECT u.email::VARCHAR INTO v_admin_email
    FROM auth.users u
    WHERE u.id = v_admin_id;

    -- 6. Atomically insert assignment row
    INSERT INTO public.clinician_patient_assignments (
        clinician_id,
        patient_id,
        assigned_by,
        assigned_at
    ) VALUES (
        p_clinician_id,
        p_patient_id,
        v_admin_id,
        pg_catalog.now()
    )
    RETURNING * INTO v_record;

    -- 7. Atomically record audit event
    INSERT INTO public.audit_events (
        event_type,
        actor_id,
        actor_email,
        actor_role,
        target_type,
        target_id,
        action,
        details,
        ip_address,
        user_agent,
        created_at
    ) VALUES (
        'PATIENT_ASSIGNMENT_CREATED',
        v_admin_id,
        v_admin_email,
        'administrator',
        'ASSIGNMENT',
        v_record.id::VARCHAR,
        'CREATE_ASSIGNMENT',
        pg_catalog.json_build_object(
            'assignment_id', v_record.id,
            'clinician_id', p_clinician_id,
            'patient_id', p_patient_id,
            'assigned_by', v_admin_id
        )::jsonb,
        p_client_ip,
        p_user_agent,
        pg_catalog.now()
    );

    RETURN v_record;
END;
$$;

ALTER FUNCTION public.create_patient_assignment(UUID, BIGINT, VARCHAR, VARCHAR) OWNER TO postgres;
REVOKE ALL ON FUNCTION public.create_patient_assignment(UUID, BIGINT, VARCHAR, VARCHAR) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.create_patient_assignment(UUID, BIGINT, VARCHAR, VARCHAR) TO exacerbalert_backend;


-- -----------------------------------------------------------------------------
-- Function 2: Protected User Role Update (SEC-07 new_role binding)
-- -----------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION public.update_user_role(
    p_user_id UUID,
    p_role VARCHAR,
    p_client_ip VARCHAR DEFAULT NULL,
    p_user_agent VARCHAR DEFAULT NULL
)
RETURNS TABLE (
    id UUID,
    email VARCHAR,
    role VARCHAR,
    patient_ids JSONB,
    created_at TIMESTAMPTZ
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v_claim RECORD;
    v_admin_id UUID;
    v_admin_email VARCHAR;
    v_target_user auth.users%ROWTYPE;
    v_app_meta JSONB;
    v_old_role VARCHAR;
    v_res_id VARCHAR;
    v_first_id UUID;
    v_second_id UUID;
    v_claim_new_role VARCHAR;
BEGIN
    -- 1. Input Validation
    IF p_role NOT IN ('clinician', 'administrator') THEN
        RAISE EXCEPTION 'INVALID_ROLE: Role "%" is not valid. Must be "clinician" or "administrator".', p_role USING ERRCODE = '22023';
    END IF;

    -- 2. Authoritative Claim Verification
    -- Expected action: UPDATE_ROLE, resource: USER:p_user_id
    -- We pass p_lock_actor := FALSE because multiple auth.users rows must be locked
    -- in deterministic UUID order to prevent reciprocal deadlocks.
    v_res_id := p_user_id::text;
    SELECT * INTO v_claim
    FROM auth_internal.verify_actor_claim(
        'UPDATE_ROLE',
        'USER',
        v_res_id,
        p_lock_actor := FALSE
    );

    v_admin_id := v_claim.sub;

    -- Verify actor holds administrator role
    IF v_claim.role != 'administrator' THEN
        RAISE EXCEPTION 'FORBIDDEN_ROLE: Only administrators can update user roles, got "%".', v_claim.role USING ERRCODE = '28000';
    END IF;

    -- Enforce self-demotion protection in SQL
    IF v_admin_id = p_user_id AND p_role != 'administrator' THEN
        RAISE EXCEPTION 'SELF_DEMOTION_FORBIDDEN: Administrators cannot remove their own administrator privileges.' USING ERRCODE = '28000';
    END IF;

    -- Bind the requested role to the verified actor claim (SEC-07). The claim was verified above in this
    -- transaction (signature, expiry, single-use JTI), so its payload can be trusted here.
    v_claim_new_role := (
        pg_catalog.convert_from(
            auth_internal.base64url_decode(
                pg_catalog.split_part(pg_catalog.current_setting('app.actor_claims', true), '.', 2)
            ),
            'UTF8'
        )::jsonb
    ) ->> 'new_role';

    IF v_claim_new_role IS NULL OR v_claim_new_role != p_role THEN
        RAISE EXCEPTION 'NEW_ROLE_MISMATCH: Claim authorized new_role "%", requested "%".', v_claim_new_role, p_role USING ERRCODE = '28000';
    END IF;

    -- 3. Deterministic Same-Table Locking on auth.users
    -- To eliminate reciprocal deadlocks between concurrent administrator operations,
    -- multiple rows in auth.users MUST be locked in ascending UUID order.
    IF v_admin_id = p_user_id THEN
        -- Case A: Self-mutation. Lock single row FOR UPDATE and verify account state.
        PERFORM auth_internal.verify_actor_account_state(v_admin_id, v_claim.role, TRUE);

        SELECT * INTO v_target_user
        FROM auth.users
        WHERE auth.users.id = p_user_id;

        IF NOT FOUND THEN
            RAISE EXCEPTION 'TARGET_USER_NOT_FOUND: User with ID % does not exist.', p_user_id USING ERRCODE = 'P0002';
        END IF;

        IF v_target_user.deleted_at IS NOT NULL THEN
            RAISE EXCEPTION 'TARGET_USER_DELETED: User with ID % is deleted.', p_user_id USING ERRCODE = '28000';
        END IF;
    ELSE
        -- Case B: Two distinct auth.users rows.
        -- Deterministic ordering: lock LEAST(v_admin_id, p_user_id) first, then GREATEST(v_admin_id, p_user_id).
        v_first_id := LEAST(v_admin_id, p_user_id);
        v_second_id := GREATEST(v_admin_id, p_user_id);

        IF v_first_id = v_admin_id THEN
            -- First row is Actor (lock FOR SHARE and verify), second row is Target (lock FOR UPDATE)
            PERFORM auth_internal.verify_actor_account_state(v_admin_id, v_claim.role, FALSE);

            SELECT * INTO v_target_user
            FROM auth.users
            WHERE auth.users.id = p_user_id
            FOR UPDATE;

            IF NOT FOUND THEN
                RAISE EXCEPTION 'TARGET_USER_NOT_FOUND: User with ID % does not exist.', p_user_id USING ERRCODE = 'P0002';
            END IF;

            IF v_target_user.deleted_at IS NOT NULL THEN
                RAISE EXCEPTION 'TARGET_USER_DELETED: User with ID % is deleted.', p_user_id USING ERRCODE = '28000';
            END IF;
        ELSE
            -- First row is Target (lock FOR UPDATE), second row is Actor (lock FOR SHARE and verify)
            SELECT * INTO v_target_user
            FROM auth.users
            WHERE auth.users.id = p_user_id
            FOR UPDATE;

            IF NOT FOUND THEN
                RAISE EXCEPTION 'TARGET_USER_NOT_FOUND: User with ID % does not exist.', p_user_id USING ERRCODE = 'P0002';
            END IF;

            IF v_target_user.deleted_at IS NOT NULL THEN
                RAISE EXCEPTION 'TARGET_USER_DELETED: User with ID % is deleted.', p_user_id USING ERRCODE = '28000';
            END IF;

            PERFORM auth_internal.verify_actor_account_state(v_admin_id, v_claim.role, FALSE);
        END IF;
    END IF;

    v_app_meta := COALESCE(v_target_user.raw_app_meta_data, '{}'::jsonb);
    v_old_role := v_app_meta->>'role';

    -- 3. Update raw_app_meta_data with new role and roles array
    v_app_meta := jsonb_set(v_app_meta, '{role}', to_jsonb(p_role::text));
    v_app_meta := jsonb_set(v_app_meta, '{roles}', to_jsonb(ARRAY[p_role::text]));

    UPDATE auth.users
    SET raw_app_meta_data = v_app_meta
    WHERE auth.users.id = p_user_id;

    -- 4. Fetch administrator email for audit log
    SELECT u.email::VARCHAR INTO v_admin_email
    FROM auth.users u
    WHERE u.id = v_admin_id;

    -- 5. Atomically insert audit event
    INSERT INTO public.audit_events (
        event_type,
        actor_id,
        actor_email,
        actor_role,
        target_type,
        target_id,
        action,
        details,
        ip_address,
        user_agent,
        created_at
    ) VALUES (
        'USER_ROLE_UPDATED',
        v_admin_id,
        v_admin_email,
        'administrator',
        'USER',
        p_user_id::VARCHAR,
        'UPDATE_ROLE',
        pg_catalog.json_build_object(
            'user_id', p_user_id,
            'old_role', v_old_role,
            'new_role', p_role,
            'updated_by', v_admin_id
        )::jsonb,
        p_client_ip,
        p_user_agent,
        pg_catalog.now()
    );

    RETURN QUERY
    SELECT
        v_target_user.id,
        v_target_user.email::VARCHAR,
        p_role::VARCHAR,
        COALESCE(v_app_meta->'patient_ids', '[]'::jsonb),
        v_target_user.created_at;
END;
$$;

ALTER FUNCTION public.update_user_role(UUID, VARCHAR, VARCHAR, VARCHAR) OWNER TO postgres;
REVOKE ALL ON FUNCTION public.update_user_role(UUID, VARCHAR, VARCHAR, VARCHAR) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.update_user_role(UUID, VARCHAR, VARCHAR, VARCHAR) TO exacerbalert_backend;

COMMIT;
