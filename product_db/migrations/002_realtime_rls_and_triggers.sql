-- ABC ROAD CCTV ver0.4 product database migration 002
-- Realtime publication + RLS policies + updated_at/geom triggers.
-- Schema/policy only. No product rows are created here.
-- Prerequisite: 001_initial_empty_product_schema.sql

-- ---------------------------------------------------------------------------
-- 1. updated_at auto-refresh trigger
--    (tables with an updated_at column always reflect the last write time,
--     so browser Realtime consumers can trust the ordering)
-- ---------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION set_updated_at()
RETURNS trigger AS $$
BEGIN
    NEW.updated_at := now();
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DO $$
DECLARE
    tbl text;
BEGIN
    FOREACH tbl IN ARRAY ARRAY['cctv_cameras','jurisdictions','jurisdiction_contacts','road_events','operator_settings']
    LOOP
        IF NOT EXISTS (
            SELECT 1 FROM pg_trigger
            WHERE tgname = 'trg_' || tbl || '_set_updated_at'
        ) THEN
            EXECUTE format(
                'CREATE TRIGGER trg_%I_set_updated_at BEFORE UPDATE ON %I FOR EACH ROW EXECUTE FUNCTION set_updated_at()',
                tbl, tbl
            );
        END IF;
    END LOOP;
END $$;

-- ---------------------------------------------------------------------------
-- 2. lat/lng -> geom auto-sync trigger
--    (REST writers may send lat/lng only; geom is derived so spatial queries
--     and the NOT NULL geom constraint on cctv_cameras keep working)
-- ---------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION sync_point_geom()
RETURNS trigger AS $$
BEGIN
    IF NEW.lat IS NOT NULL AND NEW.lng IS NOT NULL THEN
        IF NEW.geom IS NULL
           OR (TG_OP = 'UPDATE' AND (NEW.lat IS DISTINCT FROM OLD.lat OR NEW.lng IS DISTINCT FROM OLD.lng)) THEN
            NEW.geom := ST_SetSRID(ST_MakePoint(NEW.lng, NEW.lat), 4326);
        END IF;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DO $$
DECLARE
    tbl text;
BEGIN
    FOREACH tbl IN ARRAY ARRAY['cctv_cameras','jurisdictions','road_events']
    LOOP
        IF NOT EXISTS (
            SELECT 1 FROM pg_trigger
            WHERE tgname = 'trg_' || tbl || '_sync_point_geom'
        ) THEN
            EXECUTE format(
                'CREATE TRIGGER trg_%I_sync_point_geom BEFORE INSERT OR UPDATE ON %I FOR EACH ROW EXECUTE FUNCTION sync_point_geom()',
                tbl, tbl
            );
        END IF;
    END LOOP;
END $$;

-- ---------------------------------------------------------------------------
-- 3. Row Level Security
--    Deny-by-default on every product table. The dashboard browser (anon key)
--    gets read-only SELECT on the three tables it renders/subscribes to.
--    The server writes with the service-role key, which bypasses RLS.
-- ---------------------------------------------------------------------------

ALTER TABLE cctv_cameras ENABLE ROW LEVEL SECURITY;
ALTER TABLE cctv_stream_endpoints ENABLE ROW LEVEL SECURITY;
ALTER TABLE jurisdictions ENABLE ROW LEVEL SECURITY;
ALTER TABLE jurisdiction_contacts ENABLE ROW LEVEL SECURITY;
ALTER TABLE road_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE operator_action_logs ENABLE ROW LEVEL SECURITY;
ALTER TABLE report_requests ENABLE ROW LEVEL SECURITY;
ALTER TABLE operator_settings ENABLE ROW LEVEL SECURITY;

DO $$
DECLARE
    tbl text;
BEGIN
    FOREACH tbl IN ARRAY ARRAY['cctv_cameras','cctv_stream_endpoints','road_events']
    LOOP
        IF NOT EXISTS (
            SELECT 1 FROM pg_policies
            WHERE schemaname = 'public'
              AND tablename = tbl
              AND policyname = tbl || '_anon_read_only'
        ) THEN
            EXECUTE format(
                'CREATE POLICY %I ON %I FOR SELECT TO anon, authenticated USING (true)',
                tbl || '_anon_read_only', tbl
            );
        END IF;
    END LOOP;
END $$;

-- ---------------------------------------------------------------------------
-- 4. Realtime publication registration
--    Supabase Realtime broadcasts only tables that are members of the
--    supabase_realtime publication. Guarded so plain PostgreSQL (no such
--    publication) and re-runs stay safe.
-- ---------------------------------------------------------------------------

DO $$
DECLARE
    tbl text;
BEGIN
    IF EXISTS (SELECT 1 FROM pg_publication WHERE pubname = 'supabase_realtime') THEN
        FOREACH tbl IN ARRAY ARRAY['cctv_cameras','cctv_stream_endpoints','road_events']
        LOOP
            IF NOT EXISTS (
                SELECT 1 FROM pg_publication_tables
                WHERE pubname = 'supabase_realtime'
                  AND schemaname = 'public'
                  AND tablename = tbl
            ) THEN
                EXECUTE format('ALTER PUBLICATION supabase_realtime ADD TABLE %I', tbl);
            END IF;
        END LOOP;
    END IF;
END $$;

-- ---------------------------------------------------------------------------
-- 5. Table privileges (GRANT)
--    RLS policies gate ROWS, but PostgreSQL still requires TABLE privileges.
--    Tables created through psql (not the Supabase dashboard) miss Supabase's
--    default grants, so the API roles get them explicitly here:
--    service_role = server mirror (full DML), anon/authenticated = read-only
--    on the three dashboard tables (rows still filtered by the RLS policies).
-- ---------------------------------------------------------------------------

GRANT USAGE ON SCHEMA public TO anon, authenticated, service_role;

GRANT SELECT, INSERT, UPDATE, DELETE ON
    cctv_cameras, cctv_stream_endpoints, jurisdictions, jurisdiction_contacts,
    road_events, operator_action_logs, report_requests, operator_settings
TO service_role;

GRANT SELECT ON cctv_cameras, cctv_stream_endpoints, road_events TO anon, authenticated;

-- Realtime sends full old/new row images for UPDATE/DELETE only with REPLICA
-- IDENTITY FULL; primary-key-only images are enough for the current
-- reload-on-change dashboard, so the default is kept intentionally.
