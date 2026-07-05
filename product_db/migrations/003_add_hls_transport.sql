-- ABC ROAD CCTV ver0.4 product database migration 003
-- Allow 'hls' in cctv_stream_endpoints.transport.
-- The live dashboard plays Sejong public CCTV over HLS(.m3u8) in the browser,
-- so the endpoint registry must be able to record that transport.
-- Schema only. No product rows are created here.

DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'cctv_stream_endpoints_transport_check'
    ) THEN
        ALTER TABLE cctv_stream_endpoints DROP CONSTRAINT cctv_stream_endpoints_transport_check;
    END IF;
    ALTER TABLE cctv_stream_endpoints
        ADD CONSTRAINT cctv_stream_endpoints_transport_check
        CHECK (transport IN ('webrtc','mjpeg','rtsp','hls'));
END $$;
