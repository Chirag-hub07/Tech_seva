-- =============================================================================
-- Migration: 20261128_003_revoke_direct_writes.sql
-- Module: Phase 3C - Revoke Direct Table Writes & Lock Down exacerbalert_backend
-- Safety: Enforces that all mutations on clinician_patient_assignments,
--         audit_events, and alerts MUST flow through SECURITY DEFINER
--         functions with cryptographically verified actor claims.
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

-- 1. Revoke direct write privileges from exacerbalert_backend
-- All mutations must now occur strictly through SECURITY DEFINER functions.
REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON TABLE
    public.clinician_patient_assignments
FROM exacerbalert_backend;

REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON TABLE
    public.audit_events
FROM exacerbalert_backend;

REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON TABLE
    public.alerts
FROM exacerbalert_backend;

REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON TABLE
    public.patients,
    public.sensor_measurements,
    public.clinical_assessments,
    public.exacerbations,
    public.predictions
FROM exacerbalert_backend;

REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON TABLE
    auth.users
FROM exacerbalert_backend;

-- Revoke all table write privileges from PUBLIC, anon, authenticated
REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON TABLE
    public.patients,
    public.sensor_measurements,
    public.clinical_assessments,
    public.exacerbations,
    public.predictions,
    public.alerts,
    public.clinician_patient_assignments,
    public.audit_events,
    auth.users
FROM PUBLIC, anon, authenticated;

-- 2. Confirm minimal read-only privileges retained by exacerbalert_backend
GRANT SELECT ON TABLE
    public.patients,
    public.sensor_measurements,
    public.clinical_assessments,
    public.exacerbations,
    public.predictions,
    public.alerts,
    public.clinician_patient_assignments,
    public.audit_events
TO exacerbalert_backend;

-- 3. Drop obsolete write RLS policies
DROP POLICY IF EXISTS "backend_insert_assignments" ON public.clinician_patient_assignments;
DROP POLICY IF EXISTS "backend_insert_audit_events" ON public.audit_events;
DROP POLICY IF EXISTS "backend_update_alerts" ON public.alerts;

-- 4. Ensure RLS remains ENABLED and FORCED on all clinical tables
ALTER TABLE public.patients ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.patients FORCE ROW LEVEL SECURITY;

ALTER TABLE public.sensor_measurements ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.sensor_measurements FORCE ROW LEVEL SECURITY;

ALTER TABLE public.clinical_assessments ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.clinical_assessments FORCE ROW LEVEL SECURITY;

ALTER TABLE public.exacerbations ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.exacerbations FORCE ROW LEVEL SECURITY;

ALTER TABLE public.predictions ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.predictions FORCE ROW LEVEL SECURITY;

ALTER TABLE public.alerts ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.alerts FORCE ROW LEVEL SECURITY;

ALTER TABLE public.clinician_patient_assignments ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.clinician_patient_assignments FORCE ROW LEVEL SECURITY;

ALTER TABLE public.audit_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.audit_events FORCE ROW LEVEL SECURITY;

-- 5. Ensure SELECT policies exist for exacerbalert_backend
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_policies
        WHERE schemaname = 'public' AND tablename = 'patients' AND policyname = 'backend_select_patients'
    ) THEN
        CREATE POLICY "backend_select_patients" ON public.patients FOR SELECT TO exacerbalert_backend USING (true);
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_policies
        WHERE schemaname = 'public' AND tablename = 'sensor_measurements' AND policyname = 'backend_select_sensor_measurements'
    ) THEN
        CREATE POLICY "backend_select_sensor_measurements" ON public.sensor_measurements FOR SELECT TO exacerbalert_backend USING (true);
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_policies
        WHERE schemaname = 'public' AND tablename = 'clinical_assessments' AND policyname = 'backend_select_clinical_assessments'
    ) THEN
        CREATE POLICY "backend_select_clinical_assessments" ON public.clinical_assessments FOR SELECT TO exacerbalert_backend USING (true);
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_policies
        WHERE schemaname = 'public' AND tablename = 'exacerbations' AND policyname = 'backend_select_exacerbations'
    ) THEN
        CREATE POLICY "backend_select_exacerbations" ON public.exacerbations FOR SELECT TO exacerbalert_backend USING (true);
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_policies
        WHERE schemaname = 'public' AND tablename = 'predictions' AND policyname = 'backend_select_predictions'
    ) THEN
        CREATE POLICY "backend_select_predictions" ON public.predictions FOR SELECT TO exacerbalert_backend USING (true);
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_policies
        WHERE schemaname = 'public' AND tablename = 'alerts' AND policyname = 'backend_select_alerts'
    ) THEN
        CREATE POLICY "backend_select_alerts" ON public.alerts FOR SELECT TO exacerbalert_backend USING (true);
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_policies
        WHERE schemaname = 'public' AND tablename = 'clinician_patient_assignments' AND policyname = 'backend_select_assignments'
    ) THEN
        CREATE POLICY "backend_select_assignments" ON public.clinician_patient_assignments FOR SELECT TO exacerbalert_backend USING (true);
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_policies
        WHERE schemaname = 'public' AND tablename = 'audit_events' AND policyname = 'backend_select_audit_events'
    ) THEN
        CREATE POLICY "backend_select_audit_events" ON public.audit_events FOR SELECT TO exacerbalert_backend USING (true);
    END IF;
END $$;

-- 6. Reaffirm EXECUTE privileges on protected write functions to exacerbalert_backend
GRANT EXECUTE ON FUNCTION public.create_patient_assignment(UUID, BIGINT, VARCHAR, VARCHAR) TO exacerbalert_backend;
GRANT EXECUTE ON FUNCTION public.revoke_patient_assignment(BIGINT, VARCHAR, VARCHAR) TO exacerbalert_backend;
GRANT EXECUTE ON FUNCTION public.acknowledge_alert(BIGINT, VARCHAR, VARCHAR) TO exacerbalert_backend;
GRANT EXECUTE ON FUNCTION public.update_user_role(UUID, VARCHAR, VARCHAR, VARCHAR) TO exacerbalert_backend;

-- Revoke execute from PUBLIC, anon, authenticated
REVOKE ALL ON FUNCTION public.create_patient_assignment(UUID, BIGINT, VARCHAR, VARCHAR) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.revoke_patient_assignment(BIGINT, VARCHAR, VARCHAR) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.acknowledge_alert(BIGINT, VARCHAR, VARCHAR) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.update_user_role(UUID, VARCHAR, VARCHAR, VARCHAR) FROM PUBLIC, anon, authenticated;

-- 7. Ensure isolated schema auth_internal is completely closed to exacerbalert_backend and public
REVOKE ALL ON SCHEMA auth_internal FROM PUBLIC, anon, authenticated, exacerbalert_backend;
REVOKE ALL ON ALL TABLES IN SCHEMA auth_internal FROM PUBLIC, anon, authenticated, exacerbalert_backend;
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA auth_internal FROM PUBLIC, anon, authenticated, exacerbalert_backend;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA auth_internal FROM PUBLIC, anon, authenticated, exacerbalert_backend;

COMMIT;
