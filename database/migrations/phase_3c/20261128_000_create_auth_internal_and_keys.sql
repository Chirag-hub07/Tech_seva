-- =============================================================================
-- Migration: 20261128_000_create_auth_internal_and_keys.sql
-- Module: Phase 3C - Internal Cryptographic Schema, Signing Keys & Replay Store
-- Safety: Owned by postgres, zero privileges granted to backend or browser roles.
-- =============================================================================

BEGIN;

-- 0. Prerequisite check
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'exacerbalert_backend') THEN
        RAISE EXCEPTION 'Prerequisite role "exacerbalert_backend" does not exist.';
    END IF;
END $$;

-- 1. Create isolated auth_internal schema
CREATE SCHEMA IF NOT EXISTS auth_internal;
ALTER SCHEMA auth_internal OWNER TO postgres;

-- Strictly isolate schema: Deny usage to backend, anon, authenticated, and public
REVOKE ALL ON SCHEMA auth_internal FROM PUBLIC, anon, authenticated, exacerbalert_backend;

-- 2. Create signing keys table
CREATE TABLE IF NOT EXISTS auth_internal.signing_keys (
    kid VARCHAR(64) PRIMARY KEY,
    secret BYTEA NOT NULL,
    is_active BOOLEAN NOT NULL DEFAULT true,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at TIMESTAMPTZ NULL,
    rotated_at TIMESTAMPTZ NULL,
    CONSTRAINT check_secret_len CHECK (length(secret) >= 32)
);
ALTER TABLE auth_internal.signing_keys OWNER TO postgres;

-- Strictly deny table access to non-owner roles
REVOKE ALL ON TABLE auth_internal.signing_keys FROM PUBLIC, anon, authenticated, exacerbalert_backend;

-- 3. Create replay prevention table for consumed claim JTIs
CREATE TABLE IF NOT EXISTS auth_internal.consumed_actor_claims (
    jti UUID PRIMARY KEY,
    consumed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at TIMESTAMPTZ NOT NULL
);
ALTER TABLE auth_internal.consumed_actor_claims OWNER TO postgres;

-- Strictly deny replay table access to non-owner roles
REVOKE ALL ON TABLE auth_internal.consumed_actor_claims FROM PUBLIC, anon, authenticated, exacerbalert_backend;

CREATE INDEX IF NOT EXISTS idx_consumed_claims_expires ON auth_internal.consumed_actor_claims (expires_at);

-- 4. Replay table cleanup maintenance routine
CREATE OR REPLACE FUNCTION auth_internal.cleanup_expired_consumed_claims()
RETURNS INTEGER
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v_deleted_count INTEGER;
BEGIN
    DELETE FROM auth_internal.consumed_actor_claims
    WHERE expires_at < pg_catalog.now();
    GET DIAGNOSTICS v_deleted_count = ROW_COUNT;
    RETURN v_deleted_count;
END;
$$;

ALTER FUNCTION auth_internal.cleanup_expired_consumed_claims() OWNER TO postgres;
REVOKE ALL ON FUNCTION auth_internal.cleanup_expired_consumed_claims() FROM PUBLIC, anon, authenticated, exacerbalert_backend;

COMMIT;
