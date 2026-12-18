-- =============================================================================
-- Migration: 20261128_001_create_crypto_and_claim_verification.sql
-- Module: Phase 3C - Base64URL, Constant-Time Comparison & Actor Claim Verification
-- Safety: Owned by postgres, SECURITY DEFINER with fixed search_path.
-- =============================================================================

BEGIN;

-- 1. Ensure extensions schema and pgcrypto exist
CREATE SCHEMA IF NOT EXISTS extensions;
CREATE EXTENSION IF NOT EXISTS pgcrypto WITH SCHEMA extensions;

-- 2. Strict unpadded Base64URL decoder
CREATE OR REPLACE FUNCTION auth_internal.base64url_decode(p_input TEXT)
RETURNS BYTEA
LANGUAGE plpgsql
IMMUTABLE
STRICT
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v_normalized TEXT;
    v_mod INT;
    v_padded TEXT;
BEGIN
    IF length(p_input) > 8192 THEN
        RAISE EXCEPTION 'BASE64URL_OVERFLOW: Input length exceeds 8192 characters.' USING ERRCODE = '22023';
    END IF;
    IF p_input !~ '^[A-Za-z0-9_-]*$' THEN
        RAISE EXCEPTION 'INVALID_BASE64URL_CHARACTERS: Non-Base64URL characters detected.' USING ERRCODE = '22023';
    END IF;
    v_normalized := pg_catalog.translate(p_input, '-_', '+/');
    v_mod := length(v_normalized) % 4;
    IF v_mod = 0 THEN
        v_padded := v_normalized;
    ELSIF v_mod = 2 THEN
        v_padded := v_normalized || '==';
    ELSIF v_mod = 3 THEN
        v_padded := v_normalized || '=';
    ELSE
        RAISE EXCEPTION 'INVALID_BASE64URL_LENGTH: Modulo-1 length is invalid for Base64.' USING ERRCODE = '22023';
    END IF;
    RETURN pg_catalog.decode(v_padded, 'base64');
END;
$$;

ALTER FUNCTION auth_internal.base64url_decode(TEXT) OWNER TO postgres;
REVOKE ALL ON FUNCTION auth_internal.base64url_decode(TEXT) FROM PUBLIC, anon, authenticated, exacerbalert_backend;


