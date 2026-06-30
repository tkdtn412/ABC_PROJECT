-- ABC ROAD CCTV ver0.4 product database migration
-- Initial schema only. No product rows are created here.

CREATE EXTENSION IF NOT EXISTS postgis;
CREATE EXTENSION IF NOT EXISTS pgcrypto;

CREATE TABLE IF NOT EXISTS cctv_cameras (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    operator_label text NOT NULL,
    status text NOT NULL DEFAULT 'pending_review',
    address_text text NOT NULL,
    location_note text NOT NULL,
    lat double precision NOT NULL,
    lng double precision NOT NULL,
    geom geometry(Point, 4326) NOT NULL,
    jurisdiction_id uuid,
    source_ref text NOT NULL,
    operator_note text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT cctv_cameras_status_check CHECK (status IN ('active','offline','inactive','pending_review'))
);

CREATE INDEX IF NOT EXISTS idx_cctv_cameras_geom ON cctv_cameras USING gist (geom);
CREATE INDEX IF NOT EXISTS idx_cctv_cameras_status ON cctv_cameras (status);

CREATE TABLE IF NOT EXISTS cctv_stream_endpoints (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    camera_id uuid NOT NULL REFERENCES cctv_cameras(id) ON DELETE RESTRICT,
    transport text NOT NULL,
    endpoint_ref text NOT NULL,
    is_active boolean NOT NULL DEFAULT true,
    last_checked_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT cctv_stream_endpoints_transport_check CHECK (transport IN ('webrtc','mjpeg','rtsp'))
);

CREATE INDEX IF NOT EXISTS idx_cctv_stream_endpoints_camera_id ON cctv_stream_endpoints (camera_id);

CREATE TABLE IF NOT EXISTS jurisdictions (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name text NOT NULL,
    region text NOT NULL,
    address_text text,
    lat double precision,
    lng double precision,
    geom geometry(Point, 4326),
    is_active boolean NOT NULL DEFAULT true,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_jurisdictions_geom ON jurisdictions USING gist (geom);
CREATE INDEX IF NOT EXISTS idx_jurisdictions_active ON jurisdictions (is_active);

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conname = 'cctv_cameras_jurisdiction_id_fkey'
    ) THEN
        ALTER TABLE cctv_cameras
            ADD CONSTRAINT cctv_cameras_jurisdiction_id_fkey
            FOREIGN KEY (jurisdiction_id) REFERENCES jurisdictions(id) ON DELETE SET NULL;
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS jurisdiction_contacts (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    jurisdiction_id uuid NOT NULL REFERENCES jurisdictions(id) ON DELETE CASCADE,
    contact_label text NOT NULL,
    phone_ref text NOT NULL,
    priority_order integer NOT NULL DEFAULT 100,
    is_active boolean NOT NULL DEFAULT true,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_jurisdiction_contacts_jurisdiction_id ON jurisdiction_contacts (jurisdiction_id);

CREATE TABLE IF NOT EXISTS road_events (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    camera_id uuid REFERENCES cctv_cameras(id) ON DELETE SET NULL,
    event_type text NOT NULL,
    event_status text NOT NULL DEFAULT 'open',
    occurred_at timestamptz NOT NULL,
    lat double precision,
    lng double precision,
    geom geometry(Point, 4326),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT road_events_status_check CHECK (event_status IN ('open','assigned','resolved'))
);

CREATE INDEX IF NOT EXISTS idx_road_events_geom ON road_events USING gist (geom);
CREATE INDEX IF NOT EXISTS idx_road_events_status ON road_events (event_status);
CREATE INDEX IF NOT EXISTS idx_road_events_occurred_at ON road_events (occurred_at);

CREATE TABLE IF NOT EXISTS operator_action_logs (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    event_id uuid REFERENCES road_events(id) ON DELETE SET NULL,
    operator_id text NOT NULL,
    action_type text NOT NULL,
    action_note text,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_operator_action_logs_event_id ON operator_action_logs (event_id);
CREATE INDEX IF NOT EXISTS idx_operator_action_logs_created_at ON operator_action_logs (created_at);

CREATE TABLE IF NOT EXISTS report_requests (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    report_type text NOT NULL,
    period_start timestamptz NOT NULL,
    period_end timestamptz NOT NULL,
    created_by text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT report_requests_period_check CHECK (period_end >= period_start)
);

CREATE TABLE IF NOT EXISTS operator_settings (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    operator_id text NOT NULL,
    setting_key text NOT NULL,
    setting_value jsonb NOT NULL DEFAULT '{}'::jsonb,
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (operator_id, setting_key)
);
