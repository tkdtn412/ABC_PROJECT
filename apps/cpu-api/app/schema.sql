CREATE TABLE IF NOT EXISTS road_events (id TEXT PRIMARY KEY, risk TEXT, camera_id TEXT, location TEXT, status TEXT);
CREATE TABLE IF NOT EXISTS camera_registry (id TEXT PRIMARY KEY, name TEXT, status TEXT, target TEXT);
CREATE TABLE IF NOT EXISTS operator_actions (id TEXT PRIMARY KEY, event_id TEXT, operator TEXT, decision TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS jurisdiction_settings (id TEXT PRIMARY KEY, name TEXT, contact TEXT, priority TEXT);