-- 3. Fixed-length 32-byte comparison without early exit
-- -----------------------------------------------------------------------------
-- Constant-Time Comparison Evaluation & Guarantees:
--
-- Security Guarantees:
-- 1. Fixed Iteration Count: Always iterates over all 32 bytes (indices 0..31)
--    when input lengths are both 32 bytes.
-- 2. Loop-Invariant Evaluation Without Early Exit: Employs bitwise XOR and
--    OR-accumulation (v_diff := v_diff | (a[i] # b[i])) across every byte without
--    short-circuiting on mismatches.
-- 3. Mitigation of Timing Discrepancies: Eliminates character-by-character timing
--    side-channel attacks where an attacker measures response latency to guess
--    successive bytes of a valid HMAC digest.
--
-- Explicit Limitations & Architectural Context:
-- 1. No Microarchitectural / Hardware Constant-Time Guarantee: This function is
--    interpreted PL/pgSQL bytecode executed inside the PostgreSQL database engine.
--    Because it operates within a high-level runtime on modern superscalar CPUs with
--    branch predictors, instruction pipelines, and CPU cache hierarchies, it CANNOT
--    guarantee cycle-accurate microarchitectural constant execution time.
-- 2. Immediate Length Failure: If either input is not exactly 32 bytes, the function
--    returns false immediately (this function is strictly designed for 32-byte SHA-256 digests).
-- 3. Defense-in-Depth Model: Bytecode timing side channels are further mitigated by:
--    a. Single-use JTI replay protection (preventing repeated query timing amplification).
--    b. Bounded token lifetime (30-second TTL prevents long-term oracle timing analysis).
--    c. Database isolation (the function is in auth_internal, accessible only by postgres).
-- -----------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION auth_internal.fixed_time_eq_32(a BYTEA, b BYTEA)
RETURNS BOOLEAN
LANGUAGE plpgsql
IMMUTABLE
STRICT
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v_diff INT := 0;
    i INT;
BEGIN
    IF pg_catalog.length(a) != 32 OR pg_catalog.length(b) != 32 THEN
        RETURN false;
    END IF;
    -- Full 32-iteration fixed loop without early termination
    FOR i IN 0..31 LOOP
        v_diff := v_diff | (pg_catalog.get_byte(a, i) # pg_catalog.get_byte(b, i));
    END LOOP;
    RETURN v_diff = 0;
END;
$$;

ALTER FUNCTION auth_internal.fixed_time_eq_32(BYTEA, BYTEA) OWNER TO postgres;
REVOKE ALL ON FUNCTION auth_internal.fixed_time_eq_32(BYTEA, BYTEA) FROM PUBLIC, anon, authenticated, exacerbalert_backend;


-- 4. Shared Actor Account Verification Helper
-- Used by verify_actor_claim and multi-row gateways (e.g., update_user_role)
-- to enforce authoritative account status, ban/deletion checks, and role invariants.
CREATE OR REPLACE FUNCTION auth_internal.verify_actor_account_state(
    p_actor_id UUID,
    p_expected_role VARCHAR,
    p_for_update BOOLEAN DEFAULT FALSE
)
RETURNS VOID
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v_db_role VARCHAR;
    v_banned_until TIMESTAMPTZ;
    v_deleted_at TIMESTAMPTZ;
    v_now TIMESTAMPTZ := pg_catalog.clock_timestamp();
BEGIN
    IF p_for_update THEN
        SELECT
            (u.raw_app_meta_data->>'role')::VARCHAR,
            u.banned_until,
            u.deleted_at
        INTO v_db_role, v_banned_until, v_deleted_at
        FROM auth.users u
        WHERE u.id = p_actor_id
        FOR UPDATE;
    ELSE
        SELECT
            (u.raw_app_meta_data->>'role')::VARCHAR,
            u.banned_until,
            u.deleted_at
        INTO v_db_role, v_banned_until, v_deleted_at
        FROM auth.users u
        WHERE u.id = p_actor_id
        FOR SHARE;
    END IF;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'ACCOUNT_NOT_FOUND: Authenticated subject user % does not exist.', p_actor_id USING ERRCODE = '28000';
    END IF;

    IF v_deleted_at IS NOT NULL THEN
        RAISE EXCEPTION 'ACCOUNT_DELETED: Authenticated subject user % is deleted.', p_actor_id USING ERRCODE = '28000';
    END IF;

    IF v_banned_until IS NOT NULL AND v_banned_until > v_now THEN
        RAISE EXCEPTION 'ACCOUNT_BANNED: Authenticated subject user % is banned until %.', p_actor_id, v_banned_until USING ERRCODE = '28000';
    END IF;

    IF v_db_role IS NULL OR v_db_role != p_expected_role THEN
        RAISE EXCEPTION 'ROLE_REVOKED: Database role "%" does not match claim role "%".', v_db_role, p_expected_role USING ERRCODE = '28000';
    END IF;
END;
$$;

ALTER FUNCTION auth_internal.verify_actor_account_state(UUID, VARCHAR, BOOLEAN) OWNER TO postgres;
REVOKE ALL ON FUNCTION auth_internal.verify_actor_account_state(UUID, VARCHAR, BOOLEAN) FROM PUBLIC, anon, authenticated, exacerbalert_backend;


-- 5. Central Actor Claim Verification Engine
DROP FUNCTION IF EXISTS auth_internal.verify_actor_claim(VARCHAR, VARCHAR, VARCHAR, BIGINT, UUID);
DROP FUNCTION IF EXISTS auth_internal.verify_actor_claim(VARCHAR, VARCHAR, VARCHAR, BIGINT, UUID, BOOLEAN);

CREATE OR REPLACE FUNCTION auth_internal.verify_actor_claim(
    p_expected_action VARCHAR,
    p_expected_res_type VARCHAR,
    p_expected_res_id VARCHAR,
    p_target_patient_id BIGINT DEFAULT NULL,
    p_target_clinician_id UUID DEFAULT NULL,
    p_lock_actor BOOLEAN DEFAULT TRUE
)
RETURNS TABLE (
    sub UUID,
    role VARCHAR,
    jti UUID,
    iat TIMESTAMPTZ,
    exp TIMESTAMPTZ
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v_raw_token TEXT;
    v_parts TEXT[];
    v_hdr_b64 TEXT;
    v_pay_b64 TEXT;
    v_sig_b64 TEXT;
    v_hdr JSONB;
    v_pay JSONB;
    v_kid VARCHAR(64);
    v_secret BYTEA;
    v_sig BYTEA;
    v_expected_sig BYTEA;
    v_sub UUID;
    v_role VARCHAR;
    v_jti UUID;
    v_iat_epoch BIGINT;
    v_exp_epoch BIGINT;
    v_iat TIMESTAMPTZ;
    v_exp TIMESTAMPTZ;
    v_now TIMESTAMPTZ;
    v_db_role VARCHAR;
    v_banned_until TIMESTAMPTZ;
    v_deleted_at TIMESTAMPTZ;
BEGIN
    -- Step 1: Read transaction-local token
    BEGIN
        v_raw_token := pg_catalog.current_setting('app.actor_claims', true);
    EXCEPTION WHEN OTHERS THEN
        v_raw_token := NULL;
    END;

    IF v_raw_token IS NULL OR pg_catalog.length(trim(v_raw_token)) = 0 THEN
        RAISE EXCEPTION 'NO_ACTOR_CLAIM: No actor claim found in transaction context (app.actor_claims).' USING ERRCODE = '28000';
    END IF;

    -- Step 2: Split token into exactly 3 segments: header.payload.signature
    v_parts := pg_catalog.string_to_array(v_raw_token, '.');
    IF pg_catalog.array_length(v_parts, 1) != 3 THEN
        RAISE EXCEPTION 'MALFORMED_CLAIM: Token must contain exactly 3 segments separated by dots.' USING ERRCODE = '22023';
    END IF;

    v_hdr_b64 := v_parts[1];
    v_pay_b64 := v_parts[2];
    v_sig_b64 := v_parts[3];

    -- Step 3: Parse and validate Header
    BEGIN
        v_hdr := pg_catalog.convert_from(auth_internal.base64url_decode(v_hdr_b64), 'UTF8')::jsonb;
    EXCEPTION WHEN OTHERS THEN
        RAISE EXCEPTION 'MALFORMED_HEADER: Unable to decode and parse header JSON.' USING ERRCODE = '22023';
    END;

    IF (v_hdr->>'alg') IS NULL OR (v_hdr->>'alg') != 'HS256' THEN
        RAISE EXCEPTION 'UNSUPPORTED_ALGORITHM: alg must be HS256, got "%"', v_hdr->>'alg' USING ERRCODE = '22023';
    END IF;

    IF (v_hdr->>'typ') IS NULL OR (v_hdr->>'typ') != 'EA-ACTOR-CLAIM' THEN
        RAISE EXCEPTION 'INVALID_TOKEN_TYPE: typ must be EA-ACTOR-CLAIM, got "%"', v_hdr->>'typ' USING ERRCODE = '22023';
    END IF;

    v_kid := v_hdr->>'kid';
    IF v_kid IS NULL OR pg_catalog.length(trim(v_kid)) = 0 THEN
        RAISE EXCEPTION 'MISSING_KID: Header missing signing key identifier (kid).' USING ERRCODE = '22023';
    END IF;

    -- Step 4: Resolve Active Signing Key
    SELECT k.secret INTO v_secret
    FROM auth_internal.signing_keys k
    WHERE k.kid = v_kid
      AND k.is_active = true
      AND (k.expires_at IS NULL OR k.expires_at > pg_catalog.clock_timestamp());

    IF NOT FOUND OR v_secret IS NULL THEN
        RAISE EXCEPTION 'UNKNOWN_OR_INACTIVE_KEY: Signing key "%" is unknown, expired, or inactive.', v_kid USING ERRCODE = '28000';
    END IF;

    -- Step 5: Verify Signature (Exact ASCII bytes of header.payload)
    BEGIN
        v_sig := auth_internal.base64url_decode(v_sig_b64);
    EXCEPTION WHEN OTHERS THEN
        RAISE EXCEPTION 'INVALID_SIGNATURE_ENCODING: Unable to decode Base64URL signature.' USING ERRCODE = '22023';
    END;

    IF pg_catalog.length(v_sig) != 32 THEN
        RAISE EXCEPTION 'INVALID_SIGNATURE_LENGTH: HMAC-SHA256 signature must be exactly 32 bytes.' USING ERRCODE = '22023';
    END IF;

    v_expected_sig := extensions.hmac(
        pg_catalog.convert_to(v_hdr_b64 || '.' || v_pay_b64, 'UTF8'),
        v_secret,
        'sha256'
    );

    IF NOT auth_internal.fixed_time_eq_32(v_sig, v_expected_sig) THEN
        RAISE EXCEPTION 'SIGNATURE_VERIFICATION_FAILED: Claim signature is invalid or payload was modified.' USING ERRCODE = '28000';
    END IF;

    -- Step 6: Parse and Validate Payload
    BEGIN
        v_pay := pg_catalog.convert_from(auth_internal.base64url_decode(v_pay_b64), 'UTF8')::jsonb;
    EXCEPTION WHEN OTHERS THEN
        RAISE EXCEPTION 'MALFORMED_PAYLOAD: Unable to decode and parse payload JSON.' USING ERRCODE = '22023';
    END;

    -- Claim schema version
    IF (v_pay->>'v') IS NULL OR (v_pay->>'v') != '1' THEN
        RAISE EXCEPTION 'UNSUPPORTED_CLAIM_VERSION: Expected version 1, got "%"', v_pay->>'v' USING ERRCODE = '22023';
    END IF;

    -- Issuer
    IF (v_pay->>'iss') IS NULL OR (v_pay->>'iss') != 'exacerbalert-backend' THEN
        RAISE EXCEPTION 'INVALID_ISSUER: Expected exacerbalert-backend, got "%"', v_pay->>'iss' USING ERRCODE = '28000';
    END IF;

    -- Audience
    IF (v_pay->>'aud') IS NULL OR (v_pay->>'aud') != 'exacerbalert-postgres' THEN
        RAISE EXCEPTION 'INVALID_AUDIENCE: Expected exacerbalert-postgres, got "%"', v_pay->>'aud' USING ERRCODE = '28000';
    END IF;

    -- Subject (UUID)
    BEGIN
        v_sub := (v_pay->>'sub')::uuid;
    EXCEPTION WHEN OTHERS THEN
        RAISE EXCEPTION 'INVALID_SUBJECT_UUID: sub is not a valid UUID: "%"', v_pay->>'sub' USING ERRCODE = '22023';
    END;

    -- Role
    v_role := v_pay->>'role';
    IF v_role IS NULL OR v_role NOT IN ('clinician', 'administrator') THEN
        RAISE EXCEPTION 'INVALID_ROLE: Role must be clinician or administrator, got "%"', v_role USING ERRCODE = '28000';
    END IF;

    -- Action & Resource Type binding
    IF (v_pay->>'act') IS NULL OR (v_pay->>'act') != p_expected_action THEN
        RAISE EXCEPTION 'ACTION_MISMATCH: Claim authorized action "%", expected "%"', v_pay->>'act', p_expected_action USING ERRCODE = '28000';
    END IF;

    IF (v_pay->>'res_type') IS NULL OR (v_pay->>'res_type') != p_expected_res_type THEN
        RAISE EXCEPTION 'RESOURCE_TYPE_MISMATCH: Claim authorized type "%", expected "%"', v_pay->>'res_type', p_expected_res_type USING ERRCODE = '28000';
    END IF;

    IF (v_pay->>'res_id') IS NULL OR (v_pay->>'res_id') != p_expected_res_id THEN
        RAISE EXCEPTION 'RESOURCE_ID_MISMATCH: Claim authorized res_id "%", expected "%"', v_pay->>'res_id', p_expected_res_id USING ERRCODE = '28000';
    END IF;

    -- Timestamps
    BEGIN
        v_iat_epoch := (v_pay->>'iat')::bigint;
        v_exp_epoch := (v_pay->>'exp')::bigint;
    EXCEPTION WHEN OTHERS THEN
        RAISE EXCEPTION 'INVALID_TIMESTAMPS: iat and exp must be valid integer epochs.' USING ERRCODE = '22023';
    END;

    IF v_iat_epoch IS NULL OR v_exp_epoch IS NULL THEN
        RAISE EXCEPTION 'MISSING_TIMESTAMPS: Claim must include both iat and exp.' USING ERRCODE = '22023';
    END IF;

    IF v_exp_epoch <= v_iat_epoch THEN
        RAISE EXCEPTION 'INVALID_CLAIM_LIFETIME: exp must be strictly greater than iat.' USING ERRCODE = '22023';
    END IF;

    -- Maximum bounded claim lifetime (300 seconds maximum; typically 30 seconds)
    IF (v_exp_epoch - v_iat_epoch) > 300 THEN
        RAISE EXCEPTION 'CLAIM_LIFETIME_EXCEEDED: Claim lifetime (%s) exceeds maximum of 300 seconds.', (v_exp_epoch - v_iat_epoch) USING ERRCODE = '28000';
    END IF;

    v_now := pg_catalog.clock_timestamp();
    v_iat := pg_catalog.to_timestamp(v_iat_epoch);
    v_exp := pg_catalog.to_timestamp(v_exp_epoch);

    -- Clock check: not expired
    IF v_now >= v_exp THEN
        RAISE EXCEPTION 'CLAIM_EXPIRED: Token expired at % (current time: %).', v_exp, v_now USING ERRCODE = '28000';
    END IF;

    -- Clock check: future iat tolerance (5 seconds)
    IF v_iat > v_now + INTERVAL '5 seconds' THEN
        RAISE EXCEPTION 'FUTURE_CLAIM_IAT: Claim iat % is in the future (current time: %).', v_iat, v_now USING ERRCODE = '28000';
    END IF;

    -- JTI (single-use UUID)
    BEGIN
        v_jti := (v_pay->>'jti')::uuid;
    EXCEPTION WHEN OTHERS THEN
        RAISE EXCEPTION 'INVALID_JTI_UUID: jti is not a valid UUID: "%"', v_pay->>'jti' USING ERRCODE = '22023';
    END;

    -- Additional check for assignment creation binding: patient_id and clinician_id
    IF p_target_patient_id IS NOT NULL THEN
        IF (v_pay->>'patient_id') IS NULL OR (v_pay->>'patient_id') != p_target_patient_id::text THEN
            RAISE EXCEPTION 'ASSIGNMENT_PATIENT_MISMATCH: Claim patient_id "%" != requested "%"', v_pay->>'patient_id', p_target_patient_id USING ERRCODE = '28000';
        END IF;
    END IF;

    IF p_target_clinician_id IS NOT NULL THEN
        IF (v_pay->>'clinician_id') IS NULL OR (v_pay->>'clinician_id') != p_target_clinician_id::text THEN
            RAISE EXCEPTION 'ASSIGNMENT_CLINICIAN_MISMATCH: Claim clinician_id "%" != requested "%"', v_pay->>'clinician_id', p_target_clinician_id USING ERRCODE = '28000';
        END IF;
    END IF;

    -- Step 7: Atomic Replay Prevention (Consume JTI)
    BEGIN
        INSERT INTO auth_internal.consumed_actor_claims (jti, consumed_at, expires_at)
        VALUES (v_jti, v_now, v_exp);
    EXCEPTION WHEN unique_violation THEN
        RAISE EXCEPTION 'REPLAY_DETECTED: Claim JTI "%" has already been consumed.', v_jti USING ERRCODE = '23505';
    END;

    -- Step 8: Authoritative Database Account Verification for Subject
    -- If p_lock_actor is TRUE, acquire FOR SHARE lock on actor row and verify state.
    -- For multi-row operations on auth.users (such as update_user_role),
    -- caller specifies p_lock_actor := FALSE and acquires locks in deterministic UUID order.
    IF p_lock_actor THEN
        PERFORM auth_internal.verify_actor_account_state(v_sub, v_role, FALSE);
    END IF;

    -- Successful verification
    RETURN QUERY SELECT v_sub, v_role, v_jti, v_iat, v_exp;
END;
$$;

ALTER FUNCTION auth_internal.verify_actor_claim(VARCHAR, VARCHAR, VARCHAR, BIGINT, UUID, BOOLEAN) OWNER TO postgres;
REVOKE ALL ON FUNCTION auth_internal.verify_actor_claim(VARCHAR, VARCHAR, VARCHAR, BIGINT, UUID, BOOLEAN) FROM PUBLIC, anon, authenticated, exacerbalert_backend;

COMMIT;
