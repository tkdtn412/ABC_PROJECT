import json
import io
import base64
import os
import sqlite3
import tempfile
import unittest
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from contextlib import redirect_stdout
from unittest.mock import patch
from urllib import request
from urllib.error import HTTPError
from urllib.parse import urlencode

from app.db import (
    create_event,
    create_session,
    get_auth_summary,
    get_camera_heartbeat_summary,
    get_camera_event_summary,
    create_user,
    get_session_summary,
    get_summary,
    get_user_by_session,
    init_db,
    list_camera_heartbeats,
    list_event_status_history,
    list_user_sessions,
    list_events,
    record_camera_heartbeat,
    revoke_session,
    revoke_user_session_by_id,
    revoke_user_sessions,
    update_event_status,
    upsert_camera,
    verify_user_password,
)
from app.detector import detect_from_metadata, yolo_overlay_detection_allowed
from app.event_policy import apply_event_policy
from app.server import create_server, evaluate_metadata_detector_event, yolo_assignment_consistency, yolo_assignment_summary


class LocalMvpDbTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "abc.db"
        init_db(self.db_path)

    def tearDown(self):
        self.tmp.cleanup()

    def test_init_db_creates_cameras_and_events_tables(self):
        with sqlite3.connect(self.db_path) as conn:
            tables = {row[0] for row in conn.execute("select name from sqlite_master where type='table'")}
        self.assertIn("cameras", tables)
        self.assertIn("events", tables)

    def test_camera_upsert_and_event_summary(self):
        upsert_camera(self.db_path, camera_id="laptop-cam-1", name="노트북 카메라", location="local")
        create_event(
            self.db_path,
            camera_id="laptop-cam-1",
            label="road_obstacle",
            confidence=0.82,
            risk="high",
            status="new",
            details={"source": "synthetic"},
        )

        summary = get_summary(self.db_path)
        events = list_events(self.db_path)

        self.assertGreaterEqual(summary["camera_count"], 1)
        self.assertEqual(summary["event_count"], 1)
        self.assertEqual(summary["new_event_count"], 1)
        self.assertEqual(summary["event_status_counts"]["new"], 1)
        self.assertEqual(summary["event_status_counts"]["acknowledged"], 0)
        self.assertEqual(summary["event_status_counts"]["resolved"], 0)
        self.assertEqual(events[0]["label"], "road_obstacle")
        self.assertEqual(events[0]["details"]["source"], "synthetic")

    def test_auth_tables_password_hash_and_session_lookup(self):
        with sqlite3.connect(self.db_path) as conn:
            tables = {row[0] for row in conn.execute("select name from sqlite_master where type='table'")}
        self.assertIn("users", tables)
        self.assertIn("sessions", tables)
        self.assertIn("camera_heartbeats", tables)

        user = create_user(self.db_path, email="admin@example.local", password="local-test-password", display_name="관리자")
        self.assertEqual(user["email"], "admin@example.local")
        self.assertNotIn("password", user)
        self.assertNotIn("password_hash", user)
        self.assertTrue(verify_user_password(self.db_path, email="admin@example.local", password="local-test-password"))
        self.assertFalse(verify_user_password(self.db_path, email="admin@example.local", password="wrong-password"))

        session = create_session(self.db_path, user_id=user["id"], ttl_seconds=3600)
        self.assertNotIn("token_hash", session)
        self.assertGreater(len(session["session_token"]), 20)
        self.assertEqual(get_user_by_session(self.db_path, session["session_token"])["email"], "admin@example.local")

    def test_session_listing_summary_and_revoke_never_expose_token_hash(self):
        user = create_user(self.db_path, email="admin@example.local", password="local-test-password", display_name="관리자")
        session = create_session(self.db_path, user_id=user["id"], ttl_seconds=3600)
        sessions_before = list_user_sessions(self.db_path, user_id=user["id"])
        summary_before = get_session_summary(self.db_path, user_id=user["id"])
        revoked = revoke_session(self.db_path, session["session_token"])
        sessions_after = list_user_sessions(self.db_path, user_id=user["id"])
        summary_after = get_session_summary(self.db_path, user_id=user["id"])
        raw = json.dumps({"before": sessions_before, "after": sessions_after}, ensure_ascii=False)

        self.assertTrue(revoked)
        self.assertEqual(summary_before["active"], 1)
        self.assertEqual(summary_after["active"], 0)
        self.assertEqual(summary_after["revoked"], 1)
        self.assertIsNone(get_user_by_session(self.db_path, session["session_token"]))
        self.assertNotIn("token_hash", raw)
        self.assertNotIn(session["session_token"], raw)

    def test_session_listing_marks_expired_sessions_without_exposing_tokens(self):
        user = create_user(self.db_path, email="admin@example.local", password="local-test-password", display_name="관리자")
        active = create_session(self.db_path, user_id=user["id"], ttl_seconds=3600)
        expired = create_session(self.db_path, user_id=user["id"], ttl_seconds=3600)
        expired_at = (datetime.now(timezone.utc) - timedelta(seconds=60)).isoformat()
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("update sessions set expires_at=? where id=?", (expired_at, expired["id"]))
            conn.commit()

        sessions = list_user_sessions(self.db_path, user_id=user["id"])
        summary = get_session_summary(self.db_path, user_id=user["id"])
        by_id = {session["id"]: session for session in sessions}
        raw = json.dumps({"sessions": sessions, "summary": summary}, ensure_ascii=False)

        self.assertEqual(by_id[active["id"]]["status"], "active")
        self.assertEqual(by_id[expired["id"]]["status"], "expired")
        self.assertEqual(summary["active"], 1)
        self.assertEqual(summary["expired"], 1)
        self.assertIsNone(get_user_by_session(self.db_path, expired["session_token"]))
        self.assertNotIn("token_hash", raw)
        self.assertNotIn(active["session_token"], raw)
        self.assertNotIn(expired["session_token"], raw)

    def test_revoke_user_sessions_invalidates_all_active_sessions_without_hash(self):
        user = create_user(self.db_path, email="admin@example.local", password="local-test-password", display_name="관리자")
        first = create_session(self.db_path, user_id=user["id"], ttl_seconds=3600)
        second = create_session(self.db_path, user_id=user["id"], ttl_seconds=3600)

        revoked_count = revoke_user_sessions(self.db_path, user_id=user["id"])
        summary = get_session_summary(self.db_path, user_id=user["id"])
        sessions = list_user_sessions(self.db_path, user_id=user["id"])
        raw = json.dumps({"summary": summary, "sessions": sessions}, ensure_ascii=False)

        self.assertEqual(revoked_count, 2)
        self.assertEqual(summary["active"], 0)
        self.assertEqual(summary["revoked"], 2)
        self.assertIsNone(get_user_by_session(self.db_path, first["session_token"]))
        self.assertIsNone(get_user_by_session(self.db_path, second["session_token"]))
        self.assertNotIn("token_hash", raw)
        self.assertNotIn(first["session_token"], raw)
        self.assertNotIn(second["session_token"], raw)

    def test_revoke_user_session_by_id_only_revokes_owned_active_session(self):
        user = create_user(self.db_path, email="admin@example.local", password="local-test-password", display_name="관리자")
        other_user = create_user(self.db_path, email="other@example.local", password="local-test-password", display_name="다른 사용자")
        first = create_session(self.db_path, user_id=user["id"], ttl_seconds=3600)
        second = create_session(self.db_path, user_id=user["id"], ttl_seconds=3600)
        other = create_session(self.db_path, user_id=other_user["id"], ttl_seconds=3600)

        revoked = revoke_user_session_by_id(self.db_path, user_id=user["id"], session_id=second["id"])
        other_rejected = revoke_user_session_by_id(self.db_path, user_id=user["id"], session_id=other["id"])
        sessions = list_user_sessions(self.db_path, user_id=user["id"])
        summary = get_session_summary(self.db_path, user_id=user["id"])
        raw = json.dumps({"sessions": sessions, "summary": summary}, ensure_ascii=False)

        self.assertTrue(revoked)
        self.assertFalse(other_rejected)
        self.assertEqual(summary["active"], 1)
        self.assertEqual(summary["revoked"], 1)
        self.assertIsNotNone(get_user_by_session(self.db_path, first["session_token"]))
        self.assertIsNone(get_user_by_session(self.db_path, second["session_token"]))
        self.assertIsNotNone(get_user_by_session(self.db_path, other["session_token"]))
        self.assertNotIn("token_hash", raw)
        self.assertNotIn(first["session_token"], raw)
        self.assertNotIn(second["session_token"], raw)
        self.assertNotIn(other["session_token"], raw)

    def test_auth_summary_is_aggregate_only_without_identity_or_hash(self):
        user = create_user(self.db_path, email="admin@example.local", password="local-test-password", display_name="관리자")
        session = create_session(self.db_path, user_id=user["id"], ttl_seconds=3600)
        summary_before = get_auth_summary(self.db_path)
        revoke_session(self.db_path, session["session_token"])
        summary_after = get_auth_summary(self.db_path)
        raw = json.dumps({"before": summary_before, "after": summary_after}, ensure_ascii=False)

        self.assertEqual(summary_before["user_count"], 1)
        self.assertEqual(summary_before["session_count"], 1)
        self.assertEqual(summary_before["active_session_count"], 1)
        self.assertEqual(summary_after["active_session_count"], 0)
        self.assertEqual(summary_after["revoked_session_count"], 1)
        self.assertNotIn("admin@example.local", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn(session["session_token"], raw)

    def test_init_db_creates_query_indexes(self):
        with sqlite3.connect(self.db_path) as conn:
            indexes = {row[1] for row in conn.execute("pragma index_list(events)").fetchall()}
            session_indexes = {row[1] for row in conn.execute("pragma index_list(sessions)").fetchall()}
            heartbeat_indexes = {row[1] for row in conn.execute("pragma index_list(camera_heartbeats)").fetchall()}
            event_foreign_keys = conn.execute("pragma foreign_key_list(events)").fetchall()
            history_foreign_keys = conn.execute("pragma foreign_key_list(event_status_history)").fetchall()

        self.assertIn("idx_events_camera_created_at", indexes)
        self.assertIn("idx_events_status_created_at", indexes)
        self.assertIn("idx_sessions_token_hash", session_indexes)
        self.assertIn("idx_sessions_user_active", session_indexes)
        self.assertIn("idx_camera_heartbeats_camera_created_at", heartbeat_indexes)
        self.assertIn("idx_camera_heartbeats_available", heartbeat_indexes)
        self.assertNotIn(("status_updated_by_user_id", "users"), {(row[3], row[2]) for row in event_foreign_keys})
        self.assertNotIn(("actor_user_id", "users"), {(row[3], row[2]) for row in history_foreign_keys})

    def test_camera_heartbeat_history_records_metadata_without_private_fields(self):
        upsert_camera(self.db_path, camera_id="history-cam", name="이력 카메라", location="local")
        first = record_camera_heartbeat(
            self.db_path,
            camera_id="history-cam",
            status="online",
            available=True,
            source="unit-test",
            metadata={"available": True, "policy": "metadata_only_history_no_paths_streams_tokens_or_pixels"},
        )
        second = record_camera_heartbeat(
            self.db_path,
            camera_id="history-cam",
            status="offline",
            available=False,
            source="unit-test",
            metadata={"available": False, "reason": "camera_not_opened"},
        )
        records = list_camera_heartbeats(self.db_path, camera_id="history-cam")
        summary = get_camera_heartbeat_summary(self.db_path)
        raw = json.dumps({"records": records, "summary": summary}, ensure_ascii=False)

        self.assertEqual(records[0]["id"], second["id"])
        self.assertEqual(records[1]["id"], first["id"])
        self.assertFalse(records[0]["available"])
        self.assertEqual(summary["total"], 2)
        self.assertEqual(summary["unavailable"], 1)
        self.assertEqual(summary["latest"]["id"], second["id"])
        self.assertNotIn("stream_url", raw)
        self.assertNotIn("token_hash", raw)

    def test_init_db_migrates_legacy_tables_before_creating_indexes(self):
        legacy_db = Path(self.tmp.name) / "legacy.db"
        created_at = datetime(2026, 6, 22, 1, 0, 0, tzinfo=timezone.utc).isoformat()
        with sqlite3.connect(legacy_db) as conn:
            conn.executescript(
                """
                create table cameras (
                    camera_id text primary key,
                    name text not null,
                    location text not null default '',
                    status text not null default 'online',
                    stream_url text,
                    created_at text not null,
                    updated_at text not null
                );
                create table events (
                    id integer primary key autoincrement,
                    camera_id text not null,
                    label text not null,
                    confidence real not null,
                    risk text not null,
                    created_at text not null
                );
                create table users (
                    id integer primary key autoincrement,
                    email text not null unique,
                    password_salt text not null,
                    password_hash text not null,
                    created_at text not null
                );
                create table sessions (
                    id integer primary key autoincrement,
                    user_id integer not null,
                    token_hash text not null unique,
                    created_at text not null,
                    expires_at text not null
                );
                """
            )
            conn.execute(
                "insert into cameras(camera_id, name, location, status, stream_url, created_at, updated_at) values(?, ?, ?, ?, ?, ?, ?)",
                ("legacy-cam", "Legacy Cam", "local", "online", "http://127.0.0.1/private", created_at, created_at),
            )
            conn.execute(
                "insert into events(camera_id, label, confidence, risk, created_at) values(?, ?, ?, ?, ?)",
                ("legacy-cam", "road_obstacle", 0.9, "high", created_at),
            )
            conn.commit()

        init_db(legacy_db)
        summary = get_summary(legacy_db)
        migrated_event = list_events(legacy_db)[0]
        updated = update_event_status(legacy_db, event_id=migrated_event["id"], status="acknowledged")
        with sqlite3.connect(legacy_db) as conn:
            camera_columns = {row[1] for row in conn.execute("pragma table_info(cameras)").fetchall()}
            event_columns = {row[1] for row in conn.execute("pragma table_info(events)").fetchall()}
            user_columns = {row[1] for row in conn.execute("pragma table_info(users)").fetchall()}
            session_columns = {row[1] for row in conn.execute("pragma table_info(sessions)").fetchall()}
            event_indexes = {row[1] for row in conn.execute("pragma index_list(events)").fetchall()}
            session_indexes = {row[1] for row in conn.execute("pragma index_list(sessions)").fetchall()}
            status_history_indexes = {row[1] for row in conn.execute("pragma index_list(event_status_history)").fetchall()}

        self.assertEqual(summary["event_count"], 1)
        self.assertEqual(migrated_event["status"], "new")
        self.assertEqual(migrated_event["details"], {})
        self.assertEqual(updated["status"], "acknowledged")
        self.assertIn("settings_json", camera_columns)
        self.assertIn("heartbeat_interval_seconds", camera_columns)
        self.assertIn("last_seen_at", camera_columns)
        self.assertIn("status", event_columns)
        self.assertIn("status_updated_at", event_columns)
        self.assertIn("status_updated_by_user_id", event_columns)
        self.assertIn("details_json", event_columns)
        self.assertIn("display_name", user_columns)
        self.assertIn("updated_at", user_columns)
        self.assertIn("revoked_at", session_columns)
        self.assertIn("idx_events_status_created_at", event_indexes)
        self.assertIn("idx_sessions_user_active", session_indexes)
        self.assertIn("idx_event_status_history_event_created_at", status_history_indexes)

    def test_update_event_status_allows_acknowledge_and_resolve_only(self):
        upsert_camera(self.db_path, camera_id="status-cam", name="상태 테스트", location="local")
        event = create_event(
            self.db_path,
            camera_id="status-cam",
            label="road_obstacle",
            confidence=0.88,
            risk="high",
            status="new",
            details={"privacy": "metadata_only_no_frame_storage"},
        )

        acknowledged = update_event_status(self.db_path, event_id=event["id"], status="acknowledged")
        resolved = update_event_status(self.db_path, event_id=event["id"], status="resolved")
        rejected = update_event_status(self.db_path, event_id=event["id"], status="deleted")
        missing = update_event_status(self.db_path, event_id=999999, status="acknowledged")
        summary = get_summary(self.db_path)

        self.assertEqual(acknowledged["status"], "acknowledged")
        self.assertEqual(resolved["status"], "resolved")
        self.assertIsNotNone(resolved["status_updated_at"])
        self.assertIsNone(resolved["status_updated_by_user_id"])
        self.assertIsNone(rejected)
        self.assertIsNone(missing)
        self.assertEqual(summary["new_event_count"], 0)

    def test_event_status_transitions_require_acknowledge_before_resolve(self):
        upsert_camera(self.db_path, camera_id="transition-cam", name="전이 테스트", location="local")
        event = create_event(
            self.db_path,
            camera_id="transition-cam",
            label="road_obstacle",
            confidence=0.88,
            risk="high",
            status="new",
            details={"privacy": "metadata_only_no_frame_storage"},
        )

        direct_resolve = update_event_status(self.db_path, event_id=event["id"], status="resolved")
        acknowledged = update_event_status(self.db_path, event_id=event["id"], status="acknowledged")
        resolved = update_event_status(self.db_path, event_id=event["id"], status="resolved")
        reopened = update_event_status(self.db_path, event_id=event["id"], status="new")

        self.assertIsNone(direct_resolve)
        self.assertEqual(acknowledged["status"], "acknowledged")
        self.assertEqual(resolved["status"], "resolved")
        self.assertIsNone(reopened)

    def test_event_status_history_records_forward_transitions_without_private_details(self):
        upsert_camera(self.db_path, camera_id="audit-cam", name="감사 테스트", location="local")
        event = create_event(
            self.db_path,
            camera_id="audit-cam",
            label="road_obstacle",
            confidence=0.88,
            risk="high",
            status="new",
            details={
                "privacy": "metadata_only_no_frame_storage",
                "private_path": "/home/jjy_laptop/private/frame.jpg",
                "token_hash": "must-not-leak",
            },
        )

        update_event_status(self.db_path, event_id=event["id"], status="acknowledged", actor_user_id=7, note="현장 확인")
        update_event_status(self.db_path, event_id=event["id"], status="resolved", actor_user_id=7, note="조치 완료")
        history = list_event_status_history(self.db_path, event_id=event["id"])
        raw = json.dumps(history, ensure_ascii=False)

        self.assertEqual([record["to_status"] for record in history], ["resolved", "acknowledged"])
        self.assertEqual(history[0]["from_status"], "acknowledged")
        self.assertEqual(history[0]["actor_user_id"], 7)
        self.assertEqual(history[0]["note"], "조치 완료")
        self.assertNotIn("private_path", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("must-not-leak", raw)

    def test_list_events_filters_by_camera_and_status(self):
        upsert_camera(self.db_path, camera_id="filter-cam-a", name="필터 A", location="local")
        upsert_camera(self.db_path, camera_id="filter-cam-b", name="필터 B", location="local")
        create_event(
            self.db_path,
            camera_id="filter-cam-a",
            label="road_obstacle",
            confidence=0.91,
            risk="high",
            status="new",
            details={"private_path": "/home/jjy_laptop/private/a.jpg"},
        )
        acknowledged = create_event(
            self.db_path,
            camera_id="filter-cam-a",
            label="road_obstacle",
            confidence=0.82,
            risk="medium",
            status="acknowledged",
            details={"private_path": "/home/jjy_laptop/private/b.jpg"},
        )
        create_event(
            self.db_path,
            camera_id="filter-cam-b",
            label="road_obstacle",
            confidence=0.77,
            risk="medium",
            status="acknowledged",
            details={"private_path": "/home/jjy_laptop/private/c.jpg"},
        )

        only_a_acknowledged = list_events(
            self.db_path,
            camera_id="filter-cam-a",
            status="acknowledged",
        )
        only_b = list_events(self.db_path, camera_id="filter-cam-b")

        self.assertEqual([event["id"] for event in only_a_acknowledged], [acknowledged["id"]])
        self.assertEqual(len(only_b), 1)
        self.assertEqual(only_b[0]["camera_id"], "filter-cam-b")

    def test_list_events_can_filter_unresolved_workflow_items(self):
        upsert_camera(self.db_path, camera_id="workflow-cam", name="워크플로 테스트", location="local")
        new_event = create_event(
            self.db_path,
            camera_id="workflow-cam",
            label="road_obstacle",
            confidence=0.91,
            risk="high",
            status="new",
            details={"privacy": "metadata_only_no_frame_storage"},
        )
        acknowledged = create_event(
            self.db_path,
            camera_id="workflow-cam",
            label="road_obstacle",
            confidence=0.82,
            risk="medium",
            status="acknowledged",
            details={"privacy": "metadata_only_no_frame_storage"},
        )
        create_event(
            self.db_path,
            camera_id="workflow-cam",
            label="road_obstacle",
            confidence=0.75,
            risk="medium",
            status="resolved",
            details={"privacy": "metadata_only_no_frame_storage"},
        )

        unresolved = list_events(self.db_path, camera_id="workflow-cam", unresolved_only=True)

        self.assertEqual([event["id"] for event in unresolved], [acknowledged["id"], new_event["id"]])
        self.assertTrue(all(event["status"] != "resolved" for event in unresolved))

    def test_camera_event_summary_counts_workflow_without_private_details(self):
        upsert_camera(self.db_path, camera_id="summary-cam-a", name="요약 A", location="local")
        upsert_camera(self.db_path, camera_id="summary-cam-b", name="요약 B", location="local")
        create_event(
            self.db_path,
            camera_id="summary-cam-a",
            label="road_obstacle",
            confidence=0.91,
            risk="high",
            status="new",
            details={"private_path": "/home/jjy_laptop/private/a.jpg", "token_hash": "must-not-leak"},
        )
        create_event(
            self.db_path,
            camera_id="summary-cam-a",
            label="road_obstacle",
            confidence=0.82,
            risk="medium",
            status="acknowledged",
            details={"stream_url": "http://127.0.0.1/private-video"},
        )
        create_event(
            self.db_path,
            camera_id="summary-cam-b",
            label="road_obstacle",
            confidence=0.75,
            risk="medium",
            status="resolved",
            details={"privacy": "metadata_only_no_frame_storage"},
        )

        summaries = get_camera_event_summary(self.db_path)
        by_camera = {summary["camera_id"]: summary for summary in summaries}
        raw = json.dumps(summaries, ensure_ascii=False)

        self.assertEqual(by_camera["summary-cam-a"]["event_count"], 2)
        self.assertEqual(by_camera["summary-cam-a"]["unresolved_count"], 2)
        self.assertEqual(by_camera["summary-cam-a"]["status_counts"]["new"], 1)
        self.assertEqual(by_camera["summary-cam-a"]["status_counts"]["acknowledged"], 1)
        self.assertEqual(by_camera["summary-cam-a"]["risk_counts"]["high"], 1)
        self.assertEqual(by_camera["summary-cam-b"]["event_count"], 1)
        self.assertEqual(by_camera["summary-cam-b"]["unresolved_count"], 0)
        self.assertNotIn("private_path", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("stream_url", raw)
        self.assertNotIn("must-not-leak", raw)

    def test_public_status_marks_stale_camera_without_private_fields(self):
        from app.server import public_status

        upsert_camera(
            self.db_path,
            camera_id="stale-cam",
            name="오래된 카메라",
            location="local",
            status="online",
            stream_url="http://127.0.0.1:9621/private-video",
            settings={"fps": 2, "private_path": "/home/jjy_laptop/private/frame.jpg"},
            heartbeat_interval_seconds=10,
        )
        old_seen = (datetime.now(timezone.utc) - timedelta(seconds=35)).isoformat()
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("update cameras set last_seen_at=? where camera_id='stale-cam'", (old_seen,))
            conn.commit()
        create_event(
            self.db_path,
            camera_id="stale-cam",
            label="road_obstacle",
            confidence=0.9,
            risk="high",
            details={
                "stream_url": "http://127.0.0.1:9621/private-video",
                "private_path": "/home/jjy_laptop/private/frame.jpg",
            },
        )

        status = public_status(self.db_path)
        raw = json.dumps(status, ensure_ascii=False)
        stale_camera = next(camera for camera in status["cameras"] if camera["camera_id"] == "stale-cam")

        self.assertEqual(stale_camera["health"]["health_status"], "stale")
        self.assertTrue(stale_camera["health"]["is_stale"])
        self.assertEqual(status["camera_health_counts"]["stale"], 1)
        self.assertNotIn('"stream_url"', raw)
        self.assertNotIn("private-video", raw)
        self.assertNotIn("/home/jjy_laptop/private", raw)
        self.assertNotIn('"private_path"', raw)

    def test_public_camera_and_event_helpers_hide_private_fields_without_http(self):
        from app.server import camera_connection_status, camera_probe_summary_text, public_camera, public_event

        camera = upsert_camera(
            self.db_path,
            camera_id="safe-list-cam",
            name="안전 목록 카메라",
            location="local",
            status="online",
            stream_url="http://127.0.0.1:9621/private-video",
            settings={
                "fps": 2,
                "confidence_threshold": 0.62,
                "private_path": "/home/jjy_laptop/local/private/frame.jpg",
            },
        )
        event = create_event(
            self.db_path,
            camera_id="safe-list-cam",
            label="road_obstacle",
            confidence=0.91,
            risk="high",
            status="new",
            details={
                "stream_url": "http://127.0.0.1:9621/private-video",
                "private_path": "/home/jjy_laptop/local/private/frame.jpg",
                "token_hash": "must-not-leak",
            },
        )

        safe_camera = public_camera(camera)
        safe_event = public_event(event)
        raw = json.dumps({"camera": safe_camera, "event": safe_event}, ensure_ascii=False)

        self.assertEqual(safe_camera["settings"], {"fps": 2, "confidence_threshold": 0.62})
        self.assertEqual(safe_camera["connection"]["status"], "unknown")
        self.assertEqual(safe_camera["connection"]["reason"], "no_probe_report")
        self.assertEqual(camera_connection_status(safe_camera)["status"], "unknown")
        self.assertEqual(camera_probe_summary_text(safe_camera), "no report")
        self.assertEqual(safe_event["label"], "road_obstacle")
        self.assertNotIn("details", safe_event)
        self.assertNotIn('"stream_url"', raw)
        self.assertNotIn("private-video", raw)
        self.assertNotIn("/home/jjy_laptop/local/private", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("must-not-leak", raw)

    def test_sanitize_probe_report_hides_paths_and_stream_urls(self):
        from app.server import sanitize_probe_report

        report = sanitize_probe_report(
            {
                "source": "unit-test",
                "probe": {
                    "available": True,
                    "backend": "ffmpeg_directshow",
                    "device_name": "Integrated Camera",
                    "frame_path": "/home/jjy_laptop/private/probe.jpg",
                    "stream_url": "http://127.0.0.1:9621/private",
                },
                "capture": {
                    "captured": True,
                    "frame_saved": True,
                    "file_name": "laptop-cam-1_20260622T010000Z.jpg",
                    "frame_path": "/home/jjy_laptop/private/frame.jpg",
                    "capture_dir": "/home/jjy_laptop/private",
                    "stream_url": "http://127.0.0.1:9621/private",
                },
            }
        )
        raw = json.dumps(report, ensure_ascii=False)

        self.assertEqual(report["source"], "unit-test")
        self.assertTrue(report["probe"]["available"])
        self.assertTrue(report["capture"]["captured"])
        self.assertIn("laptop-cam-1_20260622T010000Z.jpg", raw)
        self.assertNotIn("frame_path", raw)
        self.assertNotIn("capture_dir", raw)
        self.assertNotIn('"stream_url"', raw)
        self.assertNotIn("/home/jjy_laptop/private", raw)
        self.assertNotIn("http://127.0.0.1:9621/private", raw)

    def test_heartbeat_event_payload_only_emits_when_unavailable(self):
        from app.server import heartbeat_event_payload

        healthy = heartbeat_event_payload("cam-1", {"available": True})
        unavailable = heartbeat_event_payload("cam-1", {"available": False, "reason": "camera_not_opened"})
        raw = json.dumps(unavailable, ensure_ascii=False)

        self.assertIsNone(healthy)
        self.assertEqual(unavailable["label"], "camera_unavailable")
        self.assertEqual(unavailable["risk"], "medium")
        self.assertIn("healthy_heartbeats_update_camera_only", raw)


class LocalMvpHttpTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "abc.db"
        init_db(self.db_path)
        upsert_camera(self.db_path, camera_id="laptop-cam-1", name="노트북 카메라", location="local")
        try:
            self.httpd = create_server("127.0.0.1", 0, self.db_path)
        except PermissionError as exc:
            self.tmp.cleanup()
            self.skipTest(f"local socket binding unavailable in this sandbox: {exc}")
        self.port = self.httpd.server_address[1]
        import threading

        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=3)
        self.tmp.cleanup()

    def get_json(self, path, headers=None):
        req = request.Request(f"http://127.0.0.1:{self.port}{path}", headers=headers or {})
        with request.urlopen(req, timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            return json.loads(resp.read().decode("utf-8"))

    def get_json_error(self, path, expected_status=400, headers=None):
        req = request.Request(f"http://127.0.0.1:{self.port}{path}", headers=headers or {})
        with self.assertRaises(HTTPError) as raised:
            request.urlopen(req, timeout=5)
        self.assertEqual(raised.exception.code, expected_status)
        return json.loads(raised.exception.read().decode("utf-8"))

    def post_json(self, path, payload, headers=None):
        body = json.dumps(payload).encode("utf-8")
        request_headers = {"Content-Type": "application/json"}
        if headers:
            request_headers.update(headers)
        req = request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=body,
            method="POST",
            headers=request_headers,
        )
        with request.urlopen(req, timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            return json.loads(resp.read().decode("utf-8"))

    def post_json_error(self, path, payload, expected_status=400, headers=None):
        body = json.dumps(payload).encode("utf-8")
        request_headers = {"Content-Type": "application/json"}
        if headers:
            request_headers.update(headers)
        req = request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=body,
            method="POST",
            headers=request_headers,
        )
        with self.assertRaises(HTTPError) as raised:
            request.urlopen(req, timeout=5)
        self.assertEqual(raised.exception.code, expected_status)
        return json.loads(raised.exception.read().decode("utf-8"))

    def delete_json(self, path, headers=None):
        req = request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            method="DELETE",
            headers=headers or {},
        )
        with request.urlopen(req, timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            return json.loads(resp.read().decode("utf-8"))

    def delete_json_error(self, path, expected_status=400, headers=None):
        req = request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            method="DELETE",
            headers=headers or {},
        )
        with self.assertRaises(HTTPError) as raised:
            request.urlopen(req, timeout=5)
        self.assertEqual(raised.exception.code, expected_status)
        return json.loads(raised.exception.read().decode("utf-8"))

    def test_health_summary_and_synthetic_detection_api(self):
        health = self.get_json("/api/health")
        summary = self.get_json("/api/summary")
        generated = self.get_json("/api/simulate-detection?camera_id=laptop-cam-1")
        events = self.get_json("/api/events")

        self.assertEqual(health["status"], "ok")
        self.assertEqual(health["mode"], "server-first-always-on")
        self.assertGreaterEqual(summary["camera_count"], 1)
        self.assertEqual(generated["event"]["camera_id"], "laptop-cam-1")
        self.assertGreaterEqual(generated["event"]["confidence"], 0.5)
        self.assertEqual(len(events["events"]), 1)

    def html(self, path):
        with request.urlopen(f"http://127.0.0.1:{self.port}{path}", timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            return resp.read().decode("utf-8")

    def post_form_no_redirect(self, path, payload):
        class NoRedirect(request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                return None

        body = urlencode(payload).encode("utf-8")
        opener = request.build_opener(NoRedirect)
        req = request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=body,
            method="POST",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        with self.assertRaises(HTTPError) as raised:
            opener.open(req, timeout=5)
        return raised.exception

    def response_headers(self, path, method="GET", headers=None):
        req = request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            method=method,
            headers=headers or {},
        )
        with request.urlopen(req, timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            resp.read()
            return resp.headers

    def error_response_headers(self, path, expected_status, method="GET", headers=None):
        req = request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            method=method,
            headers=headers or {},
        )
        with self.assertRaises(HTTPError) as raised:
            request.urlopen(req, timeout=5)
        self.assertEqual(raised.exception.code, expected_status)
        raised.exception.read()
        return raised.exception.headers

    def assert_no_store_security_headers(self, headers):
        self.assertEqual(headers.get("Cache-Control"), "no-store")
        self.assertEqual(headers.get("Pragma"), "no-cache")
        self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(headers.get("Referrer-Policy"), "no-referrer")

    def test_admin_and_api_responses_are_not_browser_cached(self):
        for path in ("/", "/login", "/signup", "/dashboard", "/developer", "/api/health", "/api/dashboard-state", "/api/status"):
            self.assert_no_store_security_headers(self.response_headers(path))

        self.assert_no_store_security_headers(self.error_response_headers("/api/auth/me", expected_status=401))

    def test_status_and_model_gate_use_active_server_capture_dir(self):
        capture_dir = self.httpd.RequestHandlerClass.capture_dir
        capture_dir.mkdir(parents=True, exist_ok=True)
        frame_name = "active-runtime-live.jpg"
        frame_path = capture_dir / frame_name
        frame_path.write_bytes(b"\xff\xd8\xff\xd9")
        now = time.time()
        os.utime(frame_path, (now, now))
        (capture_dir / "live_status.json").write_text(
            json.dumps(
                {
                    "camera_id": "laptop-cam-1",
                    "captured_at": datetime.now(timezone.utc).isoformat(),
                    "file_name": frame_name,
                    "frame_count": 42,
                    "received_fps": 31.25,
                    "source": "unit_test_active_capture_dir",
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        dashboard_state = self.get_json("/api/dashboard-state")
        public_status = self.get_json("/api/status")
        operator_gate = self.get_json("/api/model/operator-gate")["gate"]

        dashboard_fps = dashboard_state["camera_quality_gate"]["current_metrics"]["server_ingress_fps"]
        status_fps = public_status["model_operator_gate"]["camera_quality_gate_evidence"]["current_metrics"]["server_ingress_fps"]
        gate_fps = operator_gate["camera_quality_gate_evidence"]["current_metrics"]["server_ingress_fps"]

        self.assertEqual(dashboard_fps, 31.25)
        self.assertEqual(status_fps, dashboard_fps)
        self.assertEqual(gate_fps, dashboard_fps)
        self.assertFalse(public_status["model_operator_gate"]["camera_quality_gate_evidence"]["gate_passed"])
        raw = json.dumps(public_status, ensure_ascii=False)
        self.assertNotIn(str(capture_dir), raw)
        self.assertNotIn("active-runtime-live.jpg", raw)

    def test_priority_zero_required_html_routes_return_pages_over_http(self):
        required_pages = {
            "/": "로그인 / 회원가입",
            "/login": "로그인 / 회원가입",
            "/signup": "로그인 / 회원가입",
            "/dashboard": "관리자 개요",
            "/overview": "관리자 개요",
            "/cameras": "카메라 관리",
            "/events": "이벤트/처리 workflow",
            "/auth": "인증/세션 관리",
            "/model": "모델/YOLO 상태",
            "/settings": "운영 설정",
            "/db-guide": "DB 확인 안내",
            "/work-status": "작업 현황",
            "/developer": "고급/API/테스트",
            "/api-tools": "고급/API/테스트",
        }
        normal_operator_paths = {"/dashboard", "/overview", "/cameras", "/events", "/auth", "/model", "/settings"}

        for path, expected_title in required_pages.items():
            with request.urlopen(f"http://127.0.0.1:{self.port}{path}", timeout=5) as resp:
                body = resp.read().decode("utf-8")
                self.assertEqual(resp.status, 200)
                self.assertIn("text/html", resp.headers.get("Content-Type", ""))
            self.assertIn(expected_title, body)
            self.assertIn("ABC_ROAD_CCTV_PROJECT", body)
            self.assertIn("data-page-route=", body)
            self.assertIn('href="/dashboard"', body)
            if path == "/overview":
                self.assertIn('data-page-route="/dashboard"', body)
                self.assertIn("관리자 개요", body)
            if path in normal_operator_paths:
                self.assertNotIn('href="/api/dashboard-state"', body)
                self.assertNotIn('sqlite3 -readonly', body)

    def test_admin_pages_render_route_quick_switch_without_anchor_navigation(self):
        dashboard = self.html("/dashboard")
        events = self.html("/events")

        for body, active_route in ((dashboard, "/dashboard"), (events, "/events")):
            self.assertIn("관리자 route 빠른 이동", body)
            self.assertIn("각 항목은 같은 페이지 anchor가 아니라 별도 HTML route입니다.", body)
            self.assertIn(f'href="{active_route}"', body)
            self.assertIn('href="/cameras"', body)
            self.assertIn('href="/cctv-register"', body)
            self.assertIn('href="/cctv-live"', body)
            self.assertIn('href="/events"', body)
            self.assertIn('href="/operator-checklist"', body)
            self.assertIn('href="/auth"', body)
            self.assertIn('href="/session"', body)
            self.assertIn('href="/model"', body)
            self.assertIn('href="/db-guide"', body)
            self.assertIn('href="/developer"', body)
            self.assertNotIn('href="#overview"', body)
            self.assertNotIn('href="#cameras"', body)
            self.assertNotIn('href="/api/dashboard-state"', body)
            self.assertNotIn("sqlite3 -readonly local_storage/abc_road_cctv.db", body)

    def test_priority_zero_visible_outcomes_stay_split_for_nontechnical_operator(self):
        landing = self.html("/")
        operator_pages = {
            "/dashboard": self.html("/dashboard"),
            "/cameras": self.html("/cameras"),
            "/events": self.html("/events"),
            "/auth": self.html("/auth"),
            "/model": self.html("/model"),
            "/settings": self.html("/settings"),
        }
        developer = self.html("/developer")
        db_guide = self.html("/db-guide")
        work_status = self.html("/work-status")

        self.assertIn("로그인 / 회원가입", landing)
        self.assertIn("로컬 mock 로그인", landing)
        self.assertIn("로컬 mock 회원가입", landing)
        self.assertIn("관리자 페이지 지도", landing)
        self.assertIn("<td>첫 화면</td><td><a href=\"/login\">로그인/회원가입</a></td><td><code>/login</code></td>", landing)
        self.assertIn("<td>고급/API</td><td><a href=\"/developer\">고급/API/테스트</a></td><td><code>/developer</code></td>", landing)
        self.assertNotIn('href="/api/admin-page-map"', landing)
        self.assertNotIn("카메라 count/online", landing)
        self.assertNotIn('href="/api/dashboard-state"', landing)
        self.assertNotIn("sqlite3 -readonly local_storage/abc_road_cctv.db", landing)

        for path, body in operator_pages.items():
            self.assertIn(f'data-page-route="{path}"', body)
            self.assertIn("일반 운영 화면입니다. raw API 링크와 DB 직접 조회 명령은 숨기고 업무별 관리자 화면만 표시합니다.", body)
            self.assertIn("관리자 페이지 지도", body)
            self.assertIn("<strong>관리 기능은 한 페이지 anchor가 아니라 별도 route로 분리되어 있습니다.</strong>", body)
            self.assertIn("<td>매니저</td><td><a href=\"/db-guide\">DB 안전 확인</a></td><td><code>/db-guide</code></td>", body)
            self.assertIn('href="/developer"', body)
            self.assertIn('href="/db-guide"', body)
            self.assertNotIn('href="/api/admin-page-map"', body)
            self.assertNotIn('href="/api/dashboard-state"', body)
            self.assertNotIn('href="/api/status"', body)
            self.assertNotIn("sqlite3 -readonly local_storage/abc_road_cctv.db", body)
            self.assertNotIn("token_hash", body)
            self.assertNotIn("password_hash", body)

        self.assertIn("API raw JSON 링크", developer)
        self.assertIn('href="/api/health"', developer)
        self.assertIn('href="/api/summary"', developer)
        self.assertIn('href="/api/dashboard-state"', developer)
        self.assertIn('href="/api/status"', developer)
        self.assertIn('href="/api/admin-page-map"', developer)
        self.assertIn("이 raw JSON 링크들은 고급/API 페이지에만 둡니다.", developer)
        self.assertNotIn("sqlite3 -readonly local_storage/abc_road_cctv.db", developer)

        self.assertIn("DB 확인 안내", db_guide)
        self.assertIn("SQLite 위치와 읽기 전용 조회 명령", db_guide)
        self.assertIn("sqlite3 -readonly local_storage/abc_road_cctv.db", db_guide)
        self.assertIn("테이블별 건수 점검", db_guide)
        self.assertIn("select &#x27;cameras&#x27; as table_name,count(*) as row_count", db_guide)
        self.assertIn("표본 행 확인 경계", db_guide)
        self.assertIn("실제 row 값 미리보기를 렌더링하지 않고", db_guide)
        self.assertIn("/api/db/table-previews?limit=5", db_guide)
        self.assertNotIn('href="/api/dashboard-state"', db_guide)
        self.assertNotIn("token_hash", db_guide)
        self.assertNotIn("password_hash", db_guide)

        self.assertIn("작업 현황", work_status)
        self.assertIn("dashboardworker와 qaworker는 통합 작업/자동 검증에 포함될 수 있습니다.", work_status)
        self.assertIn("GitHub 최신 refs 가져오기", work_status)
        self.assertIn("GitHub에서 가져오기(fetch만)", work_status)
        self.assertIn("reset/clean/pull/merge/delete는 하지 않습니다", work_status)
        self.assertIn("라이브 반영 체크리스트", work_status)
        self.assertIn("9620 라이브 반영 후 로컬 API 4개와 필수 HTML route를 확인하세요.", work_status)
        self.assertIn("<td>로그인/회원가입 첫 화면</td><td><code>/</code></td>", work_status)
        self.assertIn("<td><code>/api/dashboard-state</code></td><td><code>curl -fsS http://127.0.0.1:9620/api/dashboard-state</code></td>", work_status)

    def test_github_fetch_button_endpoint_fetches_refs_only_without_destructive_sync(self):
        def fake_git(args, *, timeout=20):
            if args == ["rev-parse", "--abbrev-ref", "HEAD"]:
                return {"ok": True, "stdout": "main\n", "stderr": "", "returncode": 0, "timed_out": False}
            if args == ["status", "--short", "--branch"]:
                return {"ok": True, "stdout": "## main...origin/main [behind 2]\n", "stderr": "", "returncode": 0, "timed_out": False}
            if args == ["fetch", "origin", "main", "--prune"]:
                return {"ok": True, "stdout": "", "stderr": "", "returncode": 0, "timed_out": False}
            if args == ["rev-parse", "--short", "HEAD"]:
                return {"ok": True, "stdout": "local12\n", "stderr": "", "returncode": 0, "timed_out": False}
            if args == ["rev-parse", "--short", "origin/main"]:
                return {"ok": True, "stdout": "remote34\n", "stderr": "", "returncode": 0, "timed_out": False}
            if args == ["rev-list", "--left-right", "--count", "HEAD...origin/main"]:
                return {"ok": True, "stdout": "0\t2\n", "stderr": "", "returncode": 0, "timed_out": False}
            return {"ok": False, "stdout": "", "stderr": "unexpected", "returncode": 1, "timed_out": False}

        with patch("app.server._run_git_command", side_effect=fake_git):
            result = self.post_json("/api/git/fetch-latest", {})

        self.assertTrue(result["ok"])
        self.assertEqual(result["scope"], "github_fetch_latest_refs_only")
        self.assertEqual(result["action"], "git_fetch_origin_branch_prune_only")
        self.assertEqual(result["branch"], "main")
        self.assertEqual(result["head"], "local12\n")
        self.assertEqual(result["origin_head"], "remote34\n")
        self.assertEqual(result["ahead"], "0")
        self.assertEqual(result["behind"], "2")
        self.assertFalse(result["destructive_actions_performed"])
        self.assertFalse(result["merge_or_reset_performed"])
        self.assertTrue(result["policy"]["no_git_clean"])
        self.assertTrue(result["policy"]["no_git_reset"])
        self.assertTrue(result["policy"]["no_git_pull_or_merge"])

    def test_admin_page_map_contract_is_developer_only_and_matches_visible_map(self):
        page_map = self.get_json("/api/admin-page-map")
        developer = self.html("/developer")
        dashboard = self.html("/dashboard")
        routes = {row["route"]: row for row in page_map["routes"]}

        self.assertTrue(page_map["ok"])
        self.assertEqual(page_map["scope"], "admin_page_map")
        self.assertEqual(page_map["first_screen"], "/login")
        self.assertEqual(page_map["post_login_route"], "/dashboard")
        self.assertEqual(page_map["raw_json_link_visible_only_on"], "/developer")
        self.assertEqual(page_map["db_commands_visible_only_on"], "/db-guide")
        self.assertTrue(page_map["policy"]["separate_routes_not_anchors"])
        self.assertTrue(page_map["policy"]["normal_operator_pages_hide_raw_json_links"])
        self.assertTrue(routes["/developer"]["raw_json_links_allowed"])
        self.assertFalse(routes["/dashboard"]["raw_json_links_allowed"])
        self.assertTrue(routes["/db-guide"]["db_read_only_commands_allowed"])
        self.assertFalse(routes["/events"]["db_read_only_commands_allowed"])
        self.assertIn('href="/api/admin-page-map"', developer)
        self.assertNotIn('href="/api/admin-page-map"', dashboard)
        self.assertIn("관리자 페이지 지도", dashboard)
        self.assertIn("<td>일반 운영</td><td><a href=\"/events\">이벤트/처리 workflow</a></td><td><code>/events</code></td>", dashboard)

    def test_settings_page_renders_policy_sources_without_raw_api_or_private_values(self):
        settings = self.html("/settings")
        work_status = self.html("/work-status")
        policy = self.get_json("/api/settings/policy")

        self.assertEqual(policy["scope"], "settings_policy")
        self.assertEqual(policy["operator_page"], "/settings")
        self.assertEqual(policy["raw_json_link_visible_only_on"], "/developer")
        self.assertIn("설정 정책 요약", settings)
        self.assertIn("<td>정책 scope</td><td><code>settings_policy</code></td>", settings)
        self.assertIn("<td>raw JSON 위치</td><td><code>/developer</code></td>", settings)
        self.assertIn("<td>DB 안내 위치</td><td><a class=\"button\" href=\"/db-guide\">매니저 DB 화면</a></td>", settings)
        self.assertIn("설정 출처 경계", settings)
        self.assertIn("<td>서버 URL/포트</td><td><code>environment_or_process_args</code></td>", settings)
        self.assertIn("<td>카메라 ID/heartbeat/FPS/ROI</td><td><code>sqlite_camera_settings</code></td>", settings)
        self.assertIn("<td>모델 경로/confidence</td><td><code>environment_and_detector_contract</code></td>", settings)
        self.assertIn("<td>이벤트 처리 정책/SLA</td><td><code>server_policy_and_event_status_db</code></td>", settings)
        self.assertIn("<td>fps</td><td>0.1~60.0</td><td>카메라 sender 처리 속도</td>", settings)
        self.assertIn("<td>roi</td><td>문자열 또는 0~1 좌표 rectangle/polygon</td><td>도로 영역 필터 정책</td>", settings)
        self.assertIn("<td>일반 운영 화면 raw JSON 숨김</td><td>예</td>", settings)
        self.assertIn("<td>일반 운영 화면 DB 명령 숨김</td><td>예</td>", settings)
        self.assertNotIn('href="/api/settings/policy"', settings)
        self.assertNotIn("sqlite3 -readonly local_storage/abc_road_cctv.db", settings)
        self.assertNotIn("token_hash", settings)
        self.assertNotIn("password_hash", settings)
        self.assertNotIn("ABC_DETECTOR_MODEL_PATH=", settings)
        self.assertIn("로컬 health가 정상이고 Wi-Fi health만 실패하면 앱 장애보다 방화벽/라우팅 문제로 분리합니다.", work_status)
        self.assertIn("페이지 구분: 작업 현황", work_status)
        self.assertNotIn("현재 페이지: <code>/work-status</code> / 페이지 구분: 일반 운영 화면", work_status)
        self.assertNotIn("테이블별 건수 점검", work_status)

    def test_overview_exposes_compact_yolo_badge_without_raw_api_or_paths(self):
        dashboard = self.html("/dashboard")
        state = self.get_json("/api/dashboard-state")
        model_status = self.get_json("/api/model/status")
        badge = state["model_overview_badge"]
        badge_raw = json.dumps({"state_badge": badge, "model_status_badge": model_status["overview_badge"]}, ensure_ascii=False)

        self.assertEqual(badge["scope"], "model_overview_badge")
        self.assertIn(badge["public_state"], {"not_configured", "model_missing", "dependency_missing", "real_inference_disabled", "real_inference_active"})
        self.assertEqual(badge["operator_next_route"], "/model")
        self.assertTrue(badge["fallback_event_generation_active"])
        self.assertFalse(badge["completion_claim_allowed"])
        self.assertEqual(model_status["overview_badge"]["scope"], "model_overview_badge")
        self.assertEqual(model_status["overview_badge"]["public_state"], badge["public_state"])
        self.assertIn("YOLO 운영 배지", dashboard)
        self.assertIn("모델 경로, 모델 파일, CPU 의존성, fallback, 실제 추론, 카메라 게이트", dashboard)
        self.assertIn("<th>YOLO 배지</th><th>상태</th><th>판정</th>", dashboard)
        self.assertIn("모델/YOLO 상태 열기", dashboard)
        self.assertNotIn('href="/api/model/status"', dashboard)
        self.assertNotIn("ABC_DETECTOR_MODEL_PATH", badge_raw)
        self.assertNotIn("ABC_YOLO11_MODEL", badge_raw)
        self.assertNotIn("token_hash", badge_raw)
        self.assertNotIn("password_hash", badge_raw)
        self.assertNotIn("session_token", badge_raw)

    def test_landing_forms_have_no_js_post_flow_and_safe_redirect(self):
        landing = self.html("/login?return_to=/cameras")

        self.assertIn('action="/auth/form-login" method="post"', landing)
        self.assertIn('action="/auth/form-signup" method="post"', landing)
        self.assertIn('name="return_to" value="/dashboard"', landing)
        self.assertIn("자바스크립트가 꺼져 있어도 성공 시 관리자 개요로 이동합니다.", landing)
        self.assertNotIn("session_token", landing)
        self.assertNotIn("token_hash", landing)

        signup_redirect = self.post_form_no_redirect(
            "/auth/form-signup",
            {
                "email": "form-admin@example.local",
                "password": "local-test-password",
                "display_name": "폼 관리자",
                "return_to": "/cameras",
            },
        )
        signup_redirect.read()
        self.assertEqual(signup_redirect.code, 303)
        self.assertEqual(signup_redirect.headers.get("Location"), "/cameras")
        self.assertIn("abcRoadCctvSessionToken=", signup_redirect.headers.get("Set-Cookie", ""))
        self.assertNotIn("token_hash", signup_redirect.headers.get("Set-Cookie", ""))

        login_redirect = self.post_form_no_redirect(
            "/auth/form-login",
            {
                "email": "form-admin@example.local",
                "password": "local-test-password",
                "return_to": "/api/dashboard-state",
            },
        )
        login_redirect.read()
        self.assertEqual(login_redirect.code, 303)
        self.assertEqual(login_redirect.headers.get("Location"), "/dashboard")
        self.assertIn("abcRoadCctvSessionToken=", login_redirect.headers.get("Set-Cookie", ""))

        bad_login = self.post_form_no_redirect(
            "/auth/form-login",
            {
                "email": "form-admin@example.local",
                "password": "wrong-password",
                "return_to": "/events?unresolved_only=1",
            },
        )
        body = bad_login.read().decode("utf-8")
        self.assertEqual(bad_login.code, 400)
        self.assertIn("로그인 정보가 맞지 않습니다.", body)
        self.assertIn("/login?return_to=%2Fevents%3Funresolved_only%3D1", body)
        self.assertNotIn("wrong-password", body)
        self.assertNotIn("session_token", body)

    def test_admin_visible_route_matrix_proves_page_boundaries_without_html_bodies(self):
        matrix = self.get_json("/api/admin-visible-route-matrix")
        developer = self.html("/developer")
        dashboard = self.html("/dashboard")
        by_path = {row["path"]: row for row in matrix["routes"]}
        raw = json.dumps(matrix, ensure_ascii=False)

        self.assertTrue(matrix["ok"])
        self.assertEqual(matrix["scope"], "admin_visible_route_matrix")
        self.assertTrue(matrix["first_screen"]["login_signup_first"])
        self.assertFalse(matrix["first_screen"]["full_dashboard_first"])
        self.assertEqual(matrix["policy"]["raw_json_links_visible_only_on"], "/developer")
        self.assertEqual(matrix["policy"]["db_commands_visible_only_on"], "/db-guide")
        self.assertFalse(matrix["policy"]["returned_html_bodies"])
        self.assertGreaterEqual(matrix["summary"]["operator_page_count"], 6)

        self.assertTrue(by_path["/"]["login_signup_first"])
        self.assertEqual(by_path["/"]["renders_as"], "/login")
        self.assertFalse(by_path["/dashboard"]["raw_api_links_visible"])
        self.assertFalse(by_path["/dashboard"]["db_commands_visible"])
        self.assertTrue(by_path["/dashboard"]["operator_page"])
        self.assertTrue(by_path["/developer"]["raw_api_links_visible"])
        self.assertTrue(by_path["/developer"]["raw_api_allowed"])
        self.assertFalse(by_path["/developer"]["db_commands_visible"])
        self.assertTrue(by_path["/db-guide"]["db_commands_visible"])
        self.assertTrue(by_path["/db-guide"]["db_commands_allowed"])
        for row in matrix["routes"]:
            self.assertEqual(row["secret_markers_visible"], [])

        self.assertIn('href="/api/admin-visible-route-matrix"', developer)
        self.assertNotIn('href="/api/admin-visible-route-matrix"', dashboard)
        self.assertNotIn("<!doctype html", raw.lower())
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("token_hash", raw)

    def test_admin_rendered_route_audit_checks_actual_html_boundaries(self):
        audit = self.get_json("/api/admin-rendered-route-audit")
        developer = self.html("/developer")
        dashboard = self.html("/dashboard")
        db_guide = self.html("/db-guide")
        by_path = {row["path"]: row for row in audit["routes"]}
        raw = json.dumps(audit, ensure_ascii=False)

        self.assertTrue(audit["ok"])
        self.assertEqual(audit["scope"], "admin_rendered_route_audit")
        self.assertEqual(audit["raw_json_link_visible_only_on"], "/developer")
        self.assertEqual(audit["db_commands_visible_only_on"], "/db-guide")
        self.assertTrue(audit["policy"]["rendered_html_checked"])
        self.assertFalse(audit["policy"]["html_bodies_returned"])
        self.assertTrue(audit["checks"]["login_signup_first"])
        self.assertTrue(audit["checks"]["normal_operator_pages_hide_raw_api"])
        self.assertTrue(audit["checks"]["normal_operator_pages_hide_db_commands"])
        self.assertTrue(audit["checks"]["developer_pages_hold_raw_api_links"])
        self.assertTrue(audit["checks"]["db_guide_is_only_db_command_page"])
        self.assertTrue(audit["checks"]["no_same_page_anchor_navigation"])

        self.assertEqual(by_path["/"]["renders_as"], "/login")
        self.assertTrue(by_path["/"]["title_present"])
        for path in ("/dashboard", "/cameras", "/events", "/auth", "/model", "/settings"):
            self.assertTrue(by_path[path]["ok"])
            self.assertEqual(by_path[path]["surface"], "operator")
            self.assertFalse(by_path[path]["raw_api_links_visible"])
            self.assertFalse(by_path[path]["db_commands_visible"])
            self.assertEqual(by_path[path]["secret_markers_visible"], [])
        self.assertTrue(by_path["/developer"]["raw_api_links_visible"])
        self.assertFalse(by_path["/developer"]["db_commands_visible"])
        self.assertTrue(by_path["/db-guide"]["db_commands_visible"])
        self.assertFalse(by_path["/db-guide"]["raw_api_links_visible"])

        self.assertIn('href="/api/admin-rendered-route-audit"', developer)
        self.assertNotIn('href="/api/admin-rendered-route-audit"', dashboard)
        self.assertNotIn('href="/api/admin-rendered-route-audit"', db_guide)
        self.assertNotIn("<!doctype html", raw.lower())
        self.assertNotIn("sqlite3 -readonly local_storage/abc_road_cctv.db", raw)
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("token_hash", raw)

    def test_admin_user_visible_smoke_summarizes_operator_boundaries(self):
        smoke = self.get_json("/api/admin-user-visible-smoke")
        state = self.get_json("/api/dashboard-state")
        developer = self.html("/developer")
        dashboard = self.html("/dashboard")
        work_status = self.html("/work-status")
        by_path = {row["path"]: row for row in smoke["routes"]}
        raw = json.dumps(smoke, ensure_ascii=False)

        self.assertTrue(smoke["ok"])
        self.assertEqual(smoke["scope"], "admin_user_visible_smoke")
        self.assertEqual(smoke["first_screen"]["route"], "/")
        self.assertEqual(smoke["first_screen"]["renders_as"], "/login")
        self.assertTrue(smoke["first_screen"]["login_signup_first"])
        self.assertEqual(smoke["first_screen"]["post_login_route"], "/dashboard")
        self.assertEqual(smoke["raw_json_link_visible_only_on"], "/developer")
        self.assertEqual(smoke["db_commands_visible_only_on"], "/db-guide")
        self.assertEqual(smoke["failed_checks"], [])
        self.assertTrue(smoke["checks"]["separate_operator_pages"])
        self.assertTrue(smoke["checks"]["normal_pages_hide_raw_api"])
        self.assertTrue(smoke["checks"]["normal_pages_hide_db_commands"])
        self.assertTrue(smoke["checks"]["advanced_page_holds_raw_api"])
        self.assertTrue(smoke["checks"]["db_guide_holds_read_only_commands"])
        for path in ("/dashboard", "/cameras", "/events", "/auth", "/model", "/settings"):
            self.assertTrue(by_path[path]["ok"])
            self.assertFalse(by_path[path]["raw_api_links_visible"])
            self.assertFalse(by_path[path]["db_commands_visible"])
        self.assertTrue(by_path["/developer"]["raw_api_links_visible"])
        self.assertTrue(by_path["/db-guide"]["db_commands_visible"])
        self.assertEqual(state["admin_user_visible_smoke"]["scope"], "admin_user_visible_smoke")
        self.assertTrue(state["admin_user_visible_smoke"]["ok"])
        self.assertIn('href="/api/admin-user-visible-smoke"', developer)
        self.assertNotIn('href="/api/admin-user-visible-smoke"', dashboard)
        self.assertIn("사용자 화면 smoke", work_status)
        self.assertIn("상세 JSON은 고급/API 화면의 <code>/api/admin-user-visible-smoke</code>에서만 확인합니다.", work_status)
        self.assertNotIn("<!doctype html", raw.lower())
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("/home/jjy_laptop", raw)

    def test_admin_live_reflection_report_combines_smoke_ui_and_model_gate(self):
        report = self.get_json("/api/admin-live-reflection-report")
        developer = self.html("/developer")
        dashboard = self.html("/dashboard")
        work_status = self.html("/work-status")
        raw = json.dumps(report, ensure_ascii=False)

        self.assertEqual(report["scope"], "admin_live_reflection_report")
        self.assertTrue(report["post_restart_smoke"]["required_api_smoke_ok"])
        self.assertTrue(report["post_restart_smoke"]["required_html_smoke_ok"])
        self.assertEqual(report["priority_zero"]["raw_json_links_visible_only_on"], "/developer")
        self.assertEqual(report["priority_zero"]["db_commands_visible_only_on"], "/db-guide")
        self.assertTrue(report["priority_zero"]["login_signup_first"])
        self.assertTrue(report["priority_zero"]["separate_page_routes"])
        self.assertEqual(report["ui_release"]["operator_start_route"], "/")
        self.assertEqual(report["ui_release"]["developer_route"], "/developer")
        self.assertFalse(report["ui_release"]["normal_operator_pages_show_raw_json_links"])
        self.assertEqual(report["model_gate"]["normal_operator_page"], "/model")
        self.assertFalse(report["model_gate"]["camera_gate_passed"])
        self.assertIn("display_fps", report["camera_gate"]["required_metrics"])
        self.assertEqual(report["raw_json_link_visible_only_on"], "/developer")
        self.assertFalse(report["normal_operator_pages_show_raw_json_links"])
        self.assertFalse(report["policy"]["response_bodies_returned"])
        self.assertIn('href="/api/admin-live-reflection-report"', developer)
        self.assertNotIn('href="/api/admin-live-reflection-report"', dashboard)
        self.assertNotIn('href="/api/admin-live-reflection-report"', work_status)
        self.assertIn("/api/admin-live-reflection-report", work_status)
        self.assertNotIn("<!doctype html", raw.lower())
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)

    def test_admin_operator_acceptance_snapshot_is_advanced_only_and_operator_safe(self):
        snapshot = self.get_json("/api/admin-operator-acceptance-snapshot")
        developer = self.html("/developer")
        dashboard = self.html("/dashboard")
        model_html = self.html("/model")
        raw = json.dumps(snapshot, ensure_ascii=False)

        self.assertEqual(snapshot["scope"], "admin_operator_acceptance_snapshot")
        self.assertTrue(snapshot["ok"])
        self.assertEqual(snapshot["required_first_screen"]["route"], "/")
        self.assertEqual(snapshot["required_first_screen"]["title_ko"], "로그인 / 회원가입")
        self.assertTrue(snapshot["required_first_screen"]["login_signup_first"])
        self.assertFalse(snapshot["required_first_screen"]["full_dashboard_first"])
        self.assertEqual(snapshot["developer_route"], "/developer")
        self.assertEqual(snapshot["raw_json_link_visible_only_on"], "/developer")
        self.assertEqual(snapshot["db_commands_visible_only_on"], "/db-guide")
        self.assertEqual(snapshot["operator_routes"], ["/dashboard", "/cameras", "/events", "/auth", "/model", "/settings"])
        self.assertEqual(snapshot["manager_routes"], ["/db-guide", "/work-status"])
        self.assertTrue(snapshot["acceptance_checks"]["local_smoke_ok"])
        self.assertTrue(snapshot["acceptance_checks"]["required_api_smoke_ok"])
        self.assertTrue(snapshot["acceptance_checks"]["required_html_smoke_ok"])
        self.assertTrue(snapshot["acceptance_checks"]["rendered_route_audit_ok"])
        self.assertTrue(snapshot["acceptance_checks"]["normal_operator_pages_hide_raw_api"])
        self.assertTrue(snapshot["acceptance_checks"]["normal_operator_pages_hide_db_commands"])
        self.assertTrue(snapshot["acceptance_checks"]["developer_pages_hold_raw_api_links"])
        self.assertTrue(snapshot["acceptance_checks"]["db_guide_is_only_db_command_page"])
        self.assertEqual(snapshot["failed_routes"], [])
        self.assertEqual(snapshot["failed_local_smoke_paths"], [])
        self.assertIn("camera", snapshot["overview_at_a_glance"])
        self.assertIn("event", snapshot["overview_at_a_glance"])
        self.assertEqual(snapshot["model_next_step"]["route"], "/model")
        self.assertFalse(snapshot["model_next_step"]["completion_claim_allowed"])
        self.assertFalse(snapshot["policy"]["response_bodies_returned"])
        self.assertFalse(snapshot["policy"]["normal_operator_pages_show_raw_json_links"])
        self.assertFalse(snapshot["privacy"]["contains_auth_hashes"])
        self.assertFalse(snapshot["privacy"]["contains_model_absolute_path"])
        self.assertIn('href="/api/admin-operator-acceptance-snapshot"', developer)
        self.assertNotIn('href="/api/admin-operator-acceptance-snapshot"', dashboard)
        self.assertNotIn('href="/api/admin-operator-acceptance-snapshot"', model_html)
        self.assertNotIn("<!doctype html", raw.lower())
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("/home/jjy_laptop", raw)

    def test_admin_live_route_smoke_contract_is_developer_only_and_lists_required_routes(self):
        contract = self.get_json("/api/admin-live-route-smoke-contract")
        developer = self.html("/developer")
        dashboard = self.html("/dashboard")
        work_status = self.html("/work-status")
        raw = json.dumps(contract, ensure_ascii=False)
        html_paths = {row["path"] for row in contract["html_routes"]}
        api_paths = {row["path"] for row in contract["api_routes"]}

        self.assertTrue(contract["ok"])
        self.assertEqual(contract["scope"], "admin_live_route_smoke_contract")
        self.assertEqual(contract["raw_json_link_visible_only_on"], "/developer")
        self.assertEqual(contract["db_commands_visible_only_on"], "/db-guide")
        self.assertFalse(contract["normal_operator_pages_show_raw_json_links"])
        self.assertEqual(contract["wifi_health_url"], "http://32.192.196.129:9620/api/health")
        self.assertGreaterEqual(contract["required_html_count"], 12)
        self.assertEqual(api_paths, {"/api/health", "/api/summary", "/api/dashboard-state", "/api/status"})
        for path in {
            "/",
            "/login",
            "/dashboard",
            "/cameras",
            "/events",
            "/auth",
            "/model",
            "/settings",
            "/developer",
            "/api-tools",
            "/db-guide",
            "/work-status",
        }:
            self.assertIn(path, html_paths)
        self.assertIn('href="/api/admin-live-route-smoke-contract"', developer)
        self.assertNotIn('href="/api/admin-live-route-smoke-contract"', dashboard)
        self.assertNotIn('href="/api/admin-live-route-smoke-contract"', work_status)
        self.assertNotIn("<!doctype html", raw.lower())
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("/home/jjy_laptop", raw)

    def test_admin_entrypoint_contract_is_advanced_only_and_operator_safe(self):
        contract = self.get_json("/api/admin-entrypoint-contract")
        developer = self.html("/developer")
        dashboard = self.html("/dashboard")
        landing = self.html("/")
        raw = json.dumps(contract, ensure_ascii=False)

        self.assertEqual(contract["scope"], "admin_entrypoint_contract")
        self.assertTrue(contract["ok"])
        self.assertEqual(contract["first_screen"]["route"], "/")
        self.assertEqual(contract["first_screen"]["renders_as"], "/login")
        self.assertTrue(contract["first_screen"]["login_signup_first"])
        self.assertFalse(contract["first_screen"]["full_dashboard_first"])
        self.assertEqual(contract["after_login"]["default_route"], "/dashboard")
        self.assertEqual(contract["boundaries"]["raw_json_links_visible_only_on"], "/developer")
        self.assertEqual(contract["boundaries"]["db_commands_visible_only_on"], "/db-guide")
        self.assertEqual(contract["links"]["work_status"], "/work-status")
        self.assertGreaterEqual(len(contract["operator_routes"]), 6)
        for row in contract["operator_routes"]:
            self.assertTrue(row["ok"])
            self.assertFalse(row["raw_api_links_visible"])
            self.assertFalse(row["db_commands_visible"])
        self.assertIn("camera_count", contract["after_login"]["overview_cards"])
        self.assertIn('href="/api/admin-entrypoint-contract"', developer)
        self.assertNotIn('href="/api/admin-entrypoint-contract"', dashboard)
        self.assertNotIn('href="/api/admin-entrypoint-contract"', landing)
        self.assertNotIn("<!doctype html", raw.lower())
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)

    def test_model_status_operator_contract_is_visible_without_real_inference_claim(self):
        model_status = self.get_json("/api/model/status")["detector"]
        dashboard_state = self.get_json("/api/dashboard-state")
        operator_gate = self.get_json("/api/model/operator-gate")["gate"]
        operator_status_card = self.get_json("/api/model/operator-status-card")["status_card"]
        operator_decision_summary = self.get_json("/api/model/operator-decision-summary")["summary"]
        safe_progress_receipt = self.get_json("/api/model/safe-progress-receipt")["receipt"]
        fallback_contract = self.get_json("/api/model/fallback-contract")["contract"]
        action_plan = self.get_json("/api/model/operator-action-plan")["action_plan"]
        preflight_runbook = self.get_json("/api/model/preflight-runbook")["runbook"]
        local_preflight = self.get_json("/api/model/local-preflight")["preflight"]
        environment_safety = self.get_json("/api/model/environment-safety-check")["environment_safety"]
        step_groups = self.get_json("/api/model/operator-step-groups")["step_groups"]
        safe_start_checklist = self.get_json("/api/model/safe-start-checklist")["checklist"]
        next_safe_work = self.get_json("/api/model/next-safe-work")["next_safe_work"]
        operator_next_step = self.get_json("/api/model/operator-next-step")["next_step"]
        operator_next_queue = self.get_json("/api/model/operator-next-queue")["queue"]
        dependency_runbook = self.get_json("/api/model/dependency-runbook")["runbook"]
        claim_guard = self.get_json("/api/model/claim-guard")["guard"]
        claim_audit = self.get_json("/api/model/claim-audit")["audit"]
        field_acceptance = self.get_json("/api/model/field-acceptance-checklist")["checklist"]
        state_guide = self.get_json("/api/model/public-state-guide")["guide"]
        fallback_audit = self.get_json("/api/model/fallback-audit")["audit"]
        public_status = self.get_json("/api/status")
        model_html = self.html("/model")
        developer_html = self.html("/developer")
        raw = json.dumps(
            {
                "model_status": model_status,
                "dashboard_state": dashboard_state,
                "operator_gate": operator_gate,
                "action_plan": action_plan,
                "step_groups": step_groups,
                "safe_start_checklist": safe_start_checklist,
                "next_safe_work": next_safe_work,
                "operator_next_queue": operator_next_queue,
                "operator_decision_summary": operator_decision_summary,
                "safe_progress_receipt": safe_progress_receipt,
                "dependency_runbook": dependency_runbook,
                "field_acceptance": field_acceptance,
                "local_preflight": local_preflight,
                "environment_safety": environment_safety,
                "state_guide": state_guide,
                "fallback_audit": fallback_audit,
                "public_status": public_status,
            },
            ensure_ascii=False,
        )

        self.assertIn(model_status["public_state"], {"not_configured", "model_missing", "real_inference_disabled"})
        self.assertIn(model_status["operator_status_ko"], {"모델 경로 미설정", "설정된 모델 파일 없음", "실제 추론 비활성, metadata fallback 사용"})
        self.assertIn("operator_next_step_ko", model_status)
        self.assertEqual(model_status["operator_next_route"], "/model")
        self.assertEqual(model_status["operator_next_route_label_ko"], "모델/YOLO 상태")
        self.assertIn("operator_one_line_ko", model_status)
        self.assertIn("fallback 활성", model_status["operator_one_line_ko"])
        self.assertIn("카메라 게이트 미통과", model_status["operator_one_line_ko"])
        self.assertIn("dependency_status", model_status)
        self.assertIn("operator_state_ko", model_status["dependency_status"])
        self.assertIn("next_step_ko", model_status["dependency_status"])
        self.assertEqual(
            set(model_status["dependency_status"]["packages"]),
            {"PIL", "numpy", "opencv_cv2", "torch", "ultralytics"},
        )
        self.assertEqual(model_status["dependency_status"]["required_imports"]["opencv_cv2"], "cv2")
        self.assertEqual(model_status["configuration"]["model_path_env_keys"], ["ABC_DETECTOR_MODEL_PATH", "ABC_YOLO11_MODEL"])
        self.assertIsNone(model_status["configuration"]["selected_model_path_env_key"])
        self.assertFalse(model_status["configuration"]["model_path_value_exposed"])
        self.assertEqual(model_status["configuration"]["operator_config_status_ko"], "모델 경로 env 미설정")
        self.assertIn("operator_gate_checklist", model_status)
        self.assertIn("model_operator_gate", model_status)
        progress_summary = model_status["operator_progress_summary"]
        self.assertEqual(progress_summary["scope"], "model_operator_progress_summary")
        self.assertEqual(progress_summary["normal_operator_page"], "/model")
        self.assertEqual(progress_summary["raw_json_link_visible_only_on"], "/developer")
        self.assertEqual(progress_summary["public_state"], model_status["public_state"])
        self.assertTrue(progress_summary["fallback_event_generation_active"])
        self.assertFalse(progress_summary["real_model_inference_active"])
        self.assertFalse(progress_summary["camera_gate_passed"])
        self.assertFalse(progress_summary["completion_claim_allowed"])
        self.assertEqual(progress_summary["ready_now_ko"], "metadata fallback 이벤트 생성")
        self.assertIn("실제 YOLO 추론", progress_summary["blocked_until_ko"])
        self.assertIn("카메라 품질 게이트", progress_summary["blocked_until_ko"])
        self.assertEqual(progress_summary["next_operator_route"], "/model")
        self.assertFalse(progress_summary["privacy"]["contains_model_absolute_path"])
        self.assertFalse(progress_summary["privacy"]["contains_frame_pixels"])
        self.assertIn("유료 GPU", model_html)
        self.assertIn("metadata fallback", model_html)
        self.assertIn("카메라 게이트", model_html)
        self.assertIn("YOLO 작업 배정 상태", model_html)
        self.assertIn("YOLO 단계 그룹", model_html)
        self.assertIn("안전 기준 유지", model_html)
        self.assertIn("로컬 모델 준비", model_html)
        self.assertIn("활성 증거 확인", model_html)
        self.assertIn("CPU 의존성", model_html)
        self.assertIn("유료 GPU/클라우드 생성과 대형 모델 자동 다운로드 금지", model_html)
        self.assertIn("YOLO 운영 게이트 체크리스트", model_html)
        self.assertIn("YOLO 운영자 재확인 체크포인트", model_html)
        self.assertIn("YOLO 운영자 다음 조치 계획", model_html)
        self.assertIn("YOLO 안전 시작 체크리스트", model_html)
        self.assertIn("지금 가능한 작업", model_html)
        self.assertIn("준비 전 차단", model_html)
        self.assertIn("모델 준비 runbook", model_html)
        self.assertIn("YOLO 로컬 적용 preflight", model_html)
        self.assertIn("안전 실행 명령", model_html)
        self.assertIn("명령은 서버 로컬 검증과 읽기 전용 상태 확인만 수행", model_html)
        self.assertIn("서버/노트북 실행 guard", model_html)
        self.assertIn("제품 반영은 서버 9620이 기본이며, 노트북 routine loop는 명시 허용 전까지 시작하지 않습니다.", model_html)
        self.assertIn("<td>기본 실행 대상</td><td>always-on 서버</td><td>정상</td>", model_html)
        self.assertIn("<td>노트북 routine loop</td><td>차단</td><td>정상</td>", model_html)
        self.assertIn("<td>모델 artifact 정책</td><td>커밋 금지</td><td>정상</td>", model_html)
        self.assertIn("모델 공개 상태 해석표", model_html)
        self.assertIn("운영자용 YOLO 공개 상태 요약", model_html)
        self.assertIn("모델 운영 상태 카드", model_html)
        self.assertIn("모델 운영 판정 요약", model_html)
        self.assertIn("YOLO 진행 판정 요약", model_html)
        self.assertIn("<td>지금 가능한 작업</td><td>metadata fallback 이벤트 생성</td>", model_html)
        self.assertIn("<td>완료 주장</td><td>아직 불가</td>", model_html)
        self.assertIn("완료 전 남은 조건", model_html)
        self.assertIn("운영자 한 줄 요약", model_html)
        self.assertIn("YOLO 안전 진행 영수증", model_html)
        self.assertIn("fallback 이벤트 파이프라인", model_html)
        self.assertIn("유료 GPU/클라우드 생성, 대형 모델 자동 다운로드, 모델 절대경로 노출 없이 진행 상태만 표시합니다.", model_html)
        self.assertIn(model_status["operator_one_line_ko"], model_html)
        self.assertIn("<td>공개 상태</td>", model_html)
        self.assertIn(f"<code>{model_status['public_state']}</code>", model_html)
        self.assertIn("<td>모델 경로 설정</td>", model_html)
        self.assertIn("<td>모델 파일 존재</td>", model_html)
        self.assertIn("<td>fallback 이벤트</td>", model_html)
        self.assertIn("<td>실제 YOLO 추론</td>", model_html)
        self.assertIn("<td>카메라 게이트</td>", model_html)
        self.assertIn("<td>다음 확인 화면</td>", model_html)
        self.assertIn('href="/model">모델/YOLO 상태</a>', model_html)
        self.assertNotIn('href="/api/model/safe-progress-receipt"', model_html)
        self.assertIn('href="/api/model/safe-progress-receipt"', developer_html)
        self.assertIn("<td>모델 경로 재확인</td>", model_html)
        self.assertIn("<td>모델 파일 재확인</td>", model_html)
        self.assertIn("<td>fallback 이벤트 재확인</td>", model_html)
        self.assertIn("<td>완료 주장 재확인</td>", model_html)
        self.assertIn("실제 추론 완료로 주장하지 않음", model_html)
        self.assertIn("display FPS, frame_id 단조 증가, duplicate 0, latency 100ms 이하 실측 필요", model_html)
        self.assertIn("<code>not_configured</code>", model_html)
        self.assertIn("<code>model_missing</code>", model_html)
        self.assertIn("fallback 이벤트 경로 유지", model_html)
        self.assertIn("fallback 이벤트 단계 추적", model_html)
        self.assertIn("<td>1. metadata 수신</td>", model_html)
        self.assertIn("<td>2. fallback detector</td><td>활성</td>", model_html)
        self.assertIn("<td>3. ROI/중복 정책</td>", model_html)
        self.assertIn("<td>4. 이벤트 처리 큐</td>", model_html)
        self.assertIn('href="/events?unresolved_only=1">이벤트/처리 workflow 열기</a>', model_html)
        self.assertIn("fallback 연결만 완료로 봅니다", model_html)
        self.assertIn("카메라 품질 게이트 실측 근거", model_html)
        self.assertIn("브라우저 표시 실측 대기", model_html)
        self.assertIn("fallback metadata 이벤트 생성은 사용 가능하지만", model_html)
        self.assertIn("fallback readiness 계약", model_html)
        self.assertIn("metadata fallback 이벤트 입력 가능", model_html)
        fallback_readiness = model_status["fallback_event_generation_readiness_contract"]
        self.assertEqual(fallback_readiness["scope"], "fallback_event_generation_readiness_contract")
        self.assertTrue(fallback_readiness["ready_for_metadata_event"])
        self.assertEqual(fallback_readiness["endpoint"], "/api/detect-metadata")
        self.assertEqual(fallback_readiness["accepted_input"], "camera_id_and_metadata_json_only")
        self.assertFalse(fallback_readiness["frame_pixels_required"])
        self.assertFalse(fallback_readiness["model_file_required"])
        self.assertTrue(fallback_readiness["uses_roi_and_cooldown_policy"])
        self.assertEqual(fallback_readiness["normal_operator_page"], "/model")
        self.assertEqual(fallback_readiness["raw_json_link_visible_only_on"], "/developer")
        self.assertTrue(fallback_readiness["privacy"]["metadata_only"])
        self.assertFalse(fallback_readiness["privacy"]["contains_frame_pixels"])
        self.assertFalse(fallback_readiness["privacy"]["contains_model_absolute_path"])
        recheck_points = {item["key"]: item for item in model_status["operator_recheck_points"]}
        self.assertEqual(
            set(recheck_points),
            {"model_path_recheck", "model_file_recheck", "fallback_pipeline_recheck", "completion_claim_recheck"},
        )
        self.assertEqual(recheck_points["completion_claim_recheck"]["state_ko"], "아직 불가")
        self.assertIn("완료로 보고하지 않습니다", recheck_points["completion_claim_recheck"]["operator_action_ko"])
        self.assertNotIn('href="/api/model/status"', model_html)
        self.assertEqual(operator_status_card["scope"], "model_operator_status_card")
        self.assertEqual(operator_status_card["normal_operator_page"], "/model")
        self.assertEqual(operator_status_card["raw_json_link_visible_only_on"], "/developer")
        self.assertEqual(operator_status_card["public_state"], model_status["public_state"])
        self.assertEqual(operator_status_card["model_status"], model_status["model_status"])
        self.assertTrue(operator_status_card["fallback_event_generation_active"])
        self.assertFalse(operator_status_card["real_inference_active"])
        self.assertFalse(operator_status_card["camera_quality_gate_passed"])
        self.assertFalse(operator_status_card["completion_claim_allowed"])
        self.assertIn("완료로 주장하지 않습니다", operator_status_card["claim_policy_ko"])
        self.assertEqual(operator_decision_summary["scope"], "model_operator_decision_summary")
        self.assertEqual(operator_decision_summary["normal_operator_page"], "/model")
        self.assertEqual(operator_decision_summary["raw_json_link_visible_only_on"], "/developer")
        self.assertFalse(operator_decision_summary["completion_claim_allowed"])
        self.assertIn("완료로 주장하지 않습니다", operator_decision_summary["completion_claim_ko"])
        self.assertIn("실제 YOLO 추론", operator_decision_summary["blocking_labels_ko"])
        self.assertIn("카메라 품질 게이트", operator_decision_summary["blocking_labels_ko"])
        decision_by_key = {row["key"]: row for row in operator_decision_summary["decision_rows"]}
        self.assertEqual(
            set(decision_by_key),
            {"fallback_event_generation", "model_configuration", "real_yolo_inference", "camera_quality_gate", "event_queue"},
        )
        self.assertTrue(decision_by_key["fallback_event_generation"]["ok"])
        self.assertFalse(decision_by_key["real_yolo_inference"]["ok"])
        self.assertFalse(decision_by_key["camera_quality_gate"]["ok"])
        self.assertFalse(operator_decision_summary["privacy"]["contains_model_absolute_path"])
        self.assertFalse(operator_decision_summary["privacy"]["contains_frame_pixels"])
        self.assertEqual(safe_progress_receipt["scope"], "model_safe_progress_receipt")
        self.assertEqual(safe_progress_receipt["normal_operator_page"], "/model")
        self.assertEqual(safe_progress_receipt["raw_json_link_visible_only_on"], "/developer")
        self.assertTrue(safe_progress_receipt["fallback_event_generation_active"])
        self.assertFalse(safe_progress_receipt["real_model_inference_active"])
        self.assertFalse(safe_progress_receipt["camera_gate_passed"])
        self.assertFalse(safe_progress_receipt["completion_claim_allowed"])
        self.assertIn("실제 YOLO 추론", safe_progress_receipt["blocked_completion_labels_ko"])
        self.assertIn("카메라 품질 게이트", safe_progress_receipt["blocked_completion_labels_ko"])
        receipt_rows = {row["key"]: row for row in safe_progress_receipt["rows"]}
        self.assertEqual(set(receipt_rows), {"fallback_pipeline", "model_path", "model_file", "real_inference", "camera_quality_gate"})
        self.assertTrue(receipt_rows["fallback_pipeline"]["ok"])
        self.assertFalse(receipt_rows["real_inference"]["ok"])
        self.assertFalse(receipt_rows["camera_quality_gate"]["ok"])
        self.assertFalse(safe_progress_receipt["privacy"]["contains_model_absolute_path"])
        self.assertFalse(safe_progress_receipt["privacy"]["contains_frame_pixels"])
        self.assertIn("model_operator_status_card", dashboard_state)
        self.assertEqual(dashboard_state["model_operator_status_card"]["public_state"], operator_status_card["public_state"])
        self.assertIn("model_operator_decision_summary", dashboard_state)
        self.assertEqual(dashboard_state["model_operator_decision_summary"]["scope"], "model_operator_decision_summary")
        self.assertEqual(public_status["model_operator_decision_summary"]["completion_claim_allowed"], operator_decision_summary["completion_claim_allowed"])
        self.assertEqual(
            dashboard_state["model_operator_progress_summary"]["scope"],
            "model_operator_progress_summary",
        )
        self.assertFalse(dashboard_state["model_operator_progress_summary"]["completion_claim_allowed"])
        self.assertEqual(public_status["model_operator_status_card"]["completion_claim_allowed"], operator_status_card["completion_claim_allowed"])
        self.assertIn('href="/api/model/operator-status-card"', developer_html)
        self.assertIn('href="/api/model/operator-decision-summary"', developer_html)
        self.assertNotIn('href="/api/model/operator-status-card"', model_html)
        self.assertNotIn('href="/api/model/operator-decision-summary"', model_html)
        self.assertEqual(state_guide["scope"], "model_public_state_guide")
        self.assertEqual(state_guide["normal_operator_page"], "/model")
        self.assertEqual(state_guide["raw_json_link_visible_only_on"], "/developer")
        self.assertEqual(state_guide["current_public_state"], model_status["public_state"])
        self.assertFalse(state_guide["completion_claim_allowed"])
        self.assertEqual(state_guide["completion_requires"], ["real_inference_active", "camera_quality_gate_passed"])
        guide_by_state = {row["public_state"]: row for row in state_guide["rows"]}
        self.assertTrue(guide_by_state["not_configured"]["fallback_expected"])
        self.assertFalse(guide_by_state["model_missing"]["real_inference_active"])
        self.assertEqual(guide_by_state["real_inference_active"]["operator_action_ko"], "카메라 품질 게이트까지 통과한 뒤에만 최종 완료로 주장합니다.")
        self.assertEqual(action_plan["scope"], "model_operator_action_plan")
        self.assertEqual(action_plan["normal_operator_page"], "/model")
        self.assertEqual(action_plan["raw_json_link_visible_only_on"], "/developer")
        self.assertFalse(action_plan["completion_claim_allowed"])
        self.assertGreaterEqual(action_plan["blocking_count"], 1)
        self.assertEqual(action_plan["actions"][0]["key"], "keep_fallback_pipeline")
        self.assertEqual(action_plan["actions"][-1]["key"], "verify_camera_quality_gate")
        self.assertEqual(preflight_runbook["scope"], "model_preflight_runbook")
        self.assertEqual(preflight_runbook["normal_operator_page"], "/model")
        self.assertEqual(preflight_runbook["raw_json_link_visible_only_on"], "/developer")
        self.assertFalse(preflight_runbook["completion_claim_allowed"])
        self.assertEqual(
            [step["key"] for step in preflight_runbook["steps"]],
            ["fallback_baseline", "model_path", "model_file", "cpu_dependencies", "real_inference", "camera_quality_gate"],
        )
        self.assertEqual(preflight_runbook["next_step"]["key"], "model_path")
        self.assertIn("유료 GPU/클라우드 생성", preflight_runbook["safety_policy_ko"])
        self.assertIn("model_preflight_runbook", dashboard_state)
        self.assertEqual(dashboard_state["model_preflight_runbook"]["next_step"]["key"], preflight_runbook["next_step"]["key"])
        self.assertIn("<td>모델 경로 설정</td>", model_html)
        self.assertIn("<td>CPU 의존성</td>", model_html)
        self.assertIn("<td>카메라 품질 게이트</td>", model_html)
        self.assertIn("<code>env_key</code>", model_html)
        self.assertIn("python3 -m py_compile app/server.py app/db.py app/detector.py app/event_policy.py scripts/camera_sender.py", model_html)
        self.assertEqual(step_groups["scope"], "model_operator_step_groups")
        self.assertEqual(step_groups["normal_operator_page"], "/model")
        self.assertEqual(step_groups["raw_json_link_visible_only_on"], "/developer")
        self.assertFalse(step_groups["completion_claim_allowed"])
        self.assertEqual([group["key"] for group in step_groups["groups"]], ["safety_baseline", "local_model_preparation", "activation_proof"])
        self.assertEqual(step_groups["next_group"]["key"], "local_model_preparation")
        self.assertIn("model_operator_action_plan", dashboard_state)
        self.assertIn("model_operator_step_groups", dashboard_state)
        self.assertIn("model_local_preflight_packet", dashboard_state)
        self.assertIn("model_safe_start_checklist", dashboard_state)
        self.assertEqual(dashboard_state["model_operator_action_plan"]["blocking_count"], action_plan["blocking_count"])
        self.assertEqual(dashboard_state["model_operator_step_groups"]["pending_count"], step_groups["pending_count"])
        self.assertEqual(dashboard_state["model_local_preflight_packet"]["scope"], "model_local_preflight_packet")
        self.assertFalse(dashboard_state["model_local_preflight_packet"]["completion_claim_allowed"])
        self.assertEqual(safe_start_checklist["scope"], "model_safe_start_checklist")
        self.assertEqual(safe_start_checklist["normal_operator_page"], "/model")
        self.assertEqual(safe_start_checklist["raw_json_link_visible_only_on"], "/developer")
        self.assertFalse(safe_start_checklist["completion_claim_allowed"])
        self.assertEqual([item["key"] for item in safe_start_checklist["allowed_now"]], ["metadata_fallback_events", "cpu_dependency_check", "camera_gate_monitoring"])
        self.assertEqual([item["key"] for item in safe_start_checklist["blocked_until_ready"]], ["real_yolo_inference_claim", "camera_gate_claim"])
        self.assertIn("대형 YOLO 모델 자동 다운로드", safe_start_checklist["forbidden_actions"])
        self.assertEqual(
            dashboard_state["model_safe_start_checklist"]["next_operator_step_ko"],
            safe_start_checklist["next_operator_step_ko"],
        )
        self.assertEqual(
            public_status["model_safe_start_checklist"]["completion_claim_allowed"],
            safe_start_checklist["completion_claim_allowed"],
        )
        self.assertEqual(next_safe_work["scope"], "model_next_safe_work")
        self.assertEqual(next_safe_work["normal_operator_page"], "/model")
        self.assertEqual(next_safe_work["raw_json_link_visible_only_on"], "/developer")
        self.assertEqual(next_safe_work["next_step"]["key"], "model_path_config")
        self.assertEqual(next_safe_work["next_step"]["state_ko"], "미설정")
        self.assertFalse(next_safe_work["completion_claim_allowed"])
        self.assertTrue(next_safe_work["fallback_event_generation_active"])
        self.assertEqual(
            [item["key"] for item in next_safe_work["steps"]],
            [
                "model_path_config",
                "model_file_present",
                "cpu_dependency_ready",
                "fallback_event_path",
                "real_inference_active",
                "camera_quality_gate",
            ],
        )
        self.assertIn("model_next_safe_work", dashboard_state)
        self.assertIn("model_next_safe_work", public_status)
        self.assertEqual(dashboard_state["model_next_safe_work"]["next_step"], next_safe_work["next_step"])
        self.assertEqual(public_status["model_next_safe_work"]["completion_claim_allowed"], next_safe_work["completion_claim_allowed"])
        self.assertIn("다음 안전 작업", model_html)
        self.assertIn("<td>다음 차단 지점</td><td>모델 경로 설정</td>", model_html)
        self.assertIn("<td>모델 경로 설정</td><td>미설정</td>", model_html)
        self.assertIn("<td>fallback 이벤트 경로</td><td>활성</td>", model_html)
        self.assertIn('href="/api/model/next-safe-work"', developer_html)
        self.assertNotIn('href="/api/model/next-safe-work"', model_html)
        self.assertEqual(operator_next_step["scope"], "model_operator_next_step")
        self.assertEqual(operator_next_step["normal_operator_page"], "/model")
        self.assertEqual(operator_next_step["raw_json_link_visible_only_on"], "/developer")
        self.assertEqual(operator_next_step["next_step"], next_safe_work["next_step"])
        self.assertEqual(operator_next_step["label_ko"], "모델 경로 설정")
        self.assertEqual(operator_next_step["state_ko"], "미설정")
        self.assertEqual(operator_next_step["route"], "/model")
        self.assertTrue(operator_next_step["fallback_event_generation_active"])
        self.assertFalse(operator_next_step["completion_claim_allowed"])
        self.assertFalse(operator_next_step["privacy"]["contains_model_absolute_path"])
        self.assertFalse(operator_next_step["privacy"]["contains_private_paths"])
        self.assertIn('href="/api/model/operator-next-step"', developer_html)
        self.assertNotIn('href="/api/model/operator-next-step"', model_html)
        self.assertEqual(operator_next_queue["scope"], "model_operator_next_queue")
        self.assertEqual(operator_next_queue["normal_operator_page"], "/model")
        self.assertEqual(operator_next_queue["raw_json_link_visible_only_on"], "/developer")
        self.assertEqual(operator_next_queue["first_item"]["key"], "model_safe_work")
        self.assertEqual(operator_next_queue["first_item"]["label_ko"], "모델 경로 설정")
        self.assertFalse(operator_next_queue["completion_claim_allowed"])
        self.assertGreaterEqual(operator_next_queue["item_count"], 3)
        self.assertIn("model_operator_next_queue", dashboard_state)
        self.assertIn("model_operator_next_queue", public_status)
        self.assertEqual(dashboard_state["model_operator_next_queue"]["first_item"], operator_next_queue["first_item"])
        self.assertEqual(public_status["model_operator_next_queue"]["completion_claim_allowed"], operator_next_queue["completion_claim_allowed"])
        self.assertIn("운영자 다음 작업 큐", model_html)
        self.assertIn("<th>순서</th><th>작업</th><th>상태</th><th>운영자 조치</th><th>화면</th>", model_html)
        self.assertIn("<td>1</td><td>모델 경로 설정</td><td>미설정</td>", model_html)
        self.assertIn("<td>3</td><td>카메라 게이트 실측</td><td>미통과</td>", model_html)
        self.assertIn('href="/api/model/operator-next-queue"', developer_html)
        self.assertNotIn('href="/api/model/operator-next-queue"', model_html)
        self.assertEqual(dependency_runbook["scope"], "model_dependency_runbook")
        self.assertEqual(dependency_runbook["normal_operator_page"], "/model")
        self.assertEqual(dependency_runbook["raw_json_link_visible_only_on"], "/developer")
        self.assertEqual(environment_safety["runtime_guard_policy_ko"], "제품 반영은 서버 9620이 기본이며, 노트북 routine loop는 명시 허용 전까지 시작하지 않습니다.")
        self.assertEqual(environment_safety["runtime_guard_count"], 4)
        runtime_guards = {item["key"]: item for item in environment_safety["runtime_guards"]}
        self.assertEqual(runtime_guards["default_execution_target"]["state_ko"], "always-on 서버")
        self.assertEqual(runtime_guards["laptop_runtime_loops"]["state_ko"], "차단")
        self.assertTrue(runtime_guards["camera_test_exception"]["ok"])
        self.assertEqual(runtime_guards["model_artifact_policy"]["state_ko"], "커밋 금지")
        self.assertFalse(dependency_runbook["completion_claim_allowed"])
        self.assertEqual(
            [row["key"] for row in dependency_runbook["rows"]],
            ["ultralytics", "torch", "opencv_cv2", "numpy", "PIL"],
        )
        self.assertIn("copy_safe_check_command", dependency_runbook)
        self.assertFalse(dependency_runbook["privacy"]["contains_model_absolute_path"])
        self.assertFalse(dependency_runbook["privacy"]["contains_frame_pixels"])
        self.assertIn("YOLO CPU 의존성 runbook", model_html)
        self.assertIn("<th>키</th><th>역할</th><th>import</th><th>상태</th><th>실제 YOLO</th><th>운영자 조치</th>", model_html)
        self.assertIn("의존성만 준비되어도 실제 YOLO 추론 완료로 주장하지 않습니다.", model_html)
        self.assertIn("model_dependency_runbook", dashboard_state)
        self.assertIn("model_dependency_runbook", public_status)
        self.assertEqual(
            dashboard_state["model_dependency_runbook"]["missing_count"],
            dependency_runbook["missing_count"],
        )
        self.assertIn('href="/api/model/dependency-runbook"', developer_html)
        self.assertNotIn('href="/api/model/dependency-runbook"', model_html)
        self.assertEqual(claim_guard["scope"], "model_claim_guard")
        self.assertEqual(claim_guard["normal_operator_page"], "/model")
        self.assertEqual(claim_guard["raw_json_link_visible_only_on"], "/developer")
        self.assertFalse(claim_guard["claim_allowed"])
        self.assertEqual(claim_guard["claim_state_ko"], "완료 주장 차단")
        self.assertIn("metadata fallback 이벤트는 계속 사용할 수 있지만", claim_guard["operator_message_ko"])
        self.assertIn("model_claim_guard", dashboard_state)
        self.assertEqual(dashboard_state["model_claim_guard"]["blocking_count"], claim_guard["blocking_count"])
        self.assertIn("YOLO 완료 주장 가드", model_html)
        self.assertIn("완료 주장 전 필요 증거", model_html)
        self.assertNotIn('href="/api/model/claim-guard"', model_html)
        self.assertIn('href="/api/model/claim-guard"', developer_html)
        self.assertEqual(claim_audit["scope"], "model_claim_audit")
        self.assertEqual(claim_audit["normal_operator_page"], "/model")
        self.assertEqual(claim_audit["raw_json_link_visible_only_on"], "/developer")
        self.assertFalse(claim_audit["claim_allowed"])
        self.assertEqual(claim_audit["claim_state_ko"], "완료 주장 차단 유지")
        self.assertIn("fallback 이벤트는 사용할 수 있지만", claim_audit["operator_audit_line_ko"])
        self.assertIn("real_model_inference_active", claim_audit["blocking_keys"])
        self.assertIn("camera_quality_gate_passed", claim_audit["blocking_keys"])
        self.assertEqual(claim_audit["required_pages"], ["/model", "/cctv-live", "/developer"])
        self.assertFalse(claim_audit["privacy"]["contains_model_absolute_path"])
        self.assertFalse(claim_audit["privacy"]["contains_frame_pixels"])
        self.assertFalse(claim_audit["privacy"]["contains_auth_hashes"])
        self.assertNotIn('href="/api/model/claim-audit"', model_html)
        self.assertIn('href="/api/model/claim-audit"', developer_html)
        self.assertEqual(field_acceptance["scope"], "model_field_acceptance_checklist")
        self.assertEqual(field_acceptance["normal_operator_page"], "/model")
        self.assertEqual(field_acceptance["raw_json_link_visible_only_on"], "/developer")
        self.assertFalse(field_acceptance["completion_claim_allowed"])
        self.assertGreaterEqual(field_acceptance["blocking_count"], 1)
        self.assertEqual(
            [row["key"] for row in field_acceptance["rows"]],
            ["fallback_pipeline", "model_configuration", "cpu_dependencies", "real_inference", "camera_quality_gate"],
        )
        self.assertFalse(field_acceptance["privacy"]["contains_model_absolute_path"])
        self.assertFalse(field_acceptance["privacy"]["contains_frame_pixels"])
        self.assertIn("YOLO 현장 인수 체크리스트", model_html)
        self.assertIn("<td><code>camera_quality_gate</code></td>", model_html)
        self.assertIn("렌더링된 /cctv-live에서 display FPS", model_html)
        self.assertIn("model_field_acceptance_checklist", dashboard_state)
        self.assertEqual(dashboard_state["model_field_acceptance_checklist"]["blocking_count"], field_acceptance["blocking_count"])
        self.assertIn('href="/api/model/field-acceptance-checklist"', developer_html)
        self.assertNotIn('href="/api/model/field-acceptance-checklist"', model_html)
        yolo_step_groups = dashboard_state["yolo_assignment_status"]["operator_step_groups"]
        groups_by_key = {group["key"]: group for group in yolo_step_groups}
        self.assertEqual([group["key"] for group in yolo_step_groups], ["safety_baseline", "local_model_preparation", "activation_proof"])
        self.assertTrue(groups_by_key["safety_baseline"]["done"])
        self.assertFalse(groups_by_key["local_model_preparation"]["done"])
        self.assertFalse(groups_by_key["activation_proof"]["done"])
        self.assertEqual(groups_by_key["activation_proof"]["route"], "/cctv-live")
        self.assertIn('href="/api/model/operator-action-plan"', developer_html)
        self.assertIn('href="/api/model/preflight-runbook"', developer_html)
        self.assertIn('href="/api/model/local-preflight"', developer_html)
        self.assertIn('href="/api/model/operator-step-groups"', developer_html)
        self.assertIn('href="/api/model/safe-start-checklist"', developer_html)
        self.assertNotIn('href="/api/model/operator-action-plan"', model_html)
        self.assertNotIn('href="/api/model/preflight-runbook"', model_html)
        self.assertNotIn('href="/api/model/local-preflight"', model_html)
        self.assertNotIn('href="/api/model/operator-step-groups"', model_html)
        self.assertNotIn('href="/api/model/safe-start-checklist"', model_html)
        self.assertEqual(local_preflight["scope"], "model_local_preflight_packet")
        self.assertEqual(local_preflight["normal_operator_page"], "/model")
        self.assertEqual(local_preflight["raw_json_link_visible_only_on"], "/developer")
        self.assertFalse(local_preflight["model_path_value_exposed"])
        self.assertEqual(local_preflight["template_env_keys"], ["ABC_DETECTOR_MODEL_PATH", "ABC_YOLO11_MODEL"])
        self.assertFalse(local_preflight["real_model_inference_active"])
        self.assertFalse(local_preflight["camera_gate_passed"])
        self.assertFalse(local_preflight["completion_claim_allowed"])
        self.assertIn("python3 -m unittest discover -s tests -v", local_preflight["copy_safe_commands"])
        self.assertEqual(
            [step["key"] for step in local_preflight["command_steps"]],
            ["syntax_check", "unit_tests", "model_public_state", "local_preflight"],
        )
        self.assertTrue(all(step["safe_before_model_file"] for step in local_preflight["command_steps"]))
        self.assertIn("모델 다운로드/유료 GPU 생성/비밀 출력은 포함하지 않습니다", local_preflight["command_policy_ko"])
        self.assertEqual(
            dashboard_state["model_local_preflight_packet"]["command_steps"],
            local_preflight["command_steps"],
        )
        self.assertFalse(local_preflight["privacy"]["contains_model_absolute_path"])
        self.assertFalse(local_preflight["privacy"]["contains_secret_values"])
        self.assertEqual([row["key"] for row in local_preflight["rows"]], ["env_key", "model_file", "cpu_dependencies", "fallback_pipeline", "real_inference", "camera_quality_gate"])
        self.assertEqual(environment_safety["scope"], "model_environment_safety_check")
        self.assertEqual(environment_safety["normal_operator_page"], "/model")
        self.assertEqual(environment_safety["raw_json_link_visible_only_on"], "/developer")
        self.assertFalse(environment_safety["model_path_value_exposed"])
        self.assertFalse(environment_safety["env_value_exposed"])
        self.assertTrue(environment_safety["fallback_event_generation_active"])
        self.assertFalse(environment_safety["real_model_inference_active"])
        self.assertFalse(environment_safety["camera_gate_passed"])
        self.assertFalse(environment_safety["completion_claim_allowed"])
        self.assertIn("유료 GPU", environment_safety["policy_ko"])
        self.assertEqual(
            [item["key"] for item in environment_safety["env_keys"]],
            [
                "ABC_DETECTOR_MODEL_PATH",
                "ABC_YOLO11_MODEL",
                "ABC_DETECTOR_DEVICE",
                "ABC_DETECTOR_FPS",
                "ABC_DETECTOR_CONFIDENCE_THRESHOLD",
            ],
        )
        self.assertTrue(all(item["value_exposed"] is False for item in environment_safety["env_keys"]))
        blocked_by_key = {item["key"]: item for item in environment_safety["blocked_actions"]}
        self.assertTrue(blocked_by_key["auto_download_large_weights"]["blocked"])
        self.assertTrue(blocked_by_key["paid_gpu_or_cloud_creation"]["blocked"])
        self.assertTrue(blocked_by_key["secret_or_path_value_printing"]["blocked"])
        self.assertTrue(blocked_by_key["real_inference_completion_claim"]["blocked"])
        self.assertFalse(environment_safety["privacy"]["contains_model_absolute_path"])
        self.assertFalse(environment_safety["privacy"]["contains_env_values"])
        self.assertIn("model_environment_safety_check", dashboard_state)
        self.assertIn("model_environment_safety_check", public_status)
        self.assertEqual(
            dashboard_state["model_environment_safety_check"]["blocked_action_count"],
            environment_safety["blocked_action_count"],
        )
        self.assertIn("모델 환경 안전 점검", model_html)
        self.assertIn("<th>env 키</th><th>상태</th><th>용도</th><th>값 노출</th>", model_html)
        self.assertIn("<td><code>ABC_DETECTOR_MODEL_PATH</code></td>", model_html)
        self.assertIn("대형 모델 자동 다운로드", model_html)
        self.assertIn("비밀값/절대경로 출력", model_html)
        self.assertIn('href="/api/model/environment-safety-check"', developer_html)
        self.assertNotIn('href="/api/model/environment-safety-check"', model_html)
        self.assertIn("yolo_assignment", model_status)
        self.assertTrue(model_status["yolo_assignment"]["camera_gate_honest"])
        self.assertFalse(model_status["yolo_assignment"]["real_inference_claim_allowed"])
        self.assertEqual(
            dashboard_state["detector"]["yolo_assignment"]["real_inference_claim_allowed"],
            model_status["yolo_assignment"]["real_inference_claim_allowed"],
        )
        self.assertFalse(model_status["real_model_inference_active"])
        self.assertFalse(model_status["real_inference_active"])
        self.assertFalse(model_status["camera_gate_passed"])
        self.assertFalse(model_status["model_operator_gate"]["real_inference_claim_allowed"])
        self.assertFalse(model_status["model_operator_gate"]["camera_quality_gate_passed"])
        self.assertIn("display_fps", model_status["model_operator_gate"]["camera_quality_required_metrics"])
        self.assertEqual(fallback_audit["scope"], "model_fallback_audit")
        self.assertTrue(fallback_audit["ok"])
        self.assertEqual(fallback_audit["mode"], "deterministic_metadata_policy_audit_no_event_write")
        self.assertEqual(fallback_audit["normal_operator_page"], "/model")
        self.assertEqual(fallback_audit["raw_json_link_visible_only_on"], "/developer")
        audit_by_key = {row["key"]: row for row in fallback_audit["rows"]}
        self.assertEqual(set(audit_by_key), {"road_hazard_candidate", "outside_road_roi", "camera_unavailable"})
        self.assertTrue(audit_by_key["road_hazard_candidate"]["event_candidate"])
        self.assertFalse(audit_by_key["outside_road_roi"]["event_candidate"])
        self.assertEqual(audit_by_key["outside_road_roi"]["policy_status"], "filtered_outside_roi")
        self.assertTrue(audit_by_key["camera_unavailable"]["event_candidate"])
        self.assertFalse(fallback_audit["policy"]["creates_event_rows"])
        self.assertTrue(fallback_audit["policy"]["covers_roi_filter"])
        self.assertFalse(fallback_audit["privacy"]["contains_frame_pixels"])
        self.assertFalse(fallback_audit["privacy"]["contains_model_absolute_path"])
        self.assertIn("model_fallback_audit", dashboard_state)
        self.assertIn("model_fallback_audit", public_status)
        self.assertTrue(dashboard_state["model_fallback_audit"]["ok"])
        self.assertIn("fallback 이벤트 감사", model_html)
        self.assertIn("도로 ROI 밖 후보", model_html)
        self.assertIn("filtered_outside_roi", model_html)
        self.assertIn('href="/api/model/fallback-audit"', developer_html)
        self.assertNotIn('href="/api/model/fallback-audit"', model_html)

    def test_detect_metadata_contract_is_developer_only_and_privacy_safe(self):
        contract = self.get_json("/api/detect-metadata/contract")["contract"]
        developer_html = self.html("/developer")
        model_html = self.html("/model")
        dashboard_html = self.html("/dashboard")
        raw = json.dumps(contract, ensure_ascii=False)

        self.assertEqual(contract["scope"], "detect_metadata_contract")
        self.assertEqual(contract["endpoint"], "/api/detect-metadata")
        self.assertEqual(contract["method"], "POST")
        self.assertEqual(contract["normal_operator_page"], "/model")
        self.assertEqual(contract["raw_json_link_visible_only_on"], "/developer")
        self.assertTrue(contract["ready_for_metadata_event"])
        self.assertTrue(contract["fallback_detector_active"])
        self.assertFalse(contract["real_model_inference_active"])
        self.assertFalse(contract["camera_gate_passed"])
        self.assertEqual(contract["required_top_level_fields"], ["camera_id", "metadata"])
        self.assertEqual(
            contract["required_metadata_fields"],
            ["camera_available", "motion_score", "obstruction_score"],
        )
        self.assertIn("bbox_normalized", contract["optional_metadata_fields"])
        self.assertEqual(contract["accepted_bbox_formats"]["bbox"], "normalized_xywh")
        self.assertTrue(contract["dry_run_supported"])
        self.assertEqual(contract["dry_run_query"], "/api/detect-metadata?dry_run=1")
        self.assertEqual(contract["example_payload"]["status"], "new")
        self.assertIn("roi_filter_enabled_when_camera_settings_roi_exists", contract["event_policy"])
        self.assertFalse(contract["privacy"]["contains_frame_pixels"])
        self.assertFalse(contract["privacy"]["contains_private_paths"])
        self.assertFalse(contract["privacy"]["contains_stream_urls"])
        self.assertFalse(contract["privacy"]["contains_auth_hashes"])
        self.assertIn('href="/api/detect-metadata/contract"', developer_html)
        self.assertNotIn('href="/api/detect-metadata/contract"', model_html)
        self.assertNotIn('href="/api/detect-metadata/contract"', dashboard_html)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)
        self.assertNotIn('"stream_url"', raw)
        self.assertNotIn("http://", raw)
        self.assertNotIn("/home/jjy_laptop", raw)

    def test_model_fallback_decision_matrix_is_visible_without_raw_link_on_operator_page(self):
        model_status = self.get_json("/api/model/status")["detector"]
        operator_gate = self.get_json("/api/model/operator-gate")["gate"]
        fallback_contract = self.get_json("/api/model/fallback-contract")["contract"]
        ingestion_checklist = self.get_json("/api/model/fallback-ingestion-checklist")["checklist"]
        matrix = self.get_json("/api/model/fallback-decision-matrix")["matrix"]
        trace = self.get_json("/api/model/fallback-decision-trace")["trace"]
        privacy_check = self.get_json("/api/model/privacy-self-check")["self_check"]
        dashboard_state = self.get_json("/api/dashboard-state")
        public_status = self.get_json("/api/status")
        model_html = self.html("/model")
        developer_html = self.html("/developer")
        rows_by_key = {row["key"]: row for row in matrix["rows"]}
        trace_by_key = {row["key"]: row for row in trace["rows"]}
        raw = json.dumps(matrix, ensure_ascii=False)
        trace_raw = json.dumps(trace, ensure_ascii=False)

        self.assertEqual(matrix["scope"], "model_fallback_decision_matrix")
        self.assertEqual(matrix["mode"], "dry_run_no_db_write")
        self.assertEqual(matrix["normal_operator_page"], "/model")
        self.assertEqual(matrix["raw_json_link_visible_only_on"], "/developer")
        self.assertFalse(matrix["privacy"]["db_write_performed"])
        self.assertIn("high_obstruction_on_road", rows_by_key)
        self.assertIn("low_score_normal_motion", rows_by_key)
        self.assertIn("camera_unavailable_signal", rows_by_key)
        self.assertTrue(rows_by_key["high_obstruction_on_road"]["detector_should_emit"])
        self.assertFalse(rows_by_key["low_score_normal_motion"]["detector_should_emit"])
        self.assertEqual(rows_by_key["camera_unavailable_signal"]["detected_label"], "camera_unavailable")
        self.assertIn("model_fallback_decision_matrix", dashboard_state)
        self.assertIn("model_fallback_decision_matrix", public_status)
        self.assertEqual(dashboard_state["model_fallback_decision_matrix"]["case_count"], matrix["case_count"])
        self.assertEqual(trace["scope"], "model_fallback_decision_trace")
        self.assertEqual(trace["mode"], "dry_run_no_db_write")
        self.assertEqual(trace["normal_operator_page"], "/model")
        self.assertEqual(trace["raw_json_link_visible_only_on"], "/developer")
        self.assertFalse(trace["privacy"]["db_write_performed"])
        self.assertEqual(set(trace_by_key), {"high_road_obstruction", "low_score_motion", "roi_outside_candidate"})
        self.assertTrue(trace_by_key["high_road_obstruction"]["would_create_event"])
        self.assertFalse(trace_by_key["low_score_motion"]["would_create_event"])
        self.assertFalse(trace_by_key["roi_outside_candidate"]["would_create_event"])
        self.assertEqual(trace_by_key["roi_outside_candidate"]["policy_status"], "filtered_outside_roi")
        self.assertEqual(
            [step["key"] for step in trace_by_key["high_road_obstruction"]["steps"]],
            ["metadata_received", "fallback_detector", "roi_cooldown_policy", "db_write_boundary"],
        )
        self.assertIn("model_fallback_decision_trace", dashboard_state)
        self.assertIn("model_fallback_decision_trace", public_status)
        self.assertEqual(dashboard_state["model_fallback_decision_trace"]["trace_count"], trace["trace_count"])
        self.assertEqual(public_status["model_fallback_decision_trace"]["blocked_count"], trace["blocked_count"])
        self.assertIn("fallback 판단표", model_html)
        self.assertIn("fallback 단계별 결정 trace", model_html)
        self.assertIn("도로 위 장애물 후보", model_html)
        self.assertIn("도로 장애물 후보", model_html)
        self.assertIn("낮은 점수 움직임", model_html)
        self.assertIn("ROI 밖 후보", model_html)
        self.assertIn("모델 공개 payload 안전 점검", model_html)
        self.assertNotIn('href="/api/model/fallback-decision-matrix"', model_html)
        self.assertNotIn('href="/api/model/fallback-decision-trace"', model_html)
        self.assertIn('href="/api/model/fallback-decision-matrix"', developer_html)
        self.assertIn('href="/api/model/fallback-decision-trace"', developer_html)
        self.assertEqual(privacy_check["scope"], "model_privacy_self_check")
        self.assertTrue(privacy_check["ok"])
        self.assertEqual(privacy_check["normal_operator_page"], "/model")
        self.assertEqual(privacy_check["raw_json_link_visible_only_on"], "/developer")
        self.assertGreaterEqual(privacy_check["checked_count"], 8)
        self.assertFalse(privacy_check["failed_categories"])
        self.assertIn("model_privacy_self_check", dashboard_state)
        self.assertIn("model_privacy_self_check", public_status)
        self.assertEqual(dashboard_state["model_privacy_self_check"]["ok"], privacy_check["ok"])
        self.assertEqual(public_status["model_privacy_self_check"]["scope"], "model_privacy_self_check")
        self.assertNotIn('href="/api/model/privacy-self-check"', model_html)
        self.assertIn('href="/api/model/privacy-self-check"', developer_html)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("stream_url", raw)
        self.assertNotIn("token_hash", trace_raw)
        self.assertNotIn("password_hash", trace_raw)
        self.assertNotIn("stream_url", trace_raw)
        self.assertNotIn("/home/ubuntu", trace_raw)
        self.assertIn("camera_quality_gate", dashboard_state)
        self.assertEqual(dashboard_state["camera_quality_gate"]["scope"], "camera_quality_gate_evidence")
        self.assertFalse(dashboard_state["camera_quality_gate"]["gate_passed"])
        self.assertFalse(dashboard_state["camera_quality_gate"]["browser_display_verified"])
        self.assertTrue(dashboard_state["camera_quality_gate"]["policy"]["requires_rendered_cctv_live_screen"])
        self.assertIn("current_metrics", dashboard_state["camera_quality_gate"])
        self.assertEqual(operator_gate["camera_quality_gate_evidence"]["scope"], "camera_quality_gate_evidence")
        self.assertFalse(operator_gate["camera_quality_gate_evidence"]["gate_passed"])
        self.assertIn("max_latency_ms", operator_gate["camera_quality_gate_evidence"]["required_metrics"])
        checklist = {item["key"]: item for item in model_status["operator_gate_checklist"]}
        self.assertEqual(checklist["dependency_ready"]["ok"], model_status["dependency_status"]["all_present"])
        self.assertEqual(
            checklist["dependency_ready"]["state_ko"],
            "준비됨" if model_status["dependency_status"]["all_present"] else "누락",
        )
        self.assertEqual(checklist["real_inference_active"]["state_ko"], "비활성")
        self.assertEqual(checklist["camera_quality_gate"]["state_ko"], "미통과")
        self.assertEqual(dashboard_state["detector"]["public_state"], model_status["public_state"])
        self.assertEqual(dashboard_state["detector"]["operator_one_line_ko"], model_status["operator_one_line_ko"])
        self.assertEqual(dashboard_state["detector"]["configuration"]["operator_config_status_ko"], "모델 경로 env 미설정")
        self.assertEqual(public_status["detector"]["operator_next_step_ko"], model_status["operator_next_step_ko"])
        self.assertEqual(fallback_contract["scope"], "model_fallback_event_contract")
        self.assertEqual(fallback_contract["endpoint"], "/api/detect-metadata")
        self.assertTrue(fallback_contract["fallback_active"])
        self.assertFalse(fallback_contract["completion_claim_allowed"])
        self.assertFalse(fallback_contract["request_contract"]["frame_pixels_required"])
        self.assertFalse(fallback_contract["request_contract"]["local_file_references_allowed"])
        self.assertFalse(fallback_contract["request_contract"]["model_path_required"])
        self.assertIn("metadata", fallback_contract["request_contract"]["required_fields"])
        self.assertEqual(dashboard_state["model_fallback_contract"]["contract_version"], "metadata-fallback-event-v1")
        self.assertIn("metadata-fallback-event-v1", model_html)
        self.assertNotIn('href="/api/model/fallback-contract"', model_html)
        self.assertIn('href="/api/model/fallback-contract"', developer_html)
        self.assertEqual(ingestion_checklist["scope"], "model_fallback_ingestion_checklist")
        self.assertEqual(ingestion_checklist["normal_operator_page"], "/model")
        self.assertEqual(ingestion_checklist["raw_json_link_visible_only_on"], "/developer")
        self.assertEqual(ingestion_checklist["endpoint"], "/api/detect-metadata")
        self.assertEqual(ingestion_checklist["required_fields"], ["camera_id", "metadata"])
        self.assertEqual(
            ingestion_checklist["required_metadata_fields"],
            ["camera_available", "motion_score", "obstruction_score"],
        )
        self.assertIn("bbox", ingestion_checklist["recommended_metadata_fields"])
        self.assertFalse(ingestion_checklist["completion_claim_allowed"])
        self.assertTrue(ingestion_checklist["privacy"]["metadata_only"])
        self.assertFalse(ingestion_checklist["privacy"]["contains_frame_pixels"])
        self.assertFalse(ingestion_checklist["privacy"]["contains_model_absolute_path"])
        checklist_by_key = {item["key"]: item for item in ingestion_checklist["checks"]}
        self.assertIn("camera_id_present", checklist_by_key)
        self.assertIn("metadata_object_present", checklist_by_key)
        self.assertIn("privacy_blocklist", checklist_by_key)
        self.assertIn("비공개 필드 제외", model_html)
        self.assertIn("fallback metadata 수신 체크리스트", model_html)
        self.assertIn("필수 metadata", model_html)
        self.assertIn("camera_available, motion_score, obstruction_score", model_html)
        self.assertIn("model_fallback_ingestion_checklist", dashboard_state)
        self.assertIn("model_fallback_ingestion_checklist", public_status)
        self.assertEqual(
            dashboard_state["model_fallback_ingestion_checklist"]["required_fields"],
            ingestion_checklist["required_fields"],
        )
        self.assertIn('href="/api/model/fallback-ingestion-checklist"', developer_html)
        self.assertNotIn('href="/api/model/fallback-ingestion-checklist"', model_html)
        self.assertIn('href="/api/model/public-state-guide"', developer_html)
        self.assertNotIn('href="/api/model/public-state-guide"', model_html)
        self.assertNotIn("ABC_DETECTOR_MODEL_PATH=", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)

    def test_model_safe_config_template_is_placeholder_only_and_developer_raw_only(self):
        template = self.get_json("/api/model/safe-config-template")["template"]
        model_html = self.html("/model")
        developer_html = self.html("/developer")
        dashboard_html = self.html("/dashboard")
        raw = json.dumps(template, ensure_ascii=False)

        self.assertEqual(template["scope"], "model_safe_config_template")
        self.assertEqual(template["normal_operator_page"], "/model")
        self.assertEqual(template["raw_json_link_visible_only_on"], "/developer")
        self.assertFalse(template["model_path_value_exposed"])
        self.assertEqual(template["recommended_key"], "ABC_DETECTOR_MODEL_PATH")
        self.assertIn("ABC_YOLO11_MODEL", template["template_env_keys"])
        self.assertIn("export ABC_DETECTOR_MODEL_PATH=/path/to/local/yolo11.pt", template["copy_safe_examples"])
        self.assertIn("YOLO 로컬 설정 템플릿", model_html)
        self.assertIn("export ABC_DETECTOR_MODEL_PATH=/path/to/local/yolo11.pt", model_html)
        self.assertIn("유료 GPU/클라우드 생성 없이 로컬 파일만 지정", model_html)
        self.assertIn('href="/api/model/safe-config-template"', developer_html)
        self.assertNotIn('href="/api/model/safe-config-template"', model_html)
        self.assertNotIn('href="/api/model/safe-config-template"', dashboard_html)
        self.assertNotIn("/home/", raw)
        self.assertNotIn("local_storage", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)

    def test_model_frame_processing_policy_is_visible_without_pixel_or_path_leak(self):
        policy = self.get_json("/api/model/frame-processing-policy")["policy"]
        dashboard_state = self.get_json("/api/dashboard-state")
        public_status = self.get_json("/api/status")
        model_html = self.html("/model")
        developer_html = self.html("/developer")
        dashboard_html = self.html("/dashboard")
        raw = json.dumps(
            {
                "policy": policy,
                "dashboard_policy": dashboard_state["model_frame_processing_policy"],
                "public_status_policy": public_status["model_frame_processing_policy"],
            },
            ensure_ascii=False,
        )

        self.assertEqual(policy["scope"], "model_frame_processing_policy")
        self.assertEqual(policy["normal_operator_page"], "/model")
        self.assertEqual(policy["raw_json_link_visible_only_on"], "/developer")
        self.assertFalse(policy["frame_pixels_returned_by_api"])
        self.assertFalse(policy["frame_references_returned_by_api"])
        self.assertFalse(policy["frame_storage_required_for_detection"])
        self.assertTrue(policy["metadata_event_generation_active"])
        self.assertIn("stream_reference", policy["blocked_public_fields"])
        self.assertIn("model_path_value", policy["blocked_public_fields"])
        self.assertEqual(dashboard_state["model_frame_processing_policy"]["scope"], policy["scope"])
        self.assertEqual(public_status["model_frame_processing_policy"]["scope"], policy["scope"])
        self.assertIn("프레임 처리/저장 정책", model_html)
        self.assertIn("metadata 기반 이벤트 처리 상태", model_html)
        self.assertIn('href="/api/model/frame-processing-policy"', developer_html)
        self.assertNotIn('href="/api/model/frame-processing-policy"', model_html)
        self.assertNotIn('href="/api/model/frame-processing-policy"', dashboard_html)
        self.assertNotIn("/home/", raw)
        self.assertNotIn("local_storage", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)

    def test_model_operator_brief_is_visible_on_overview_and_work_status_only_raw_on_developer(self):
        brief = self.get_json("/api/model/operator-brief")["brief"]
        current_step = self.get_json("/api/model/current-operator-step")["step"]
        dashboard_state = self.get_json("/api/dashboard-state")
        public_status = self.get_json("/api/status")
        dashboard_html = self.html("/dashboard")
        work_status_html = self.html("/work-status")
        developer_html = self.html("/developer")
        model_html = self.html("/model")
        raw = json.dumps(
            {
                "brief": brief,
                "current_step": current_step,
                "dashboard_state": dashboard_state["model_operator_brief"],
                "dashboard_step": dashboard_state["model_current_operator_step"],
                "public_status": public_status["model_operator_brief"],
                "public_step": public_status["model_current_operator_step"],
            },
            ensure_ascii=False,
        )

        self.assertEqual(brief["scope"], "model_operator_brief")
        self.assertEqual(brief["raw_json_link_visible_only_on"], "/developer")
        self.assertIn("/dashboard", brief["normal_operator_pages"])
        self.assertIn("/work-status", brief["normal_operator_pages"])
        self.assertIn(brief["model_public_state"], {"not_configured", "model_missing", "real_inference_disabled"})
        self.assertTrue(brief["fallback_detector_active"])
        self.assertFalse(brief["real_inference_active"])
        self.assertFalse(brief["camera_gate_passed"])
        self.assertFalse(brief["completion_claim_allowed"])
        self.assertEqual(brief["blocking_gate"]["key"], "model_path")
        self.assertEqual(brief["blocked_completion_reason_ko"], "모델 경로 설정 미통과")
        self.assertIn("실제 YOLO 추론", [row["label_ko"] for row in brief["gate_rows"]])
        self.assertEqual(dashboard_state["model_operator_brief"]["blocked_completion_reason_ko"], brief["blocked_completion_reason_ko"])
        self.assertEqual(brief["completion_claim_ko"], "실제 YOLO/카메라 게이트 완료로 주장하지 않음")
        self.assertEqual(dashboard_state["model_operator_brief"]["completion_claim_allowed"], brief["completion_claim_allowed"])
        self.assertEqual(public_status["model_operator_brief"]["model_public_state"], brief["model_public_state"])
        self.assertEqual(public_status["model_operator_brief"]["blocked_completion_reason_ko"], brief["blocked_completion_reason_ko"])
        self.assertEqual(current_step["scope"], "model_current_operator_step")
        self.assertEqual(current_step["raw_json_link_visible_only_on"], "/developer")
        self.assertEqual(current_step["normal_operator_page"], "/model")
        self.assertEqual(current_step["current_key"], "model_path")
        self.assertEqual(current_step["label_ko"], "모델 경로 설정")
        self.assertEqual(current_step["state_ko"], "현재 조치")
        self.assertEqual(current_step["route"], "/model")
        self.assertTrue(current_step["fallback_detector_active"])
        self.assertFalse(current_step["real_inference_active"])
        self.assertFalse(current_step["camera_gate_passed"])
        self.assertFalse(current_step["completion_claim_allowed"])
        self.assertIn("완료로 주장하지 않습니다", current_step["honesty_guard_ko"])
        self.assertEqual(dashboard_state["model_current_operator_step"]["current_key"], current_step["current_key"])
        self.assertEqual(public_status["model_current_operator_step"]["operator_summary_ko"], current_step["operator_summary_ko"])

        for body in (dashboard_html, work_status_html):
            self.assertIn("YOLO/카메라 게이트", body)
            self.assertIn("완료 주장", body)
            self.assertIn("완료 차단 사유", body)
            self.assertIn("모델 경로 설정 미통과", body)
            self.assertIn("실제 YOLO/카메라 게이트 완료로 주장하지 않음", body)
            self.assertIn("fallback detector", body)
            self.assertNotIn('href="/api/model/operator-brief"', body)

        self.assertIn('href="/api/model/operator-brief"', developer_html)
        self.assertIn('href="/api/model/current-operator-step"', developer_html)
        self.assertIn("YOLO/카메라 게이트 raw 확인", developer_html)
        self.assertIn("현재 운영자 모델 조치", model_html)
        self.assertIn("모델 경로 설정", model_html)
        self.assertNotIn('href="/api/model/operator-brief"', model_html)
        self.assertNotIn('href="/api/model/current-operator-step"', model_html)
        self.assertNotIn("ABC_DETECTOR_MODEL_PATH=", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)

    def test_landing_shows_local_wifi_entry_points_without_raw_api_buttons(self):
        landing = self.html("/")

        self.assertIn("접속 주소", landing)
        self.assertIn("9620은 제품 관리자 화면이고 9520은 작업 현황 화면입니다.", landing)
        self.assertIn('<a href="http://127.0.0.1:9620/">http://127.0.0.1:9620/</a>', landing)
        self.assertIn('<a href="http://32.192.196.129:9620/">http://32.192.196.129:9620/</a>', landing)
        self.assertIn('<a href="http://127.0.0.1:9520/">http://127.0.0.1:9520/</a>', landing)
        self.assertIn('<a href="http://32.192.196.129:9520/">http://32.192.196.129:9520/</a>', landing)
        self.assertIn("<code>http://127.0.0.1:9620/api/health</code>", landing)
        self.assertIn("<code>http://32.192.196.129:9620/api/health</code>", landing)
        self.assertNotIn('href="/api/health"', landing)
        self.assertNotIn('href="/api/dashboard-state"', landing)
        self.assertNotIn("API raw JSON 링크", landing)

    def test_priority_zero_acceptance_endpoint_matches_visible_admin_surfaces(self):
        acceptance = self.get_json("/api/admin-priority-zero-acceptance")
        landing = self.html("/")
        overview = self.html("/dashboard")
        developer = self.html("/developer")
        db_guide = self.html("/db-guide")
        work_status = self.html("/work-status")
        raw = json.dumps(acceptance, ensure_ascii=False)

        self.assertTrue(acceptance["ok"])
        by_item = {check["item"]: check for check in acceptance["checks"]}
        self.assertTrue(by_item["첫 화면 로그인/회원가입"]["ok"])
        self.assertTrue(by_item["관리자 기능 별도 페이지"]["ok"])
        self.assertTrue(by_item["고급/API raw JSON 격리"]["ok"])
        self.assertTrue(by_item["DB 확인 안내"]["ok"])
        self.assertTrue(by_item["작업 현황 분리"]["ok"])
        self.assertEqual(acceptance["visible_raw_link_page"], "/developer")
        self.assertFalse(acceptance["normal_operator_pages_render_this_link"])

        self.assertIn("로그인 / 회원가입", landing)
        self.assertIn("로컬 mock 로그인", landing)
        self.assertIn("로컬 mock 회원가입", landing)
        self.assertNotIn("카메라 수/온라인", landing)
        self.assertIn("카메라 수/온라인", overview)
        self.assertIn('href="/api/dashboard-state"', developer)
        self.assertNotIn('href="/api/dashboard-state"', overview)
        self.assertIn("sqlite3 -readonly local_storage/abc_road_cctv.db", db_guide)
        self.assertNotIn("sqlite3 -readonly local_storage/abc_road_cctv.db", overview)
        self.assertIn("dashboardworker와 qaworker는 별도 성과가 없어 보이는 상태라도 통합 작업에 포함/자동 검증 단계에 포함될 수 있습니다.", work_status)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("stream_url", raw)

    def test_admin_page_split_evidence_is_visible_and_raw_contract_is_developer_only(self):
        evidence = self.get_json("/api/admin-page-split-evidence")
        landing = self.html("/")
        overview = self.html("/dashboard")
        developer = self.html("/developer")
        cameras = self.html("/cameras")
        raw = json.dumps(evidence, ensure_ascii=False)
        by_route = {row["route"]: row for row in evidence["routes"]}

        self.assertTrue(evidence["ok"])
        self.assertEqual(evidence["scope"], "admin_page_split_evidence")
        self.assertEqual(evidence["first_screen"]["route"], "/")
        self.assertEqual(evidence["first_screen"]["title_ko"], "로그인/회원가입")
        self.assertFalse(evidence["first_screen"]["full_dashboard_first"])
        self.assertEqual(evidence["first_screen"]["post_login_route"], "/dashboard")
        self.assertIn("/dashboard", evidence["operator_routes"])
        self.assertIn("/cameras", evidence["operator_routes"])
        self.assertIn("/events", evidence["operator_routes"])
        self.assertEqual(evidence["raw_json_links_visible_only_on"], "/developer")
        self.assertEqual(evidence["db_commands_visible_only_on"], "/db-guide")
        self.assertFalse(evidence["normal_operator_pages_show_raw_json_links"])
        self.assertFalse(evidence["normal_operator_pages_show_db_commands"])
        self.assertTrue(by_route["/dashboard"]["normal_operator"])
        self.assertFalse(by_route["/dashboard"]["raw_json_allowed"])
        self.assertTrue(by_route["/developer"]["raw_json_allowed"])
        self.assertTrue(by_route["/db-guide"]["db_commands_allowed"])

        self.assertIn("로그인 / 회원가입", landing)
        self.assertIn("관리자 페이지 분리 증거", overview)
        self.assertIn("<th>route</th><th>한국어 제목</th><th>그룹</th><th>일반 운영</th><th>raw JSON</th><th>DB 명령</th>", overview)
        self.assertIn('<td><a class="button" href="/dashboard">/dashboard</a></td><td>관리자 개요</td><td>operator</td><td>예</td><td>숨김</td><td>숨김</td>', overview)
        self.assertIn('<td><a class="button" href="/developer">/developer</a></td><td>고급/API/테스트</td><td>developer_advanced</td><td>아니오</td><td>고급/API 전용</td><td>숨김</td>', overview)
        self.assertIn('<td><a class="button" href="/db-guide">/db-guide</a></td><td>DB 확인 안내</td><td>manager</td><td>아니오</td><td>숨김</td><td>DB 확인 안내 전용</td>', overview)
        self.assertIn('href="/api/admin-page-split-evidence"', developer)
        self.assertNotIn('href="/api/admin-page-split-evidence"', overview)
        self.assertNotIn('href="/api/admin-page-split-evidence"', cameras)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("session_token", raw)
        self.assertNotIn("stream_url", raw)

    def test_admin_ui_release_status_is_developer_only_and_summarizes_priority_zero(self):
        release = self.get_json("/api/admin-ui-release-status")
        developer = self.html("/developer")
        overview = self.html("/dashboard")
        landing = self.html("/")
        raw = json.dumps(release, ensure_ascii=False)

        self.assertTrue(release["ok"])
        self.assertEqual(release["scope"], "admin_ui_release_status")
        self.assertEqual(release["release_gate"], "priority_zero_multi_page_admin_ui")
        self.assertEqual(release["first_screen"]["route"], "/")
        self.assertEqual(release["first_screen"]["title"], "로그인/회원가입")
        self.assertEqual(release["first_screen"]["post_login_route"], "/dashboard")
        self.assertIn("/developer", release["required_visible_routes"])
        self.assertIn("/db-guide", release["required_visible_routes"])
        self.assertIn("/work-status", release["required_visible_routes"])
        self.assertIn("카메라 수/온라인", release["overview_labels"])
        self.assertIn("이벤트 수/신규/미해결", release["overview_labels"])
        self.assertEqual(release["raw_json_link_visible_only_on"], "/developer")
        self.assertEqual(release["db_commands_visible_only_on"], "/db-guide")
        self.assertFalse(release["policy"]["normal_operator_pages_show_raw_json_links"])
        self.assertEqual(release["policy"]["dashboardworker_qaworker_wording"], "통합 작업에 포함/자동 검증")
        by_key = {check["key"]: check for check in release["release_checks"]}
        self.assertTrue(by_key["login_signup_first"]["ok"])
        self.assertTrue(by_key["separate_admin_routes"]["ok"])
        self.assertTrue(by_key["raw_api_advanced_only"]["ok"])
        self.assertIn('href="/api/admin-ui-release-status"', developer)
        self.assertNotIn('href="/api/admin-ui-release-status"', overview)
        self.assertNotIn('href="/api/admin-ui-release-status"', landing)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("session_token", raw)

    def test_admin_page_role_cards_are_developer_only_route_boundary(self):
        cards = self.get_json("/api/admin-page-role-cards")
        developer = self.html("/developer")
        overview = self.html("/dashboard")
        cameras = self.html("/cameras")
        db_guide = self.html("/db-guide")
        raw = json.dumps(cards, ensure_ascii=False)
        by_group = {card["group"]: card for card in cards["cards"]}

        self.assertTrue(cards["ok"])
        self.assertEqual(cards["raw_json_link_visible_only_on"], "/developer")
        self.assertEqual(cards["db_commands_visible_only_on"], "/db-guide")
        self.assertIn("/dashboard", by_group["operator"]["routes"])
        self.assertIn("/cameras", by_group["operator"]["routes"])
        self.assertIn("/developer", by_group["developer_advanced"]["routes"])
        self.assertIn("/db-guide", by_group["manager"]["routes"])
        self.assertFalse(by_group["operator"]["raw_json_links_allowed"])
        self.assertFalse(by_group["operator"]["db_read_only_commands_allowed"])
        self.assertTrue(by_group["developer_advanced"]["raw_json_links_allowed"])
        self.assertTrue(by_group["manager"]["db_read_only_commands_allowed"])

        self.assertIn("관리자 역할 카드", developer)
        self.assertIn('href="/api/admin-page-role-cards"', developer)
        self.assertNotIn('href="/api/admin-page-role-cards"', overview)
        self.assertNotIn('href="/api/admin-page-role-cards"', cameras)
        self.assertNotIn('href="/api/admin-page-role-cards"', db_guide)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("stream_url", raw)

    def test_cctv_live_route_and_api_use_real_camera_record_policy(self):
        html = self.html("/cctv-live")
        state = self.get_json("/api/cctv/live-state")

        self.assertIn("CCTV 실시간 영상", html)
        self.assertIn("1920×1080", html)
        self.assertIn("30fps", html)
        self.assertIn("c920-laptop-usb", html)
        self.assertIn("노트북 C920 → 백그라운드 서버 즉시 전송", html)
        self.assertIn("노트북 → GPU 서버 → 분석결과+오버레이+카메라 → 백그라운드 서버", html)
        self.assertEqual(state["camera"]["camera_id"], "c920-laptop-usb")
        self.assertEqual(state["target"], {"width": 1920, "height": 1080, "fps": 30.0})
        self.assertTrue(state["hotplug_policy"]["server_ensures_record_on_start"])
        self.assertTrue(state["data_policy"]["db_uses_real_records_only"])
        raw = json.dumps(state, ensure_ascii=False)
        self.assertNotIn('"stream_url"', raw)
        self.assertNotIn('"private_path"', raw)

    def test_cctv_register_dashboard_supports_db_registration_map_search_and_sender_doc(self):
        created = self.post_json(
            "/api/cameras",
            {
                "camera_id": "cctv-cheongju-osong-001",
                "name": "청주 오송역 사거리 CCTV",
                "location": "충청북도 청주시 오송역 앞",
                "status": "unknown",
                "heartbeat_interval_seconds": 2,
                "settings": {
                    "width": 1920,
                    "height": 1080,
                    "fps": 30,
                    "region": "충청도",
                    "province": "충청북도",
                    "city": "청주시",
                    "latitude": 36.62,
                    "longitude": 127.327,
                    "camera_model": "HD Pro Webcam C920",
                    "connection_mode": "remote_pc_sender_raw_mjpeg",
                },
            },
        )["camera"]
        html = self.html("/cctv-register?camera_id=cctv-cheongju-osong-001")
        docs = self.html("/docs/CCTV_SENDER_EASY_START.md")

        self.assertEqual(created["settings"]["province"], "충청북도")
        self.assertEqual(created["settings"]["latitude"], 36.62)
        self.assertIn("CCTV 등록·지도 선택", html)
        self.assertIn("DB에 CCTV 등록", html)
        self.assertIn("충청도 지도에서 CCTV 선택", html)
        self.assertIn("CCTV 검색", html)
        self.assertIn("한 화면에 여러 CCTV를 동시에 띄우지 않고", html)
        self.assertIn("/cctv-live?camera_id=cctv-cheongju-osong-001", html)
        self.assertIn("scripts/c920_stream_sender.py", html)
        self.assertIn("/docs/CCTV_SENDER_EASY_START.md", html)
        self.assertIn("현장 PC는 영상 송출만 한다", docs)
        self.assertIn("python scripts/c920_stream_sender.py", docs)
        self.assertIn("1920×1080", docs)

    def test_cctv_live_wireframe_is_operator_first_not_route_documentation(self):
        html = self.html("/cctv-live")

        self.assertIn("CCTV 실시간 관제", html)
        self.assertIn("관제 핵심 상태", html)
        self.assertIn("CCTV 관제 화면", html)
        self.assertIn("관제 조치 패널", html)
        self.assertIn("운영자 즉시 판단", html)
        self.assertIn("처리 버튼", html)
        self.assertIn("미처리 이벤트", html)
        self.assertIn("프레임 끊김 체감 가능", html)
        self.assertIn("cctv-video-shell", html)
        self.assertNotIn("관리자 route 흐름", html)
        self.assertNotIn("현재 route 식별", html)
        self.assertNotIn("페이지 경계 정책", html)
        self.assertNotIn("다중 페이지 분리 상태", html)
        self.assertNotIn("페이지 역할 요약", html)
        self.assertNotIn("페이지별 접근 범위", html)
        self.assertNotIn("로그인/회원가입 먼저 진행합니다", html)

    def test_cctv_live_state_includes_yolo11_overlay_contract_prioritizing_video_quality(self):
        html = self.html("/cctv-live")
        state = self.get_json("/api/cctv/live-state")
        analysis = state["yolo11_analysis"]
        policy = analysis["detector_frame_policy"]

        self.assertIn("YOLO11 객체감지 오버레이", html)
        self.assertIn("yolo11-overlay-canvas", html)
        self.assertIn("drawYolo11Overlay", html)
        self.assertIn("영상 송출 우선", html)
        self.assertEqual(analysis["model_family"], "YOLO11")
        self.assertIn(analysis["state"], {"ready", "waiting_for_model", "dependency_missing", "model_missing", "warming", "running", "error"})
        self.assertTrue(policy["video_stream_priority"])
        self.assertTrue(policy["non_blocking_background_inference"])
        self.assertLessEqual(policy["max_cpu_detection_fps"], 2.0)
        self.assertEqual(policy["overlay_coordinates"], "source_pixel_xyxy_scaled_to_display")
        self.assertEqual(policy["quality_loop_owner"], "background_server_manager")
        self.assertIn("manager_quality_loop", analysis)
        self.assertEqual(analysis["manager_quality_loop"]["goal"], "continuous_overlay_accuracy_improvement")
        self.assertNotIn("image_base64", json.dumps(state, ensure_ascii=False))
        self.assertNotIn("frame_path", json.dumps(state, ensure_ascii=False))

    def test_cctv_sender_control_endpoint_provides_ssh_independent_command(self):
        control = self.get_json("/api/cctv/sender-control")["sender_control"]
        alias = self.get_json("/api/c920/sender-control")["sender_control"]
        raw = json.dumps(control, ensure_ascii=False)

        self.assertEqual(control["action"], "start_sender")
        self.assertEqual(control["command"], "start_camera_loop")
        self.assertEqual(control["required_sender"], "scripts/c920_stream_sender.py")
        self.assertEqual(control["required_ingest_path"], "/api/cctv/mjpeg-upload")
        self.assertEqual(control["sender_args"]["server_host"], "54.87.186.216")
        self.assertFalse(control["control_transport"]["ssh_required"])
        self.assertEqual(control["control_transport"]["http_pull_endpoint"], "/api/cctv/sender-control")
        self.assertIn("server_observed_sender_status", control)
        self.assertEqual(alias["control_transport"], control["control_transport"])
        self.assertNotIn("token", raw.lower())
        self.assertNotIn("password", raw.lower())
        self.assertNotIn("image_base64", raw)

    def test_live_frame_upload_restart_keeps_effective_frame_ids_monotonic(self):
        jpeg_bytes = (
            b"\xff\xd8"
            b"\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
            b"\xff\xc0\x00\x11\x08\x04\x38\x07\x80\x03\x01\x11\x00\x02\x11\x00\x03\x11\x00"
            b"\xff\xd9"
        )
        first = self.post_json(
            "/api/cctv/frame-upload",
            {
                "camera_id": "c920-laptop-usb",
                "file_name": "c920-laptop-usb_live.jpg",
                "image_base64": base64.b64encode(jpeg_bytes).decode("ascii"),
                "source": "c920_frame_uploader_1080p30",
                "frame_count": 100,
            },
        )
        restarted = self.post_json(
            "/api/cctv/frame-upload",
            {
                "camera_id": "c920-laptop-usb",
                "file_name": "c920-laptop-usb_live.jpg",
                "image_base64": base64.b64encode(jpeg_bytes).decode("ascii"),
                "source": "c920_frame_uploader_1080p30",
                "frame_count": 1,
            },
        )
        state = self.get_json("/api/cctv/live-state")

        self.assertEqual(first["frame"]["frame_count"], 100)
        self.assertFalse(restarted["frame"].get("ignored_stale_frame", False))
        self.assertGreater(restarted["frame"]["frame_count"], first["frame"]["frame_count"])
        self.assertEqual(state["latest_capture"]["frame_count"], restarted["frame"]["frame_count"])
        self.assertEqual(state["live_metrics"]["out_of_order_count"], 0)

    def test_cctv_frame_upload_makes_latest_real_frame_visible(self):
        jpeg_bytes = (
            b"\xff\xd8"
            b"\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
            b"\xff\xc0\x00\x11\x08\x04\x38\x07\x80\x03\x01\x11\x00\x02\x11\x00\x03\x11\x00"
            b"\xff\xd9"
        )
        uploaded = self.post_json(
            "/api/cctv/frame-upload",
            {
                "camera_id": "c920-laptop-usb",
                "file_name": "c920-test-live.jpg",
                "image_base64": base64.b64encode(jpeg_bytes).decode("ascii"),
                "captured_at": "2026-06-23T00:40:00+00:00",
            },
        )
        state = self.get_json("/api/cctv/live-state")

        self.assertTrue(uploaded["uploaded"])
        self.assertEqual(uploaded["frame"]["file_name"], "c920-test-live.jpg")
        self.assertEqual(uploaded["frame"]["width"], 1920)
        self.assertEqual(uploaded["frame"]["height"], 1080)
        self.assertEqual(uploaded["frame"]["frame_quality"]["grade_ko"], "목표 화질")
        self.assertEqual(state["latest_capture"]["file_name"], "c920-test-live.jpg")
        self.assertEqual(state["current_frame_quality"]["grade_ko"], "목표 화질")
        self.assertIn("1920×1080", state["current_frame_quality"]["detail_ko"])
        self.assertEqual(state["camera"]["connection"]["status"], "capture_ready")
        self.assertNotIn("image_base64", json.dumps(uploaded, ensure_ascii=False))
        self.assertNotIn("frame_path", json.dumps(uploaded, ensure_ascii=False))

        with request.urlopen(
            f"http://127.0.0.1:{self.port}/api/cctv/latest-frame?file_name=c920-test-live.jpg",
            timeout=5,
        ) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.headers.get_content_type(), "image/jpeg")
            self.assertEqual(resp.read(), jpeg_bytes)

        with request.urlopen(
            f"http://127.0.0.1:{self.port}/api/cctv/stream.mjpg?fps=30",
            timeout=5,
        ) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.headers.get_content_type(), "multipart/x-mixed-replace")
            self.assertIn("boundary=abcroadframe", resp.headers.get("Content-Type", ""))
            chunk = resp.read(160)
            self.assertIn(b"--abcroadframe", chunk)
            self.assertIn(b"Content-Type: image/jpeg", chunk)

        cctv_html = self.html("/cctv-live")
        self.assertIn("실시간 프레임 화질", cctv_html)
        self.assertIn("표시 FPS", cctv_html)
        self.assertIn("지연", cctv_html)
        self.assertIn("중복 프레임", cctv_html)
        self.assertIn("목표 화질", cctv_html)
        self.assertIn("cctv-live-quality-grade", cctv_html)
        self.assertIn("cctv-live-display-fps", cctv_html)
        self.assertIn("cctv-live-latency", cctv_html)
        self.assertIn("cctv-live-duplicates", cctv_html)
        self.assertNotIn("http://127.0.0.1:9786/stream.mjpg", cctv_html)
        self.assertIn("/api/cctv/stream.mjpg?fps=30&no_repeat=1", cctv_html)
        self.assertIn("서버 메모리 최신 프레임 relay", cctv_html)
        self.assertIn("frame_id 중복 방지", cctv_html)
        self.assertIn("CCTV_STREAM_WATCHDOG_MS", cctv_html)
        self.assertIn("CCTV_STREAM_PERIODIC_RESTART_MS", cctv_html)
        self.assertIn("periodic-browser-buffer-rotation", cctv_html)
        self.assertIn("live-state-idle", cctv_html)
        self.assertIn("visibilitychange", cctv_html)
        self.assertIn("setInterval(watchdogCctvStream, 5000)", cctv_html)
        self.assertIn("watchdog=1", cctv_html)
        self.assertNotIn("AWS fallback stream", cctv_html)
        self.assertNotIn("loadLatestCctvStill", cctv_html)

    def test_cctv_frame_upload_metadata_can_create_fallback_detector_event(self):
        jpeg_bytes = (
            b"\xff\xd8"
            b"\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
            b"\xff\xc0\x00\x11\x08\x04\x38\x07\x80\x03\x01\x11\x00\x02\x11\x00\x03\x11\x00"
            b"\xff\xd9"
        )
        uploaded = self.post_json(
            "/api/cctv/frame-upload",
            {
                "camera_id": "c920-laptop-usb",
                "file_name": "c920-metadata-event.jpg",
                "image_base64": base64.b64encode(jpeg_bytes).decode("ascii"),
                "captured_at": "2026-06-24T01:10:00+00:00",
                "metadata": {
                    "motion_score": 0.92,
                    "obstruction_score": 0.9,
                    "camera_available": True,
                    "bbox": {"x": 0.42, "y": 0.66, "w": 0.12, "h": 0.10},
                    "private_path": "/home/jjy_laptop/private/ignored.jpg",
                    "image_base64": "must-not-leak",
                },
            },
        )
        summary = self.get_json("/api/summary")
        generation = self.get_json("/api/model/event-generation")["generation"]
        events = self.get_json("/api/events")
        raw = json.dumps({"uploaded": uploaded, "events": events, "generation": generation}, ensure_ascii=False)

        self.assertTrue(uploaded["uploaded"])
        self.assertTrue(uploaded["policy"]["metadata_detector_connected"])
        self.assertTrue(uploaded["metadata_detector"]["event_created"])
        self.assertEqual(uploaded["metadata_detector"]["event"]["camera_id"], "c920-laptop-usb")
        self.assertEqual(uploaded["metadata_detector"]["event"]["label"], "road_obstacle")
        self.assertEqual(uploaded["metadata_detector"]["detector_pipeline"]["backend_type"], "metadata_fallback")
        self.assertFalse(uploaded["metadata_detector"]["detector_pipeline"]["real_model_inference_active"])
        self.assertEqual(uploaded["metadata_detector"]["policy"]["status"], "emit")
        self.assertEqual(summary["event_count"], 1)
        self.assertEqual(generation["fallback_detector_event_count"], 1)
        self.assertEqual(events["events"][0]["label"], "road_obstacle")
        self.assertNotIn("must-not-leak", raw)
        self.assertNotIn('"private_path"', raw)
        self.assertNotIn("/home/jjy_laptop/private", raw)
        self.assertNotIn('"image_base64"', raw)

    def test_cctv_binary_frame_upload_updates_live_state_without_json_pixels(self):
        jpeg_bytes = (
            b"\xff\xd8"
            b"\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
            b"\xff\xc0\x00\x11\x08\x04\x38\x07\x80\x03\x01\x11\x00\x02\x11\x00\x03\x11\x00"
            b"\xff\xd9"
        )
        req = request.Request(
            f"http://127.0.0.1:{self.port}/api/cctv/frame-binary?camera_id=c920-laptop-usb&frame=7&started_at=1",
            data=jpeg_bytes,
            method="POST",
            headers={"Content-Type": "image/jpeg", "Content-Length": str(len(jpeg_bytes))},
        )
        with request.urlopen(req, timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            uploaded = json.loads(resp.read().decode("utf-8"))
        state = self.get_json("/api/cctv/live-state")

        self.assertTrue(uploaded["uploaded"])
        self.assertEqual(uploaded["frame"]["file_name"], "c920-laptop-usb_live.jpg")
        self.assertEqual(uploaded["frame"]["frame_count"], 7)
        self.assertTrue(uploaded["policy"]["latest_frame_only"])
        self.assertEqual(state["latest_capture"]["file_name"], "c920-laptop-usb_live.jpg")
        self.assertEqual(state["latest_capture"]["width"], 1920)
        self.assertEqual(state["latest_capture"]["height"], 1080)
        self.assertEqual(state["current_frame_quality"]["grade_ko"], "목표 화질")
        self.assertIn("1920×1080", state["current_frame_quality"]["detail_ko"])
        self.assertNotIn("image_base64", json.dumps(uploaded, ensure_ascii=False))
        self.assertNotIn("frame_path", json.dumps(uploaded, ensure_ascii=False))

    def test_cctv_ignores_out_of_order_live_frames_to_prevent_previous_frame_flash(self):
        def jpeg_with_payload(label: str) -> bytes:
            return (
                b"\xff\xd8"
                b"\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
                b"\xff\xc0\x00\x11\x08\x04\x38\x07\x80\x03\x01\x11\x00\x02\x11\x00\x03\x11\x00"
                + label.encode("ascii")
                + b"\xff\xd9"
            )

        started_at = time.time()
        for frame_id, label in ((10, "newer"), (9, "older")):
            req = request.Request(
                f"http://127.0.0.1:{self.port}/api/cctv/frame-binary?camera_id=c920-laptop-usb&frame={frame_id}&started_at={started_at}",
                data=jpeg_with_payload(label),
                method="POST",
                headers={"Content-Type": "image/jpeg", "Content-Length": str(len(jpeg_with_payload(label)))},
            )
            with request.urlopen(req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                uploaded = json.loads(resp.read().decode("utf-8"))
            if frame_id == 9:
                self.assertTrue(uploaded["frame"]["ignored_stale_frame"])
                self.assertEqual(uploaded["frame"]["current_frame_count"], 10)

        state = self.get_json("/api/cctv/live-state")
        self.assertEqual(state["latest_capture"]["frame_count"], 10)
        self.assertEqual(state["live_metrics"]["out_of_order_count"], 0)
        self.assertGreaterEqual(state["live_metrics"]["ignored_stale_frame_count"], 1)
        self.assertEqual(state["live_metrics"]["duplicate_frame_policy"], "frame_id_monotonic_no_repeat")

    def test_cctv_stream_sends_new_frame_ids_without_duplicate_buffering(self):
        def jpeg_with_payload(index):
            return (
                b"\xff\xd8"
                b"\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
                b"\xff\xc0\x00\x11\x08\x04\x38\x07\x80\x03\x01\x11\x00\x02\x11\x00\x03\x11\x00"
                + f"frame-{index}".encode("ascii")
                + b"\xff\xd9"
            )

        started_at = time.time()
        stream_result = {}

        def read_stream():
            with request.urlopen(
                f"http://127.0.0.1:{self.port}/api/cctv/stream.mjpg?fps=30",
                timeout=5,
            ) as resp:
                self.assertEqual(resp.status, 200)
                data = b""
                deadline = time.time() + 4
                while data.count(b"X-ABC-Frame-ID:") < 3 and time.time() < deadline:
                    data += resp.read(256)
                stream_result["data"] = data

        reader = threading.Thread(target=read_stream, daemon=True)
        reader.start()
        time.sleep(0.1)
        for frame_id in (1, 2, 3):
            frame = jpeg_with_payload(frame_id)
            req = request.Request(
                f"http://127.0.0.1:{self.port}/api/cctv/frame-binary?camera_id=c920-laptop-usb&frame={frame_id}&started_at={started_at}",
                data=frame,
                method="POST",
                headers={"Content-Type": "image/jpeg", "Content-Length": str(len(frame))},
            )
            with request.urlopen(req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                resp.read()
            time.sleep(0.04)
        reader.join(timeout=5)

        data = stream_result.get("data", b"")
        self.assertIn(b"X-ABC-Frame-ID: 1", data)
        self.assertIn(b"X-ABC-Frame-ID: 2", data)
        self.assertIn(b"X-ABC-Frame-ID: 3", data)
        self.assertEqual(data.count(b"X-ABC-Frame-ID: 1"), 1)
        self.assertEqual(data.count(b"X-ABC-Frame-ID: 2"), 1)
        self.assertEqual(data.count(b"X-ABC-Frame-ID: 3"), 1)

        html = self.html("/cctv-live")
        state = self.get_json("/api/cctv/live-state")
        self.assertGreaterEqual(state["live_metrics"]["actual_ingress_fps"], 1.0)
        self.assertEqual(state["live_metrics"]["duplicate_frame_policy"], "frame_id_monotonic_no_repeat")
        self.assertEqual(state["live_metrics"].get("out_of_order_count"), 0)
        self.assertIn("ignored_stale_frame_count", state["live_metrics"])
        self.assertNotIn("http://127.0.0.1:9786/stream.mjpg", html)
        self.assertIn("서버 수신 FPS", html)
        self.assertIn("표시 FPS", html)
        self.assertIn("지연", html)
        self.assertIn("중복 프레임", html)

    def test_priority_zero_route_aliases_render_canonical_admin_pages_over_http(self):
        aliases = {
            "/overview": ("관리자 개요", 'data-page-route="/dashboard"'),
            "/project": ("관리자 개요", 'data-page-route="/dashboard"'),
            "/api-tools": ("고급/API/테스트", 'data-page-route="/developer"'),
            "/db": ("DB 확인 안내", 'data-page-route="/db-guide"'),
            "/database": ("DB 확인 안내", 'data-page-route="/db-guide"'),
            "/database-guide": ("DB 확인 안내", 'data-page-route="/db-guide"'),
            "/manager-db": ("DB 확인 안내", 'data-page-route="/db-guide"'),
        }

        for path, (title, active_route) in aliases.items():
            body = self.html(path)

            self.assertIn(title, body)
            self.assertIn(active_route, body)
            self.assertIn("관리자 페이지 이동 흐름", body)
            self.assertNotIn('href="#overview"', body)
            self.assertNotIn('href="#cameras"', body)
            self.assertNotIn('href="#api-tests"', body)

    def test_dashboard_explains_safe_html_route_aliases_without_raw_api_links(self):
        body = self.html("/dashboard")

        self.assertIn("별칭 route 안내", body)
        self.assertIn("자주 쓰는 별칭도 실제 HTML route로 열립니다.", body)
        self.assertIn('<a class="button" href="/overview">/overview</a>', body)
        self.assertIn('<td><code>/dashboard</code></td><td>관리자 개요 별칭</td>', body)
        self.assertIn('<a class="button" href="/api-tools">/api-tools</a>', body)
        self.assertIn('<td><code>/developer</code></td><td>고급/API 별칭</td>', body)
        self.assertIn('<option value="/api-tools">고급/API 별칭 - /api-tools</option>', body)
        self.assertNotIn('href="/api/dashboard-state"', body)
        self.assertNotIn('href="/api/status"', body)
        self.assertNotIn("sqlite3 -readonly local_storage/abc_road_cctv.db", body)
        self.assertNotIn("token_hash", body)
        self.assertNotIn("password_hash", body)

    def test_dashboard_surfaces_manager_db_guide_without_read_only_commands(self):
        dashboard = self.html("/dashboard")
        db_guide = self.html("/db-guide")

        self.assertIn("매니저 DB 확인 바로가기", dashboard)
        self.assertIn("관리자 개요에서는 DB 위치와 안전 원칙만 알려줍니다.", dashboard)
        self.assertIn("<td>SQLite DB 위치</td><td><code>local_storage/abc_road_cctv.db</code></td>", dashboard)
        self.assertIn("<td>조회 원칙</td><td>읽기 전용 확인만 허용, 비밀번호/토큰 해시와 원본 영상/프레임은 화면에 표시하지 않음</td>", dashboard)
        self.assertIn('href="/db-guide"', dashboard)
        self.assertIn('href="/developer"', dashboard)
        self.assertNotIn("sqlite3 -readonly local_storage/abc_road_cctv.db", dashboard)
        self.assertNotIn('href="/api/db/inspection"', dashboard)
        self.assertNotIn('href="/api/dashboard-state"', dashboard)
        self.assertNotIn("token_hash", dashboard)
        self.assertNotIn("password_hash", dashboard)

        self.assertIn("sqlite3 -readonly local_storage/abc_road_cctv.db", db_guide)
        self.assertIn("매니저 복사용 DB 확인 순서", db_guide)

    def test_db_guide_aliases_render_safe_read_only_page_without_api_buttons(self):
        for path in ("/db", "/database", "/database-guide", "/manager-db"):
            body = self.html(path)

            self.assertIn("DB 확인 안내", body)
            self.assertIn('data-page-route="/db-guide"', body)
            self.assertIn("sqlite3 -readonly local_storage/abc_road_cctv.db", body)
            self.assertIn("금지 명령 체크", body)
            self.assertIn("SQLite 위치와 읽기 전용 조회 명령", body)
            self.assertIn("매니저 복사용 DB 확인 순서", body)
            self.assertIn("<th>순서</th><th>제목</th><th>복사 명령</th><th>이유</th><th>공유 가능</th>", body)
            self.assertIn("공유용 운영 요약", body)
            self.assertIn("unresolved_events", body)
            self.assertIn("non_revoked_sessions", body)
            self.assertIn("<td>앱 상태 확인</td>", body)
            self.assertIn("<td>카메라 운영 상태 확인</td>", body)
            self.assertIn("<td>세션 안전 요약 확인</td>", body)
            self.assertNotIn('href="/api/dashboard-state"', body)
            self.assertNotIn('href="/api/status"', body)
            self.assertNotIn("token_hash", body)
            self.assertNotIn("password_hash", body)

    def test_admin_ui_starts_with_login_signup_landing(self):
        html = self.html("/")
        login_html = self.html("/login")
        signup_html = self.html("/signup")

        self.assertIn("로그인 / 회원가입", html)
        self.assertIn("로컬 mock 로그인", html)
        self.assertIn("로컬 mock 회원가입", html)
        self.assertIn("인증 모드 안내", html)
        self.assertIn("로컬 mock 인증 모드", html)
        self.assertIn("비기술 사용자 3단계 안내", html)
        self.assertIn("<th>단계</th><th>해야 할 일</th><th>다음 화면</th>", html)
        self.assertIn("<td>1</td><td>로그인 또는 회원가입 선택</td><td><code>/login</code> 또는 <code>/signup</code></td>", html)
        self.assertIn("<td>2</td><td>관리자 개요에서 전체 상태 확인</td><td><code>/dashboard</code></td>", html)
        self.assertIn("<td>3</td><td>업무별 별도 페이지로 이동</td><td><code>/cameras</code>, <code>/cctv-live</code>, <code>/events</code>, <code>/session</code>, <code>/model</code></td>", html)
        self.assertIn("로그인 후 이동할 화면", html)
        self.assertIn('id="landing-page-jump"', html)
        self.assertIn('for="landing-page-jump-select">페이지 찾기</label>', html)
        self.assertIn('<option value="/dashboard" selected>관리자 개요 - /dashboard</option>', html)
        self.assertIn('<option value="/overview">관리자 개요 별칭 - /overview</option>', html)
        self.assertIn('<option value="/cameras">카메라 관리 - /cameras</option>', html)
        self.assertIn('<option value="/cctv-live">CCTV 실시간 영상 - /cctv-live</option>', html)
        self.assertIn('<option value="/developer">고급/API/테스트 - /developer</option>', html)
        self.assertIn("선택한 페이지로 이동", html)
        self.assertIn("관리자 페이지 이동 흐름", html)
        self.assertIn("현재: 로그인/회원가입", html)
        self.assertIn('href="/dashboard">다음: 관리자 개요</a>', html)
        self.assertIn("<td>관리자 개요</td><td><code>/dashboard</code></td><td>카메라/이벤트/인증/모델 상태를 한눈에 확인</td>", html)
        self.assertIn("<td>카메라 관리</td><td><code>/cameras</code></td><td>연결, heartbeat, stale, capture/probe 상태 확인</td>", html)
        self.assertIn("<td>CCTV 실시간 영상</td><td><code>/cctv-live</code></td><td>C920 실시간 수신, FPS, 지연, 중복 프레임 상태 확인</td>", html)
        self.assertIn("<td>이벤트/처리</td><td><code>/events</code></td><td>신규 위험 이벤트 확인 후 acknowledged/resolved 처리</td>", html)
        self.assertIn("<td>인증/세션</td><td><code>/auth</code>, <code>/session</code></td><td>로컬 mock 로그인과 현재 브라우저 세션 확인</td>", html)
        self.assertIn("<td>고급/API</td><td><code>/developer</code></td><td>개발자 전용 raw JSON, curl, smoke 링크 확인</td>", html)
        self.assertIn("<td>DB 확인</td><td><code>/db-guide</code></td><td>매니저용 SQLite 읽기 전용 조회 안내</td>", html)
        self.assertIn("raw JSON 링크는 고급/API 페이지에만 둡니다", html)
        self.assertIn("사용자별 첫 이동", html)
        self.assertIn("긴 단일 화면을 훑지 않고 필요한 페이지를 바로 고르기 위한 안내", html)
        self.assertIn("<th>담당</th><th>먼저 열 페이지</th><th>확인 내용</th>", html)
        self.assertIn("<td>운영 매니저</td><td><code>/dashboard</code></td><td>카메라 수, 미해결 이벤트, 인증/세션, 모델 준비 상태</td>", html)
        self.assertIn("<td>카메라 담당</td><td><code>/cameras</code></td><td>online/stale/offline, heartbeat, probe/capture 요약</td>", html)
        self.assertIn("<td>실시간 관제 담당</td><td><code>/cctv-live</code></td><td>C920 실시간 영상, 서버 수신 FPS, 지연, 중복 프레임 확인</td>", html)
        self.assertIn("<td>이벤트 담당</td><td><code>/events</code></td><td>new → acknowledged → resolved 처리 workflow</td>", html)
        self.assertIn("<td>비전/모델 담당</td><td><code>/model</code></td><td>YOLO 설정 여부, fallback detector, 실제 추론 준비 상태</td>", html)
        self.assertIn("<td>계정 담당</td><td><code>/auth</code>, <code>/session</code></td><td>로컬 mock 로그인과 현재 서버 세션 폐기</td>", html)
        self.assertIn("<td>매니저/개발자</td><td><code>/db-guide</code>, <code>/developer</code></td><td>DB 읽기 전용 확인과 고급/API smoke 점검</td>", html)
        self.assertIn("담당자별 로그인 바로가기", html)
        self.assertIn("첫 화면에서 담당 역할에 맞는 목적지를 고릅니다.", html)
        self.assertIn("<th>담당</th><th>로그인 링크</th><th>성공 후 화면</th><th>확인 내용</th>", html)
        self.assertIn('<td>일반 운영자</td><td><a class="button" href="/login?return_to=%2Fdashboard">관리자 개요로 로그인</a></td><td><code>/dashboard</code></td>', html)
        self.assertIn('<td>카메라 담당</td><td><a class="button" href="/login?return_to=%2Fcameras">카메라 관리로 로그인</a></td><td><code>/cameras</code></td>', html)
        self.assertIn('<td>실시간 관제 담당</td><td><a class="button" href="/login?return_to=%2Fcctv-live">CCTV 실시간 영상로 로그인</a></td><td><code>/cctv-live</code></td>', html)
        self.assertIn('<td>이벤트 담당</td><td><a class="button" href="/login?return_to=%2Fevents%3Funresolved_only%3D1">미해결 이벤트로 로그인</a></td><td><code>/events?unresolved_only=1</code></td>', html)
        self.assertIn('<td>매니저</td><td><a class="button" href="/login?return_to=%2Fdb-guide">DB 확인 안내로 로그인</a></td><td><code>/db-guide</code></td>', html)
        self.assertIn('<td>개발자</td><td><a class="button" href="/login?return_to=%2Fdeveloper">고급/API로 로그인</a></td><td><code>/developer</code></td>', html)
        self.assertIn("이 표에는 <code>/api</code> raw 링크를 넣지 않습니다.", html)
        self.assertIn("운영 화면 빠른 안내", html)
        self.assertIn("여기에는 raw API 링크를 넣지 않고 사용자가 볼 관리자 route만 표시합니다.", html)
        self.assertIn("<th>해야 할 일</th><th>열 화면</th><th>보이는 정보</th>", html)
        self.assertIn("<td>전체 상황 파악</td><td><a class=\"button\" href=\"/dashboard\">관리자 개요</a></td><td>카메라 온라인 현황, 신규/미해결 이벤트, 인증/세션, 모델 준비</td>", html)
        self.assertIn("<td>카메라 연결 확인</td><td><a class=\"button\" href=\"/cameras\">카메라 관리</a></td><td>online/stale/offline, heartbeat, probe/capture 상태</td>", html)
        self.assertIn("<td>실시간 영상 확인</td><td><a class=\"button\" href=\"/cctv-live\">CCTV 실시간 영상</a></td><td>C920 영상 수신, FPS, 지연, 중복 프레임 상태</td>", html)
        self.assertIn("<td>위험 이벤트 처리</td><td><a class=\"button\" href=\"/events?unresolved_only=1\">미해결 이벤트</a></td><td>new 확인, acknowledged 처리, resolved 완료</td>", html)
        self.assertIn("<td>세션 확인</td><td><a class=\"button\" href=\"/session\">현재 세션</a></td><td>브라우저 세션 유효성, 활성 세션 수, 개별 폐기</td>", html)
        self.assertIn("DB 읽기 전용 명령은 <code>/db-guide</code>, raw JSON과 curl은 <code>/developer</code> 전용입니다.", html)
        self.assertIn("첫 화면 운영 원칙", html)
        self.assertIn("비기술 운영자는 이 화면에서 로그인 또는 회원가입을 먼저 선택합니다.", html)
        self.assertIn("<th>사용자</th><th>첫 동작</th><th>다음 화면</th>", html)
        self.assertIn("<td>일반 운영자</td><td>로그인/회원가입</td><td><code>/dashboard</code> 관리자 개요</td>", html)
        self.assertIn("<td>카메라 담당</td><td>로그인 후 카메라 확인</td><td><code>/cameras</code> 카메라 관리</td>", html)
        self.assertIn("<td>실시간 관제 담당</td><td>로그인 후 영상 확인</td><td><code>/cctv-live</code> CCTV 실시간 영상</td>", html)
        self.assertIn("<td>매니저</td><td>필요 시 DB 절차 확인</td><td><code>/db-guide</code> 읽기 전용 안내</td>", html)
        self.assertIn("<td>개발자</td><td>필요 시 고급 점검</td><td><code>/developer</code> raw JSON/API 전용</td>", html)
        self.assertIn("첫 화면 계약", html)
        self.assertIn("<td>처음 열기</td><td>로그인/회원가입 선택 먼저 표시</td>", html)
        self.assertIn("<td>성공 후 이동</td><td><code>/dashboard</code> 관리자 개요</td>", html)
        self.assertIn("<td>일반 운영</td><td>카메라, 이벤트, 인증, 모델을 각각 별도 페이지에서 확인</td>", html)
        self.assertIn("<td>고급 분리</td><td>API 원문과 curl은 고급/API 화면에만 표시</td>", html)
        self.assertIn("로그인 후 바로가기", html)
        self.assertIn("로그인/회원가입 성공 후 관리자 개요로 이동합니다.", html)
        self.assertIn("세션 없이 직접 관리자 페이지를 열면 로그인 화면으로 돌아오도록 안내합니다.", html)
        self.assertIn('href="/login?return_to=/dashboard">로그인/회원가입 성공 후 관리자 개요 열기</a>', html)
        self.assertIn("접속 주소", html)
        self.assertIn("9620은 제품 관리자 화면이고 9520은 작업 현황 화면입니다.", html)
        self.assertIn("<th>화면</th><th>로컬</th><th>Wi-Fi</th>", html)
        self.assertIn("<td>관리자 9620</td>", html)
        self.assertIn("http://127.0.0.1:9620/", html)
        self.assertIn("http://32.192.196.129:9620/", html)
        self.assertIn("<td>작업 현황 9520</td>", html)
        self.assertIn("http://127.0.0.1:9520/", html)
        self.assertIn("http://32.192.196.129:9520/", html)
        self.assertIn("<td>9620 health 확인 URL</td>", html)
        self.assertIn("<code>http://127.0.0.1:9620/api/health</code>", html)

        self.assertIn("<code>http://32.192.196.129:9620/api/health</code>", html)
        self.assertIn("일반 로그인 화면에는 raw JSON API 링크를 두지 않습니다.", html)
        self.assertIn("성공 후 목적지 확인", html)
        self.assertIn("허용되지 않은 <code>return_to</code>, 외부 URL, <code>/api</code> 경로는 자동으로 <code>/dashboard</code>로 바꿉니다.", html)
        self.assertIn('<code id="landing-requested-return-to">/dashboard</code>', html)
        self.assertIn('<code id="landing-safe-return-to">/dashboard</code>', html)
        self.assertIn('<span id="landing-safe-return-label">관리자 개요</span>', html)
        self.assertIn("별도 관리자 HTML route만 허용, raw API는 고급/API 화면에서만 확인", html)
        self.assertIn("function refreshLandingReturnToPreview()", html)
        self.assertIn("const labels = {", html)
        self.assertIn("'/cameras': '카메라 관리'", html)
        self.assertIn("'/events': '이벤트/처리 workflow'", html)
        self.assertIn("'/db-guide': 'DB 확인 안내'", html)
        self.assertIn("document.getElementById('landing-safe-return-label').textContent = labels[safeRoute] || '관리자 개요';", html)
        self.assertIn("document.getElementById('landing-safe-return-to').textContent = safeReturnTo;", html)
        self.assertIn("refreshLandingReturnToPreview();", html)
        self.assertIn("첫 화면 확인 기준", html)
        self.assertIn("이 랜딩 화면은 관리자 전체 대시보드가 아니라 인증 시작점입니다.", html)
        self.assertIn("<td>먼저 보이는 선택</td><td>로그인, 회원가입</td>", html)
        self.assertIn("<td>기본 성공 이동</td><td><code>/dashboard</code> 관리자 개요</td>", html)
        self.assertIn("<td>허용 이동</td><td><code>/dashboard</code>, <code>/cameras</code>, <code>/cctv-live</code>, <code>/events</code>, <code>/session</code>, <code>/model</code>, <code>/settings</code>, <code>/db-guide</code>, <code>/work-status</code></td>", html)
        self.assertIn("<td>차단 이동</td><td><code>/api</code> 경로, 외부 URL, 미등록 route</td>", html)
        self.assertIn("<td>일반 화면 숨김</td><td>raw JSON 링크, 세션 원문, 인증 검증값</td>", html)
        self.assertIn("아래 링크는 로그인 화면에 머물면서 안전한 <code>return_to</code> 목적지만 지정합니다.", html)
        self.assertIn('href="/login?return_to=/dashboard">관리자 개요로 로그인</a>', html)
        self.assertIn('href="/login?return_to=/cameras">카메라 관리로 로그인</a>', html)
        self.assertIn('href="/login?return_to=/cctv-live">CCTV 실시간 영상으로 로그인</a>', html)
        self.assertIn('href="/login?return_to=/events%3Funresolved_only%3D1">미해결 이벤트로 로그인</a>', html)
        self.assertIn('href="/login?return_to=/session">현재 세션으로 로그인</a>', html)
        self.assertIn('href="/login?return_to=/model">모델 상태로 로그인</a>', html)
        self.assertIn('href="/login?return_to=/settings">운영 설정으로 로그인</a>', html)
        self.assertIn('href="/login?return_to=/db-guide">DB 확인 안내로 로그인</a>', html)
        self.assertIn('href="/login?return_to=/work-status">작업 현황으로 로그인</a>', html)
        self.assertIn("페이지 구분: 로그인/회원가입", html)
        self.assertIn('id="landing-login-form"', html)
        self.assertIn('id="landing-signup-form"', html)
        self.assertIn("runLandingAuth('/api/auth/login'", html)
        self.assertIn("runLandingAuth('/api/auth/signup'", html)
        self.assertIn("localStorage.setItem('abcRoadSessionToken'", html)
        self.assertIn("localStorage.setItem('abcRoadCctvSessionToken'", html)
        self.assertIn("function safeLandingReturnTo()", html)
        self.assertIn("const requested = params.get('return_to') || '/dashboard';", html)
        self.assertIn("requested.startsWith('/api')", html)
        self.assertIn("'/cctv-live'", html)
        self.assertIn("allowed.has(route) ? requested : '/dashboard'", html)
        self.assertIn("window.location.href = safeLandingReturnTo()", html)
        self.assertIn('href="/login"', html)
        self.assertIn('href="/signup"', html)
        self.assertIn('href="/dashboard"', html)
        self.assertNotIn("카메라 수/온라인", html)
        self.assertNotIn('href="/api/health"', html)
        self.assertNotIn('href="/api/admin-first-screen"', html)
        self.assertNotIn('href="/api/dashboard-state"', html)
        self.assertNotIn("/api/dashboard-state", html)
        self.assertIn("로그인 / 회원가입", login_html)
        self.assertIn("로그인 / 회원가입", signup_html)
        self.assertIn("로컬 mock 인증 모드", login_html)
        self.assertIn("로컬 mock 인증 모드", signup_html)
        self.assertIn("비기술 사용자 3단계 안내", login_html)
        self.assertIn("비기술 사용자 3단계 안내", signup_html)
        self.assertIn("페이지 구분: 로그인/회원가입", login_html)
        self.assertIn("페이지 구분: 로그인/회원가입", signup_html)
        self.assertIn("현재 선택: 로그인", login_html)
        self.assertIn('data-selected-auth-mode="login"', login_html)
        self.assertIn("<code>/login</code> 경로에서 시작했습니다.", login_html)
        self.assertIn("선택한 경로의 입력칸에 먼저 포커스됩니다.", login_html)
        self.assertIn('id="landing-login-email" type="email" name="email" placeholder="admin@example.local" aria-label="이메일" required autofocus', login_html)
        self.assertNotIn('id="landing-signup-email" type="email" name="email" placeholder="admin@example.local" aria-label="가입 이메일" required autofocus', login_html)
        self.assertIn('href="/signup">회원가입 화면으로 전환</a>', login_html)
        self.assertIn("현재 선택: 회원가입", signup_html)
        self.assertIn('data-selected-auth-mode="signup"', signup_html)
        self.assertIn("<code>/signup</code> 경로에서 시작했습니다.", signup_html)
        self.assertIn("선택한 경로의 입력칸에 먼저 포커스됩니다.", signup_html)
        self.assertIn('id="landing-signup-email" type="email" name="email" placeholder="admin@example.local" aria-label="가입 이메일" required autofocus', signup_html)
        self.assertNotIn('id="landing-login-email" type="email" name="email" placeholder="admin@example.local" aria-label="이메일" required autofocus', signup_html)
        self.assertIn('href="/login">로그인 화면으로 전환</a>', signup_html)
        self.assertIn("로컬 mock 회원가입", signup_html)
        self.assertIn("인증 검증값과 실제 세션 값", html)
        self.assertNotIn("className = 'auth-gate'", html)
        self.assertNotIn("로그인/회원가입 먼저 진행합니다", html)
        self.assertNotIn("token_hash", html)
        self.assertNotIn("password_hash", html)
        self.assertNotIn("token hash", html)
        self.assertNotIn("password hash", html)

    def test_priority_zero_operator_boundary_smoke_contract(self):
        landing = self.html("/")
        dashboard = self.html("/dashboard")
        model = self.html("/model")
        developer = self.html("/developer")
        db_guide = self.html("/db-guide")

        self.assertIn("로그인 / 회원가입", landing)
        self.assertIn("로컬 mock 회원가입", landing)
        self.assertIn("비기술 운영자는 이 화면에서 로그인 또는 회원가입을 먼저 선택합니다.", landing)

        for body in (landing, dashboard, model):
            self.assertNotIn('href="/api/dashboard-state"', body)
            self.assertNotIn("sqlite3 -readonly local_storage/abc_road_cctv.db", body)

        self.assertIn('href="/api/dashboard-state"', developer)
        self.assertIn("API raw JSON 링크", developer)
        self.assertIn("이 raw JSON 링크들은 고급/API 페이지에만 둡니다.", developer)

        self.assertIn("DB 확인 안내", db_guide)
        self.assertIn("매니저 복사용 DB 확인 순서", db_guide)
        self.assertIn("sqlite3 -readonly local_storage/abc_road_cctv.db", db_guide)
        self.assertNotIn('href="/api/dashboard-state"', db_guide)

    def test_local_mock_auth_mode_notice_stays_on_landing_not_operator_pages(self):
        landing = self.html("/")
        dashboard = self.html("/dashboard")
        cameras = self.html("/cameras")

        self.assertIn("인증 모드 안내", landing)
        self.assertIn("로컬 mock 인증 모드", landing)
        self.assertIn("세션 원문과 인증 검증값은 화면에 표시하지 않습니다.", landing)
        self.assertNotIn("인증 모드 안내", dashboard)
        self.assertNotIn("로컬 mock 인증 모드", dashboard)
        self.assertNotIn("인증 모드 안내", cameras)
        self.assertNotIn("로컬 mock 인증 모드", cameras)

    def test_login_destination_checklist_is_landing_visible_and_developer_raw_only(self):
        landing = self.html("/")
        dashboard = self.html("/dashboard")
        developer = self.html("/developer")
        checklist = self.get_json("/api/admin-login-destination-checklist")
        raw = json.dumps(checklist, ensure_ascii=False)
        by_role = {row["role"]: row for row in checklist["destinations"]}

        self.assertEqual(checklist["scope"], "admin_login_destination_checklist")
        self.assertTrue(checklist["ok"])
        self.assertEqual(checklist["first_screen"], "/")
        self.assertEqual(checklist["post_login_default"], "/dashboard")
        self.assertEqual(checklist["raw_json_link_visible_only_on"], "/developer")
        self.assertFalse(checklist["policy"]["api_routes_allowed"])
        self.assertFalse(checklist["policy"]["external_urls_allowed"])
        self.assertTrue(checklist["policy"]["all_destinations_are_html_routes"])
        self.assertEqual(by_role["일반 운영자"]["return_to"], "/dashboard")
        self.assertEqual(by_role["이벤트 담당"]["return_to"], "/events?unresolved_only=1")
        self.assertEqual(by_role["이벤트 담당"]["canonical_page"], "/events")
        self.assertTrue(all(row["allowed"] for row in checklist["destinations"]))

        self.assertIn("로그인 목적지 점검표", landing)
        self.assertIn("역할별 로그인 링크가 모두 허용된 관리자 HTML route로만 이동하는지", landing)
        self.assertIn("<th>담당</th><th>로그인</th><th>성공 후 route</th><th>검증</th><th>확인 내용</th>", landing)
        self.assertIn('<td>이벤트 담당</td><td><a class="button" href="/login?return_to=%2Fevents%3Funresolved_only%3D1">로그인 시작</a></td><td><code>/events?unresolved_only=1</code></td><td>허용됨</td>', landing)
        self.assertIn('<td>작업 관리자</td><td><a class="button" href="/login?return_to=%2Fwork-status">로그인 시작</a></td><td><code>/work-status</code></td><td>허용됨</td>', landing)
        self.assertNotIn('href="/api/admin-login-destination-checklist"', landing)
        self.assertNotIn('href="/api/admin-login-destination-checklist"', dashboard)
        self.assertIn("로그인 목적지 점검", developer)
        self.assertIn('href="/api/admin-login-destination-checklist"', developer)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("session_token", raw)

    def test_manager_priority_zero_routes_match_required_multi_page_ui(self):
        required_pages = {
            "/": "로그인 / 회원가입",
            "/login": "로그인 / 회원가입",
            "/signup": "로그인 / 회원가입",
            "/dashboard": "관리자 개요",
            "/cameras": "카메라 관리",
            "/events": "이벤트/처리 workflow",
            "/auth": "인증/세션 관리",
            "/model": "모델/YOLO 상태",
            "/settings": "운영 설정",
            "/developer": "고급/API/테스트",
            "/api-tools": "고급/API/테스트",
            "/work-status": "작업 현황",
            "/db-guide": "DB 확인 안내",
            "/db": "DB 확인 안내",
            "/database": "DB 확인 안내",
            "/database-guide": "DB 확인 안내",
            "/manager-db": "DB 확인 안내",
        }

        rendered_by_route = {route: self.html(route) for route in required_pages}

        self.assertIn("로그인 / 회원가입", rendered_by_route["/"])
        self.assertIn("로컬 mock 로그인", rendered_by_route["/"])
        self.assertIn("로컬 mock 회원가입", rendered_by_route["/"])
        self.assertNotIn("카메라 수/온라인", rendered_by_route["/"])
        self.assertIn("금지 명령 체크", rendered_by_route["/db-guide"])
        self.assertIn("update</code>, <code>delete</code>, <code>insert", rendered_by_route["/db-guide"])
        self.assertIn("drop</code>, <code>alter</code>, <code>vacuum", rendered_by_route["/db-guide"])
        self.assertIn("select *</code>", rendered_by_route["/db-guide"])
        for route, title in required_pages.items():
            self.assertIn(title, rendered_by_route[route])
        for route in ("/dashboard", "/cameras", "/events", "/auth", "/model", "/settings"):
            self.assertNotIn('href="/api/dashboard-state"', rendered_by_route[route])
            self.assertNotIn("sqlite3 -readonly local_storage/abc_road_cctv.db", rendered_by_route[route])
            self.assertNotIn("금지 명령 체크", rendered_by_route[route])
        self.assertIn('data-page-route="/developer"', rendered_by_route["/api-tools"])
        self.assertIn('href="/api/dashboard-state"', rendered_by_route["/developer"])
        self.assertIn("sqlite3 -readonly local_storage/abc_road_cctv.db", rendered_by_route["/db-guide"])
        self.assertIn('aria-label="매니저·고급 메뉴"', rendered_by_route["/dashboard"])
        self.assertIn('data-nav-group="secondary"', rendered_by_route["/dashboard"])
        self.assertIn('href="/db-guide">DB 확인</a>', rendered_by_route["/dashboard"])
        self.assertIn('data-priority-zero-visible-evidence="true"', rendered_by_route["/dashboard"])
        self.assertIn("비기술 사용자 완료 증거", rendered_by_route["/dashboard"])
        self.assertIn("<td>첫 화면</td><td>로그인/회원가입 먼저 표시</td><td><code>/</code></td>", rendered_by_route["/dashboard"])
        self.assertIn("<td>고급/API 격리</td><td>raw JSON과 curl은 고급/API 전용</td><td><code>/developer</code></td>", rendered_by_route["/dashboard"])
        self.assertIn("dashboardworker와 qaworker는 별도 성과가 없어 보이는 상태라도 통합 작업에 포함/자동 검증 단계에 포함될 수 있습니다.", rendered_by_route["/work-status"])

    def test_required_routes_api_groups_auth_operator_manager_and_developer_pages(self):
        routes = self.get_json("/api/admin-required-routes")
        raw = json.dumps(routes, ensure_ascii=False)

        self.assertEqual(routes["scope"], "admin_required_routes")
        self.assertEqual(routes["first_screen"]["renders_route"], "/login")
        self.assertEqual(routes["post_login_route"], "/dashboard")
        self.assertEqual(routes["raw_json_links_page"], "/developer")
        self.assertFalse(routes["normal_operator_pages_expose_raw_json_links"])
        self.assertEqual(routes["html_route_groups"]["auth_first"], ["/", "/login", "/signup"])
        self.assertIn("/dashboard", routes["html_route_groups"]["operator"])
        self.assertIn("/cameras", routes["html_route_groups"]["operator"])
        self.assertIn("/events", routes["html_route_groups"]["operator"])
        self.assertIn("/db-guide", routes["html_route_groups"]["manager"])
        self.assertIn("/work-status", routes["html_route_groups"]["manager"])
        self.assertEqual(routes["html_route_groups"]["developer_advanced"], ["/developer", "/api-tools"])
        self.assertEqual(routes["aliases"]["/api-tools"], "/developer")
        self.assertEqual(routes["aliases"]["/db"], "/db-guide")
        self.assertEqual(routes["aliases"]["/database"], "/db-guide")
        self.assertEqual(routes["aliases"]["/database-guide"], "/db-guide")
        self.assertEqual(routes["aliases"]["/manager-db"], "/db-guide")
        self.assertEqual(routes["route_counts"]["auth_first_html"], 3)
        self.assertGreaterEqual(routes["route_counts"]["operator_html"], 8)
        self.assertEqual(routes["route_counts"]["manager_html"], 6)
        self.assertEqual(routes["route_counts"]["developer_advanced_html"], 2)
        self.assertTrue(routes["policy"]["route_groups_visible_for_manager_review"])
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("stream_url", raw)

    def test_nontechnical_acceptance_proof_uses_rendered_html_and_developer_only_link(self):
        proof = self.get_json("/api/admin-nontechnical-acceptance-proof")
        developer = self.html("/developer")
        dashboard = self.html("/dashboard")
        cameras = self.html("/cameras")
        db_guide = self.html("/db-guide")
        raw = json.dumps(proof, ensure_ascii=False)
        checks = {check["key"]: check for check in proof["checks"]}

        self.assertEqual(proof["scope"], "admin_non_technical_acceptance_proof")
        self.assertTrue(proof["ok"])
        self.assertEqual(proof["summary"]["source"], "rendered_html_no_response_body_included")
        self.assertIn("first_screen_login_signup", checks)
        self.assertIn("separate_operator_pages", checks)
        self.assertIn("overview_at_a_glance", checks)
        self.assertIn("raw_api_developer_only", checks)
        self.assertIn("db_guide_manager_only", checks)
        self.assertIn("work_status_integrated_worker_wording", checks)
        self.assertTrue(all(check["ok"] for check in proof["checks"]))
        self.assertFalse(proof["policy"]["contains_rendered_html"])
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("stream_url", raw)

        self.assertIn('href="/api/admin-nontechnical-acceptance-proof"', developer)
        self.assertNotIn('href="/api/admin-nontechnical-acceptance-proof"', dashboard)
        self.assertNotIn('href="/api/admin-nontechnical-acceptance-proof"', cameras)
        self.assertNotIn('href="/api/admin-nontechnical-acceptance-proof"', db_guide)

    def test_db_guide_explains_manager_only_boundary_without_secret_columns(self):
        rendered = self.html("/db-guide")
        guide = self.get_json("/api/db/guide")
        normal_operator_routes = ("/dashboard", "/cameras", "/events", "/auth", "/model", "/settings")

        self.assertIn("일반 운영 화면과의 분리", rendered)
        self.assertIn("DB 확인은 매니저가 필요할 때 이 <code>/db-guide</code> 화면에서만 진행", rendered)
        self.assertIn("raw JSON 링크는 <code>/developer</code> 고급/API 화면에서만 확인", rendered)
        self.assertIn("<td>일반 운영 페이지</td><td>상태와 처리 버튼만 표시, DB 명령과 raw API 링크 숨김</td>", rendered)
        self.assertIn("SQLite 위치, 읽기 전용 명령, 안전 조회 원칙만 표시", rendered)
        self.assertIn("매니저 DB 확인 체크리스트", rendered)
        self.assertIn("<th>확인</th><th>기준</th><th>통과 조건</th>", rendered)
        self.assertIn("<td>읽기 전용</td><td><code>-readonly</code> 또는 <code>mode=ro</code> 사용</td><td>쓰기/마이그레이션 명령을 실행하지 않음</td>", rendered)
        self.assertIn("<td>컬럼 allowlist</td><td>예시 명령처럼 필요한 컬럼명만 선택</td><td><code>select *</code>를 사용하지 않음</td>", rendered)
        self.assertIn("일반 운영자는 이 절차 대신 카메라/이벤트/인증/모델 페이지를 사용합니다.", rendered)
        self.assertIn("sqlite3 -readonly local_storage/abc_road_cctv.db", rendered)
        self.assertIn("읽기 전용 연결 확인", rendered)
        self.assertIn("PRAGMA query_only=ON; select count(*) as table_count", rendered)
        self.assertIn("사용자/세션 집계", rendered)
        self.assertIn("select (select count(*) from users) as user_count, (select count(*) from sessions where revoked_at is null) as non_revoked_session_count", rendered)
        self.assertIn("non_revoked_session_count", json.dumps(guide, ensure_ascii=False))
        self.assertIn("SQLite 보조 파일 주의", rendered)
        self.assertIn("local_storage/abc_road_cctv.db-wal", rendered)
        self.assertIn("local_storage/abc_road_cctv.db-shm", rendered)
        self.assertIn("읽기 전용 조회 대상은 항상 <code>local_storage/abc_road_cctv.db</code>", rendered)
        self.assertEqual(
            [item["path"] for item in guide["sqlite_sidecar_files"]],
            ["local_storage/abc_road_cctv.db-wal", "local_storage/abc_road_cctv.db-shm"],
        )
        self.assertFalse(guide["sidecar_policy"]["delete_or_commit_sidecars"])
        self.assertEqual(guide["sidecar_policy"]["read_only_open_target"], "local_storage/abc_road_cctv.db")
        self.assertIn("매니저 DB 점검 runbook", rendered)
        self.assertIn("<th>순서</th><th>확인</th><th>명령</th><th>정상 기준</th><th>공유 범위</th>", rendered)
        self.assertIn("<td>1</td><td>서버 health 확인</td><td><code>curl -fsS http://127.0.0.1:9620/api/health</code></td><td>status ok</td><td>HTTP 200 여부만 공유</td>", rendered)
        self.assertIn("<td>4</td><td>세션은 집계와 안전 컬럼만 확인</td>", rendered)
        self.assertIn("테이블 미리보기 계획", rendered)
        self.assertIn("<th>확인 목적</th><th>테이블</th><th>공개 컬럼 allowlist</th><th>읽기 전용 명령</th>", rendered)
        self.assertIn("<td>최근 이벤트</td><td><code>events</code></td><td>id, camera_id, label, risk, status, created_at</td>", rendered)
        self.assertIn("<td>카메라 heartbeat</td><td><code>camera_heartbeats</code></td><td>id, camera_id, status, available, source, created_at</td>", rendered)
        self.assertIn("<th>테이블</th><th>행 수</th><th>일반 확인용 컬럼</th><th>숨김 민감 컬럼 수</th>", rendered)
        self.assertIn("행 값은 표시하지 않고 테이블명, 행 수, 일반 확인용 컬럼, 숨김 처리된 민감 컬럼 개수만 보여줍니다.", rendered)
        self.assertIn("민감 컬럼 이름과 실제 row 값은 일반 UI에 렌더링하지 않습니다.", rendered)
        self.assertIn("table_preview_plan", json.dumps(guide, ensure_ascii=False))
        self.assertTrue(guide["table_preview_policy"]["commands_are_read_only"])
        self.assertTrue(guide["table_preview_policy"]["uses_explicit_column_allowlist"])
        self.assertFalse(guide["table_preview_policy"]["row_values_returned_by_api"])
        self.assertFalse(guide["table_preview_policy"]["normal_operator_pages_show_preview_commands"])
        self.assertTrue(all("hidden_sensitive_column_count" in table for table in self.get_json("/api/db/inspection")["tables"]))
        plan_by_table = {item["table"]: item for item in guide["table_preview_plan"]}
        self.assertEqual(plan_by_table["events"]["columns"], ["id", "camera_id", "label", "risk", "status", "created_at"])
        self.assertEqual(plan_by_table["sessions"]["columns"], ["id", "user_id", "created_at", "expires_at", "revoked_at"])
        for item in guide["table_preview_plan"]:
            self.assertIn("sqlite3 -readonly local_storage/abc_road_cctv.db", item["command"])
            self.assertNotIn("select *", item["command"].lower())
        self.assertNotIn("token_hash", rendered)
        self.assertNotIn("password_hash", rendered)
        self.assertNotIn("password_salt", rendered)
        self.assertFalse(guide["policy"]["normal_operator_pages_show_link"])
        self.assertTrue(guide["policy"]["operator_pages_hide_db_commands"])
        self.assertTrue(guide["policy"]["manager_page_explains_route_boundary"])
        self.assertEqual(guide["policy"]["db_commands_visible_on"], "/db-guide")

        for route in normal_operator_routes:
            body = self.html(route)
            self.assertNotIn("sqlite3 -readonly local_storage/abc_road_cctv.db", body)
            self.assertNotIn("매니저 DB 확인 체크리스트", body)
            self.assertNotIn("매니저 DB 점검 runbook", body)
            self.assertNotIn("테이블 미리보기 계획", body)
            self.assertNotIn("숨김 민감 컬럼 수", body)
            self.assertNotIn("일반 운영 화면과의 분리", body)
            self.assertNotIn('href="/api/db/inspection"', body)
            self.assertNotIn("운영/고급 경계 요약", body)

    def test_dashboard_shows_operator_home_summary_without_raw_api_links(self):
        rendered = self.html("/dashboard")

        self.assertIn("페이지별 운영 홈 요약", rendered)
        self.assertIn("관리자 개요에서 각 별도 페이지의 현재 상태와 다음 확인 작업을 바로 고릅니다.", rendered)
        self.assertIn("<th>페이지</th><th>이동</th><th>현재 요약</th><th>다음 확인</th>", rendered)
        self.assertIn('<td>관리자 개요</td><td><a class="button" href="/dashboard">/dashboard</a></td>', rendered)
        self.assertIn('<td>카메라 관리</td><td><a class="button" href="/cameras">/cameras</a></td>', rendered)
        self.assertIn('<td>CCTV 실시간 영상</td><td><a class="button" href="/cctv-live">/cctv-live</a></td>', rendered)
        self.assertIn("실제 영상 표시, 수신 FPS, 중복 프레임 확인", rendered)
        self.assertIn('<td>이벤트/처리</td><td><a class="button" href="/events?unresolved_only=1">/events?unresolved_only=1</a></td>', rendered)
        self.assertIn('<td>현재 세션</td><td><a class="button" href="/session">/session</a></td>', rendered)
        self.assertIn('<td>모델/YOLO</td><td><a class="button" href="/model">/model</a></td>', rendered)
        self.assertIn('<td>DB 확인 안내</td><td><a class="button" href="/db-guide">/db-guide</a></td>', rendered)
        self.assertIn("raw JSON 링크가 아니라 운영 페이지 이동만 제공합니다.", rendered)

    def test_dashboard_shows_live_page_matrix_without_raw_api_links(self):
        rendered = self.html("/dashboard")
        developer = self.html("/developer")
        matrix = self.get_json("/api/admin-live-page-matrix")
        raw = json.dumps(matrix, ensure_ascii=False)
        rows_by_path = {row["path"]: row for row in matrix["rows"]}

        self.assertIn("라이브 페이지 반영표", rendered)
        self.assertIn("로컬 9620과 Wi-Fi 9620에서 열어야 할 관리자 HTML route를 한 표로 보여줍니다.", rendered)
        self.assertIn("<th>경로</th><th>제목</th><th>그룹</th><th>로컬 URL</th><th>Wi-Fi URL</th><th>화면 확인</th>", rendered)
        self.assertIn('<td><a class="button" href="/">/</a></td><td>로그인 / 회원가입</td><td>auth_first</td><td><code>http://127.0.0.1:9620/</code></td><td><code>http://32.192.196.129:9620/</code></td>', rendered)
        self.assertIn('<td><a class="button" href="/dashboard">/dashboard</a></td><td>관리자 개요</td><td>operator</td><td><code>http://127.0.0.1:9620/dashboard</code></td>', rendered)
        self.assertIn('<td><a class="button" href="/db-guide">/db-guide</a></td><td>DB 확인 안내</td><td>manager</td>', rendered)
        self.assertIn('<td><a class="button" href="/developer">/developer</a></td><td>고급/API/테스트</td><td>developer_advanced</td>', rendered)
        self.assertIn("재시작 후 확인 URL", rendered)
        self.assertIn("9620 반영 직후 비기술 사용자와 매니저가 브라우저나 터미널에서 확인할 최소 URL입니다.", rendered)
        self.assertIn("<th>확인</th><th>로컬 URL</th><th>Wi-Fi URL</th><th>판정</th>", rendered)
        self.assertIn("<td>첫 화면</td><td><code>http://127.0.0.1:9620/</code></td><td><code>http://32.192.196.129:9620/</code></td><td>로그인/회원가입 먼저 표시</td>", rendered)
        self.assertIn("<td>Wi-Fi health</td><td><code>http://127.0.0.1:9620/api/health</code></td><td><code>http://32.192.196.129:9620/api/health</code></td><td>로컬 health 정상 시 Wi-Fi timeout은 네트워크 경로로 분리</td>", rendered)
        self.assertNotIn('href="/api/admin-live-page-matrix"', rendered)
        self.assertNotIn('href="/api/dashboard-state"', rendered)
        self.assertNotIn('href="http://127.0.0.1:9620/api/health"', rendered)
        self.assertNotIn('href="http://32.192.196.129:9620/api/health"', rendered)
        self.assertIn('href="/api/admin-live-page-matrix"', developer)

        self.assertEqual(matrix["scope"], "admin_live_page_matrix")
        self.assertTrue(matrix["dashboard_table_is_operator_safe"])
        self.assertEqual(matrix["raw_json_link_visible_only_on"], "/developer")
        self.assertEqual(matrix["row_count"], len(matrix["rows"]))
        self.assertEqual(rows_by_path["/"]["title"], "로그인 / 회원가입")
        self.assertEqual(rows_by_path["/dashboard"]["group"], "operator")
        self.assertEqual(rows_by_path["/developer"]["group"], "developer_advanced")
        self.assertEqual(rows_by_path["/db-guide"]["wifi_url"], "http://32.192.196.129:9620/db-guide")
        self.assertFalse(matrix["policy"]["normal_operator_pages_show_raw_json_links"])
        self.assertTrue(matrix["policy"]["dashboard_renders_html_links_only"])
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("session_token", raw)

    def test_dashboard_at_a_glance_labels_are_visible_only_after_login_landing(self):
        landing = self.html("/")
        dashboard = self.html("/dashboard")

        self.assertIn("한눈에 보기 라벨 계약", dashboard)
        self.assertIn("<th>라벨</th><th>현재 값</th><th>세부 화면</th>", dashboard)
        self.assertIn("<td>카메라 count/online</td>", dashboard)
        self.assertIn("<td>이벤트 count/new/unresolved</td>", dashboard)
        self.assertIn("<td>auth/session status</td>", dashboard)
        self.assertIn("<td>detector/model readiness</td>", dashboard)
        self.assertIn("<td>last refresh</td>", dashboard)
        self.assertIn('href="/cameras">카메라 관리</a>', dashboard)
        self.assertIn('href="/events?unresolved_only=1">이벤트/처리</a>', dashboard)
        self.assertIn('href="/auth">인증/세션 관리</a>', dashboard)
        self.assertIn('href="/session">현재 세션</a>', dashboard)
        self.assertIn('href="/model">모델/YOLO</a>', dashboard)
        self.assertIn("Priority 0 완료 확인", dashboard)
        self.assertIn("현재 상태: <strong>완료</strong> / raw JSON 전용 화면: <code>/developer</code>", dashboard)
        self.assertIn("<th>항목</th><th>상태</th><th>확인 route</th><th>증거</th>", dashboard)
        self.assertIn("<td>첫 화면 로그인/회원가입</td><td>완료</td><td>/</td>", dashboard)
        self.assertIn("<td>고급/API raw JSON 격리</td><td>완료</td><td>/developer</td>", dashboard)
        self.assertIn("<td>DB 확인 안내</td><td>완료</td><td>/db-guide</td>", dashboard)
        self.assertNotIn("한눈에 보기 라벨 계약", landing)
        self.assertNotIn("<td>카메라 count/online</td>", landing)
        self.assertNotIn("<td>이벤트 count/new/unresolved</td>", landing)
        self.assertNotIn('href="/api/dashboard-state"', dashboard)
        self.assertNotIn("sqlite3 -readonly local_storage/abc_road_cctv.db", dashboard)
        self.assertIn("필수 페이지 상태판", dashboard)
        self.assertIn("Priority 0 필수 화면을 운영자가 바로 열 수 있게 모았습니다.", dashboard)
        self.assertIn("<th>경로</th><th>페이지 제목</th><th>구분</th><th>운영 확인</th>", dashboard)
        self.assertIn('<td><a class="button" href="/">/</a></td><td>로그인/회원가입</td><td>시작 화면</td><td>로그인/회원가입을 먼저 표시</td>', dashboard)
        self.assertIn('<td><a class="button" href="/cameras">/cameras</a></td><td>카메라 관리</td><td>운영</td><td>카메라 online/stale/offline 확인</td>', dashboard)
        self.assertIn('<td><a class="button" href="/events">/events</a></td><td>이벤트/처리 workflow</td><td>운영</td><td>new -&gt; acknowledged -&gt; resolved 처리</td>', dashboard)
        self.assertIn('<td><a class="button" href="/db-guide">/db-guide</a></td><td>DB 확인 안내</td><td>매니저</td><td>SQLite 읽기 전용 절차</td>', dashboard)
        self.assertIn('<td><a class="button" href="/developer">/developer</a></td><td>고급/API/테스트</td><td>고급</td><td>raw JSON과 curl smoke 전용</td>', dashboard)
        self.assertIn("이 표는 HTML 페이지 이동만 제공하며 API 원문 링크는 고급/API 전용 화면에 둡니다.", dashboard)
        self.assertNotIn('href="/api/admin-page-guide"', dashboard)
        self.assertNotIn('href="/api/dashboard-state"', dashboard)
        self.assertNotIn("sqlite3 -readonly local_storage/abc_road_cctv.db", dashboard)

    def test_overview_at_a_glance_api_matches_dashboard_labels_and_stays_advanced_only(self):
        dashboard = self.html("/dashboard")
        developer = self.html("/developer")
        landing = self.html("/")
        overview = self.get_json("/api/admin-overview-at-a-glance")
        raw = json.dumps(overview, ensure_ascii=False)
        cards_by_key = {card["key"]: card for card in overview["cards"]}

        self.assertEqual(overview["scope"], "admin_overview_at_a_glance")
        self.assertEqual(overview["raw_json_link_visible_only_on"], "/developer")
        self.assertTrue(overview["policy"]["labels_match_dashboard"])
        self.assertFalse(overview["policy"]["raw_json_links_rendered_on_operator_pages"])
        self.assertEqual(len(overview["cards"]), 5)
        self.assertEqual(overview["model_gate_summary"]["route"], "/model")
        self.assertIn(overview["model_gate_summary"]["model_public_state"], {"not_configured", "model_missing", "real_inference_disabled"})
        self.assertTrue(overview["model_gate_summary"]["fallback_detector_active"])
        self.assertFalse(overview["model_gate_summary"]["real_inference_active"])
        self.assertFalse(overview["model_gate_summary"]["camera_gate_passed"])
        self.assertFalse(overview["model_gate_summary"]["completion_claim_allowed"])
        self.assertIn("미통과", overview["model_gate_summary"]["blocked_completion_reason_ko"])
        self.assertEqual(cards_by_key["camera_count_online"]["label_ko"], "카메라 수/온라인")
        self.assertEqual(cards_by_key["event_count_new_unresolved"]["label_ko"], "이벤트 수/신규/미해결")
        self.assertEqual(cards_by_key["auth_session_status"]["label_ko"], "인증/세션 상태")
        self.assertEqual(cards_by_key["auth_session_status"]["route"], "/auth")
        self.assertEqual(cards_by_key["auth_session_status"]["secondary_route"], "/session")
        self.assertEqual(cards_by_key["detector_model_readiness"]["label_ko"], "탐지기/모델 준비")
        self.assertEqual(cards_by_key["last_refresh"]["label_ko"], "마지막 갱신 시각")
        self.assertIn("/auth", overview["operator_routes"])
        self.assertIn("/events?unresolved_only=1", overview["operator_routes"])
        self.assertIn("카메라 수/온라인", dashboard)
        self.assertIn('href="/api/admin-overview-at-a-glance"', developer)
        self.assertNotIn('href="/api/admin-overview-at-a-glance"', dashboard)
        self.assertNotIn('href="/api/admin-overview-at-a-glance"', landing)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("stream_url", raw)

    def test_operator_start_check_is_visible_on_overview_and_raw_link_is_advanced_only(self):
        upsert_camera(
            self.db_path,
            camera_id="operator-start-offline",
            name="운영 시작 오프라인",
            location="unit",
            status="offline",
        )
        dashboard = self.html("/dashboard")
        developer = self.html("/developer")
        cameras = self.html("/cameras")
        start_check = self.get_json("/api/admin-operator-start-check")
        raw = json.dumps(start_check, ensure_ascii=False)
        checks_by_key = {check["key"]: check for check in start_check["checks"]}

        self.assertEqual(start_check["scope"], "admin_operator_start_check")
        self.assertEqual(start_check["normal_operator_page"], "/dashboard")
        self.assertEqual(start_check["raw_json_link_visible_only_on"], "/developer")
        self.assertTrue(start_check["policy"]["dashboard_renders_html_route_links_only"])
        self.assertFalse(start_check["policy"]["normal_operator_pages_show_raw_json_links"])
        self.assertFalse(start_check["policy"]["db_commands_rendered"])
        self.assertIn("camera_connection", checks_by_key)
        self.assertIn("event_workflow", checks_by_key)
        self.assertIn("session_check", checks_by_key)
        self.assertIn("model_readiness", checks_by_key)
        self.assertEqual(checks_by_key["camera_connection"]["route"], "/cameras")
        self.assertEqual(checks_by_key["event_workflow"]["route"], "/events?unresolved_only=1")
        self.assertEqual(checks_by_key["session_check"]["route"], "/session")
        self.assertEqual(checks_by_key["model_readiness"]["route"], "/model")
        self.assertFalse(checks_by_key["camera_connection"]["ok"])
        self.assertIn("offline 1대", checks_by_key["camera_connection"]["detail_ko"])

        self.assertIn("로그인 후 운영 시작 체크", dashboard)
        self.assertIn("<th>시작 체크</th><th>상태</th><th>확인 화면</th><th>운영자 행동</th><th>현재 근거</th>", dashboard)
        self.assertIn("<td>카메라 연결 상태</td>", dashboard)
        self.assertIn("<td>미해결 이벤트 처리</td>", dashboard)
        self.assertIn("<td>현재 세션 확인</td>", dashboard)
        self.assertIn("<td>모델 준비 상태</td>", dashboard)
        self.assertIn('href="/events?unresolved_only=1">/events?unresolved_only=1</a>', dashboard)
        self.assertNotIn('href="/api/admin-operator-start-check"', dashboard)
        self.assertNotIn('href="/api/admin-operator-start-check"', cameras)
        self.assertIn('href="/api/admin-operator-start-check"', developer)
        self.assertNotIn("sqlite3 -readonly local_storage/abc_road_cctv.db", dashboard)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("session_token", raw)
        self.assertNotIn("stream_url", raw)

    def test_auth_page_separates_login_forms_from_current_session_workflow(self):
        rendered = self.html("/auth")

        self.assertIn("인증/세션 페이지 분리", rendered)
        self.assertIn("이 화면은 로그인/회원가입 입력과 집계 확인만 담당합니다.", rendered)
        self.assertIn("현재 브라우저 세션의 유효성, 개별 세션 폐기, 서버 세션 폐기는 <code>/session</code> 별도 화면에서 처리합니다.", rendered)
        self.assertIn("<th>업무</th><th>사용 route</th><th>표시 범위</th>", rendered)
        self.assertIn('<td>로그인/회원가입 입력</td><td><a class="button" href="/auth">/auth</a></td><td>폼, 사용자 수, 세션 집계만 표시</td>', rendered)
        self.assertIn('<td>현재 세션 확인</td><td><a class="button" href="/session">/session</a></td><td>안전한 세션 ID/상태/시간과 폐기 버튼</td>', rendered)
        self.assertIn('<td>첫 화면 복귀</td><td><a class="button" href="/login?return_to=/dashboard">/login</a></td><td>비기술 사용자용 로그인/회원가입 선택</td>', rendered)
        self.assertIn('id="auth-login-form"', rendered)
        self.assertIn('id="auth-signup-form"', rendered)
        self.assertNotIn('href="/api/dashboard-state"', rendered)
        self.assertNotIn('href="/api/auth/status"', rendered)
        self.assertNotIn("sqlite3 -readonly local_storage/abc_road_cctv.db", rendered)
        self.assertNotIn("token_hash", rendered)
        self.assertNotIn("password_hash", rendered)

    def test_priority_zero_html_routes_are_live_pages_not_raw_api_shortcuts(self):
        required_routes = {
            "/": ("로그인 / 회원가입", 'data-page-route="/login"'),
            "/login": ("로그인 / 회원가입", 'data-page-route="/login"'),
            "/signup": ("로그인 / 회원가입", 'data-page-route="/signup"'),
            "/dashboard": ("관리자 개요", 'data-page-route="/dashboard"'),
            "/cameras": ("카메라 관리", 'data-page-route="/cameras"'),
            "/events": ("이벤트/처리 workflow", 'data-page-route="/events"'),
            "/auth": ("인증/세션 관리", 'data-page-route="/auth"'),
            "/model": ("모델/YOLO 상태", 'data-page-route="/model"'),
            "/settings": ("운영 설정", 'data-page-route="/settings"'),
            "/developer": ("고급/API/테스트", 'data-page-route="/developer"'),
            "/api-tools": ("고급/API/테스트", 'data-page-route="/developer"'),
            "/work-status": ("작업 현황", 'data-page-route="/work-status"'),
            "/db-guide": ("DB 확인 안내", 'data-page-route="/db-guide"'),
        }
        normal_operator_routes = ("/dashboard", "/cameras", "/events", "/auth", "/model", "/settings", "/work-status")

        rendered = {}
        for route, (title, marker) in required_routes.items():
            body = self.html(route)
            rendered[route] = body
            self.assertIn(title, body)
            self.assertIn(marker, body)
            self.assertIn('href="/dashboard"', body)
            self.assertIn('href="/cameras"', body)
            self.assertIn('href="/events"', body)

        self.assertIn("로컬 mock 로그인", rendered["/"])
        self.assertIn("로컬 mock 회원가입", rendered["/"])
        self.assertNotIn("카메라 수/온라인", rendered["/"])
        self.assertNotIn('href="/api/health"', rendered["/"])
        for route in normal_operator_routes:
            self.assertNotIn('href="/api/dashboard-state"', rendered[route])
            self.assertNotIn("sqlite3 -readonly local_storage/abc_road_cctv.db", rendered[route])
        for route in ("/dashboard", "/cameras", "/events", "/auth", "/model", "/settings"):
            self.assertNotIn('href="/api/summary"', rendered[route])
            self.assertNotIn('href="/api/status"', rendered[route])
        self.assertIn('href="/api/dashboard-state"', rendered["/developer"])
        self.assertIn('href="/api/summary"', rendered["/developer"])
        self.assertIn('href="/api/status"', rendered["/developer"])
        self.assertIn('href="/api/admin-html-contract"', rendered["/developer"])
        self.assertIn("sqlite3 -readonly local_storage/abc_road_cctv.db", rendered["/db-guide"])

    def test_admin_html_contract_summarizes_actual_rendered_pages(self):
        contract = self.get_json("/api/admin-html-contract")
        developer = self.html("/developer")
        dashboard = self.html("/dashboard")
        raw = json.dumps(contract, ensure_ascii=False)
        by_path = {row["path"]: row for row in contract["rendered_routes"]}

        self.assertTrue(contract["ok"])
        self.assertEqual(contract["scope"], "admin_html_contract")
        self.assertEqual(contract["first_screen"]["renders_as"], "/login")
        self.assertTrue(contract["first_screen"]["login_signup_first"])
        self.assertFalse(contract["first_screen"]["full_dashboard_first"])
        self.assertGreaterEqual(contract["summary"]["operator_page_count"], 8)
        self.assertEqual(contract["summary"]["developer_page_count"], 2)
        self.assertEqual(contract["summary"]["raw_json_links_page"], "/developer")
        self.assertEqual(contract["summary"]["db_guide_route"], "/db-guide")
        for path in ("/dashboard", "/cameras", "/events", "/auth", "/session", "/model", "/settings"):
            self.assertTrue(by_path[path]["ok"], path)
            self.assertTrue(by_path[path]["title_present"], path)
            self.assertTrue(by_path[path]["active_route_present"], path)
            self.assertFalse(by_path[path]["raw_api_links_allowed"], path)
            self.assertFalse(by_path[path]["db_read_only_commands_allowed"], path)
        self.assertNotIn("/developer", by_path)
        self.assertTrue(by_path["/db-guide"]["db_read_only_commands_allowed"])
        self.assertIn('href="/api/admin-html-contract"', developer)
        self.assertNotIn('href="/api/admin-html-contract"', dashboard)
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("session_token", raw)

    def test_admin_rendered_completion_evidence_is_developer_only_and_manager_safe(self):
        evidence = self.get_json("/api/admin-rendered-completion-evidence")
        developer = self.html("/developer")
        dashboard = self.html("/dashboard")
        cameras = self.html("/cameras")
        db_guide = self.html("/db-guide")
        raw = json.dumps(evidence, ensure_ascii=False)
        checks = {check["key"]: check for check in evidence["checks"]}

        self.assertTrue(evidence["ok"])
        self.assertEqual(evidence["scope"], "admin_rendered_completion_evidence")
        self.assertEqual(evidence["policy"]["source"], "actual_rendered_html_checks")
        self.assertFalse(evidence["policy"]["contains_rendered_html"])
        self.assertEqual(evidence["visible_surfaces"]["first_screen"], "/")
        self.assertEqual(evidence["visible_surfaces"]["overview"], "/dashboard")
        self.assertEqual(evidence["visible_surfaces"]["raw_json"], "/developer")
        self.assertEqual(evidence["visible_surfaces"]["db_guide"], "/db-guide")
        self.assertEqual(evidence["operator_failure_routes"], [])
        self.assertGreaterEqual(evidence["route_counts"]["render_checked"], 20)
        self.assertEqual(evidence["route_counts"]["render_failed"], 0)
        self.assertTrue(checks["login_signup_first_screen"]["ok"])
        self.assertTrue(checks["separate_operator_routes"]["ok"])
        self.assertTrue(checks["raw_api_developer_only"]["ok"])
        self.assertTrue(checks["db_commands_db_guide_only"]["ok"])
        self.assertTrue(checks["work_status_integrated_worker_wording"]["ok"])
        self.assertIn("9620 첫 화면은 로그인/회원가입", evidence["definition_of_done_ko"])

        self.assertIn('href="/api/admin-rendered-completion-evidence"', developer)
        self.assertNotIn('href="/api/admin-rendered-completion-evidence"', dashboard)
        self.assertNotIn('href="/api/admin-rendered-completion-evidence"', cameras)
        self.assertNotIn('href="/api/admin-rendered-completion-evidence"', db_guide)
        self.assertNotIn("<html", raw.lower())
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("session_token", raw)
        self.assertNotIn("stream_url", raw)

    def test_operator_pages_do_not_render_clickable_raw_api_links(self):
        operator_routes = (
            "/dashboard",
            "/cameras",
            "/events",
            "/operator-checklist",
            "/auth",
            "/session",
            "/model",
            "/settings",
        )

        for route in operator_routes:
            rendered = self.html(route)
            self.assertNotIn('href="/api/', rendered)
            self.assertNotIn("API raw JSON 링크", rendered)
            self.assertNotIn("curl -s http://127.0.0.1:9620/api", rendered)
            self.assertIn('href="/developer"', rendered)

        developer = self.html("/developer")
        self.assertIn("API raw JSON 링크", developer)
        self.assertIn('href="/api/health"', developer)
        self.assertIn('href="/api/dashboard-state"', developer)
        self.assertIn("curl -s http://127.0.0.1:9620/api", developer)

    def test_admin_top_navigation_uses_routes_not_hash_anchors(self):
        rendered = self.html("/dashboard")
        required_route_links = (
            'href="/dashboard"',
            'href="/cameras"',
            'href="/events"',
            'href="/auth"',
            'href="/model"',
            'href="/settings"',
            'href="/developer"',
            'href="/work-status"',
        )

        self.assertIn('aria-label="관리자 페이지"', rendered)
        for link in required_route_links:
            self.assertIn(link, rendered)
        self.assertNotIn('href="#overview"', rendered)
        self.assertNotIn('href="#cameras"', rendered)
        self.assertNotIn('href="#events"', rendered)
        self.assertNotIn('href="#api-tests"', rendered)

    def test_admin_pages_show_operator_handoff_between_separate_routes(self):
        route_expectations = {
            "/": ("운영자 handoff", "로그인 또는 회원가입", 'href="/dashboard"'),
            "/dashboard": ("운영자 handoff", "상태 요약 확인", 'href="/cameras"'),
            "/cameras": ("운영자 handoff", "카메라 연결 상태 확인", 'href="/events?unresolved_only=1"'),
            "/events": ("운영자 handoff", "new/acknowledged/resolved 처리", 'href="/session"'),
            "/developer": ("운영자 handoff", "고급/API smoke 확인", 'href="/dashboard"'),
            "/db-guide": ("운영자 handoff", "SQLite 읽기 전용 절차 확인", 'href="/dashboard"'),
            "/work-status": ("운영자 handoff", "9520 작업 현황 확인", 'href="/dashboard"'),
        }

        for route, expected_parts in route_expectations.items():
            rendered = self.html(route)
            self.assertIn('aria-label="운영자 handoff"', rendered)
            for expected in expected_parts:
                self.assertIn(expected, rendered)
            self.assertIn("이 route에서 끝내지 말고 다음 업무 화면으로 이어갑니다", rendered)

    def test_admin_pages_show_visible_route_flow_strip_without_raw_api_links(self):
        route_expectations = {
            "/": ("관리자 route 흐름", "로그인/회원가입", 'href="/dashboard"'),
            "/dashboard": ("관리자 route 흐름", "관리자 개요", 'href="/cameras"'),
            "/cameras": ("관리자 route 흐름", "카메라 관리", 'href="/cctv-live"'),
            "/events": ("관리자 route 흐름", "이벤트/처리", 'href="/operator-checklist"'),
            "/db-guide": ("관리자 route 흐름", "DB 확인", 'href="/work-status"'),
            "/work-status": ("관리자 route 흐름", "작업 현황", 'href="/developer"'),
            "/developer": ("관리자 route 흐름", "고급/API", 'href="/dashboard"'),
        }
        flow = self.get_json("/api/admin-route-flow")

        self.assertTrue(flow["policy"]["route_flow_strip_visible_on_all_admin_pages"])
        self.assertEqual(flow["visible_raw_link_page"], "/developer")
        for route, expected_parts in route_expectations.items():
            rendered = self.html(route)
            self.assertIn('aria-label="관리자 route 흐름"', rendered)
            for expected in expected_parts:
                self.assertIn(expected, rendered)
            if route != "/developer":
                self.assertNotIn('href="/api/admin-route-flow"', rendered)
                self.assertNotIn('href="/api/dashboard-state"', rendered)

    def test_admin_ui_uses_separate_pages_not_anchor_sections(self):
        required_pages = {
            "/dashboard": "관리자 개요",
            "/overview": "관리자 개요",
            "/cameras": "카메라 관리",
            "/events": "이벤트/처리 workflow",
            "/operator-checklist": "운영 체크리스트",
            "/auth": "인증/세션 관리",
            "/session": "현재 세션",
            "/model": "모델/YOLO 상태",
            "/settings": "운영 설정",
            "/developer": "고급/API/테스트",
            "/api-tools": "고급/API/테스트",
            "/signup": "로그인 / 회원가입",
            "/db-guide": "DB 확인 안내",
            "/db": "DB 확인 안내",
            "/database": "DB 확인 안내",
            "/database-guide": "DB 확인 안내",
            "/work-status": "작업 현황",
            "/logout": "로그아웃",
        }
        dashboard_html = self.html("/dashboard")

        for route, title in required_pages.items():
            rendered = self.html(route)
            self.assertIn(title, rendered)
            expected_active = (
                "/developer"
                if route == "/api-tools"
                else "/db-guide"
                if route in {"/db", "/database", "/database-guide", "/manager-db"}
                else "/dashboard"
                if route == "/overview"
                else route
            )
            self.assertIn(f'data-page-route="{expected_active}"', rendered)
            self.assertIn(f"현재 페이지: <code>{expected_active}</code>", rendered)
            self.assertRegex(rendered, f'href="{expected_active}"[^>]*aria-current="page"')
            self.assertIn('aria-label="현재 위치"', rendered)
            self.assertIn("<strong>", rendered)
            self.assertIn("관리자 페이지 이동 흐름", rendered)
            self.assertIn("이 페이지에서 할 일", rendered)
            self.assertIn('aria-label="현재 페이지 작업 안내"', rendered)
            self.assertIn('aria-label="현재 route 식별"', rendered)
            self.assertIn("현재 route 식별", rendered)
            self.assertIn("<th>브라우저 route</th><th>표준 관리자 route</th><th>분리 기준</th>", rendered)
            self.assertIn(f"<td><code>{expected_active}</code></td>", rendered)
            self.assertIn("같은 페이지 anchor가 아니라 서버가 렌더링하는 독립 HTML route", rendered)
            self.assertIn('aria-label="다중 페이지 분리 상태"', rendered)
            self.assertIn("다중 페이지 분리 상태", rendered)
            self.assertIn(f"현재 화면은 <code>{expected_active}</code> 독립 route로 렌더링됩니다.", rendered)
            self.assertIn("raw JSON 전용: <code>/developer</code>", rendered)
            self.assertIn("DB 읽기 전용 안내: <code>/db-guide</code>", rendered)
            self.assertIn('aria-label="운영자 핵심 메뉴"', rendered)
            self.assertIn('aria-label="매니저·고급 메뉴"', rendered)
            self.assertIn("운영자 핵심", rendered)
            self.assertIn("매니저·고급", rendered)
            self.assertIn("이전:", rendered)
            self.assertIn("다음:", rendered)
            self.assertIn('href="/dashboard"', rendered)
            self.assertIn('href="/cameras"', rendered)
            self.assertIn('href="/events"', rendered)
            self.assertIn('href="/operator-checklist"', rendered)
            self.assertIn('href="/auth"', rendered)
            self.assertIn('>인증/세션 관리</a>', rendered)
            self.assertIn('href="/session"', rendered)
            self.assertIn('href="/model"', rendered)
            self.assertIn('href="/developer"', rendered)
            self.assertIn('href="/db-guide"', rendered)
            self.assertIn('href="/work-status"', rendered)
            self.assertIn('href="/logout"', rendered)
            self.assertNotIn('href="#overview"', rendered)
            self.assertNotIn('href="#cameras"', rendered)
            self.assertNotIn('href="#api-tests"', rendered)

        self.assertIn("카메라 수/온라인", dashboard_html)
        self.assertIn("이벤트 수/신규/미해결", dashboard_html)
        self.assertIn("인증/세션 상태", dashboard_html)
        self.assertIn("탐지기/모델 준비", dashboard_html)
        self.assertIn("마지막 갱신 시각", dashboard_html)
        self.assertIn("서버 생성 시각 기준, 이후 30초마다 자동 갱신", dashboard_html)
        self.assertIn('id="overview-camera-count"', dashboard_html)
        self.assertIn('id="overview-event-count"', dashboard_html)
        self.assertIn('id="overview-auth-count"', dashboard_html)
        self.assertIn('id="overview-model-status"', dashboard_html)
        self.assertIn('id="overview-last-refresh"', dashboard_html)
        self.assertIn("async function refreshOverviewCards()", dashboard_html)
        self.assertIn("fetch('/api/dashboard-state'", dashboard_html)
        self.assertIn("setInterval(refreshOverviewCards, 30000)", dashboard_html)
        self.assertIn("자동 갱신됨", dashboard_html)
        self.assertIn("일반 운영 페이지에는 raw JSON API 버튼을 섞지 않고", dashboard_html)
        self.assertIn("접속 주소 안내", dashboard_html)
        self.assertIn("운영자는 제품 관리자 화면을 9620에서 사용합니다.", dashboard_html)
        self.assertIn("<td>제품 관리자 9620</td>", dashboard_html)
        self.assertIn("http://127.0.0.1:9620/", dashboard_html)
        self.assertIn("http://32.192.196.129:9620/", dashboard_html)
        self.assertIn("<td>작업 현황 9520</td>", dashboard_html)
        self.assertIn("http://127.0.0.1:9520/", dashboard_html)
        self.assertIn("http://32.192.196.129:9520/", dashboard_html)
        self.assertIn("API 원문과 curl smoke 링크는 이 표가 아니라 <code>/developer</code> 고급/API 전용 화면에서만 확인합니다.", dashboard_html)
        self.assertIn("운영 route 점검 순서", dashboard_html)
        self.assertIn("비기술 운영자가 로그인 후 별도 관리자 페이지를 어떤 순서로 열어야 하는지 요약합니다.", dashboard_html)
        self.assertIn("<th>순서</th><th>운영 페이지</th><th>경로</th><th>확인 내용</th>", dashboard_html)
        self.assertIn('<td>1</td><td>로그인/회원가입</td><td><a class="button" href="/login">/login</a></td><td>첫 화면에서 인증을 시작</td>', dashboard_html)
        self.assertIn('<td>4</td><td>CCTV 실시간 영상</td><td><a class="button" href="/cctv-live">/cctv-live</a></td><td>C920 수신 FPS, 지연, 중복 프레임 확인</td>', dashboard_html)
        self.assertIn('<td>5</td><td>이벤트/처리</td><td><a class="button" href="/events?unresolved_only=1">/events?unresolved_only=1</a></td><td>new -&gt; acknowledged -&gt; resolved 처리</td>', dashboard_html)
        self.assertIn("이 표는 HTML route만 제공하고 raw API, DB 조회 명령, 세션 원문은 표시하지 않습니다.", dashboard_html)
        self.assertIn("로그인 이후 추천 이동", dashboard_html)
        self.assertIn("처음 접속한 사용자가 로그인/회원가입 뒤 길게 스크롤하지 않고 업무별 페이지로 바로 이동하도록 안내합니다.", dashboard_html)
        self.assertIn("첫 사용 완료 체크", dashboard_html)
        self.assertIn("처음 들어온 운영자가 로그인/회원가입 후 이 개요 화면에서 바로 확인할 최소 업무입니다.", dashboard_html)
        self.assertIn("<th>완료 기준</th><th>확인 화면</th><th>운영자 판단</th>", dashboard_html)
        self.assertIn("<td>카메라 연결 상태 확인</td><td><a class=\"button\" href=\"/cameras\">카메라 관리</a></td><td>online, stale, offline 중 현재 상태를 확인</td>", dashboard_html)
        self.assertIn("<td>새 이벤트 처리 시작</td><td><a class=\"button\" href=\"/events?unresolved_only=1\">미해결 이벤트</a></td><td>new 이벤트를 acknowledged 후 resolved로 처리</td>", dashboard_html)
        self.assertIn("<td>현재 로그인 세션 확인</td><td><a class=\"button\" href=\"/session\">현재 세션</a></td><td>브라우저 세션이 유효한지 확인하고 필요 시 폐기</td>", dashboard_html)
        self.assertIn("<td>모델 준비 상태 확인</td><td><a class=\"button\" href=\"/model\">모델/YOLO</a></td><td>fallback 또는 실제 모델 준비 상태를 확인</td>", dashboard_html)
        self.assertIn("<th>상황</th><th>먼저 열 페이지</th><th>확인할 내용</th>", dashboard_html)
        self.assertIn("<td>처음 들어온 운영자</td><td><a class=\"button\" href=\"/dashboard\">관리자 개요</a></td><td>카메라 수, 신규/미해결 이벤트, 인증/세션, 모델 준비 상태</td>", dashboard_html)
        self.assertIn("<td>카메라 이상 의심</td><td><a class=\"button\" href=\"/cameras\">카메라 관리</a></td><td>online/stale/offline, heartbeat, probe/capture 요약</td>", dashboard_html)
        self.assertIn("<td>도로 위험 알림 처리</td><td><a class=\"button\" href=\"/events?unresolved_only=1\">미해결 이벤트</a></td><td>new 확인, acknowledged 처리, resolved 완료</td>", dashboard_html)
        self.assertIn("<td>계정/세션 확인</td><td><a class=\"button\" href=\"/session\">현재 세션</a></td><td>브라우저 세션 유효성, 활성 세션 수, 개별 폐기</td>", dashboard_html)
        self.assertIn("<td>매니저 DB 확인</td><td><a class=\"button\" href=\"/db-guide\">DB 확인 안내</a></td><td>SQLite 위치와 읽기 전용 조회 명령</td>", dashboard_html)
        self.assertIn("현재 주의 항목", dashboard_html)
        self.assertIn("관리자 개요에서 바로 확인해야 할 운영 항목", dashboard_html)
        self.assertIn("운영 우선 조치", dashboard_html)
        self.assertIn("현재 DB/API 상태를 운영자용으로 해석한 다음 행동입니다.", dashboard_html)
        self.assertIn("<th>우선순위</th><th>영역</th><th>운영 조치</th><th>이동</th>", dashboard_html)
        self.assertIn("관리자 페이지 열기", dashboard_html)
        self.assertIn("<th>영역</th><th>상태</th><th>요약</th><th>다음 화면</th>", dashboard_html)
        self.assertIn("<td>카메라</td>", dashboard_html)
        self.assertIn("카메라 관리 열기", dashboard_html)
        self.assertIn('href="/cameras"', dashboard_html)
        self.assertIn("<td>이벤트</td>", dashboard_html)
        self.assertIn("이벤트 처리 열기", dashboard_html)
        self.assertIn("<td>인증/세션</td>", dashboard_html)
        self.assertIn("현재 세션 확인", dashboard_html)
        self.assertIn('href="/session"', dashboard_html)
        self.assertIn("<td>모델/YOLO</td>", dashboard_html)
        self.assertIn("모델 상태 열기", dashboard_html)
        self.assertIn('href="/model"', dashboard_html)
        self.assertIn("<td>DB</td>", dashboard_html)
        self.assertIn("DB 확인 안내 열기", dashboard_html)
        self.assertIn('href="/db-guide"', dashboard_html)
        self.assertIn("각 버튼은 raw JSON이 아니라 별도 관리자 페이지로 이동합니다", dashboard_html)
        self.assertIn("페이지 구분: 일반 운영 화면", dashboard_html)
        self.assertIn("다중 페이지 전환 확인", dashboard_html)
        self.assertIn("<td>첫 화면 로그인/회원가입</td><td><code>/</code>, <code>/login</code>, <code>/signup</code>에서 로그인/회원가입 선택 후 <code>/dashboard</code>로 이동</td>", dashboard_html)
        self.assertIn("<td>운영 기능 별도 페이지</td><td><code>/cameras</code>, <code>/events</code>, <code>/auth</code>, <code>/model</code>, <code>/settings</code>를 독립 경로로 제공</td>", dashboard_html)
        self.assertIn("<td>raw JSON 격리</td><td>API 원문 링크는 <code>/developer</code>, <code>/api-tools</code>에서만 표시</td>", dashboard_html)
        self.assertIn("<td>DB 확인 안내</td><td><code>/db-guide</code>에서 SQLite 위치와 읽기 전용 조회 명령 제공</td>", dashboard_html)
        self.assertIn("<td>작업 현황 분리</td><td><code>/work-status</code>에서 9520 작업 현황 링크와 통합 작업/자동 검증 설명 제공</td>", dashboard_html)
        self.assertIn("필수 페이지 점검", dashboard_html)
        self.assertIn("관리자 첫 화면은 <code>/</code> 로그인/회원가입이고", dashboard_html)
        self.assertIn("<td>시작</td><td><code>/</code>, <code>/login</code>, <code>/signup</code></td><td>로그인/회원가입 선택 먼저 표시</td>", dashboard_html)
        self.assertIn("<td>운영</td><td><code>/dashboard</code>, <code>/cameras</code>, <code>/events</code>, <code>/auth</code>, <code>/session</code>, <code>/model</code>, <code>/settings</code></td><td>업무별 별도 화면과 한국어 제목 제공</td>", dashboard_html)
        self.assertIn("<td>고급</td><td><code>/developer</code>, <code>/api-tools</code></td><td>raw JSON, curl, smoke 링크 전용</td>", dashboard_html)
        self.assertIn("<td>매니저</td><td><code>/db-guide</code>, <code>/work-status</code></td><td>DB 읽기 전용 확인과 9520 작업 현황 분리</td>", dashboard_html)
        self.assertIn("비기술 사용자 완료 조건", dashboard_html)
        self.assertIn("9620을 처음 열면 로그인/회원가입을 먼저 보고", dashboard_html)
        self.assertIn("운영자는 카메라 관리와 이벤트/처리 페이지를 별도 화면으로 이동해 사용", dashboard_html)
        self.assertIn("raw JSON과 curl 예시는 고급/API 페이지에만 있습니다", dashboard_html)
        self.assertIn("DB 확인 안내 페이지의 읽기 전용 명령만 사용", dashboard_html)
        self.assertIn("페이지 역할 안내", dashboard_html)
        self.assertIn("첫 화면은 로그인/회원가입", dashboard_html)
        self.assertIn("<td>카메라 관리</td><td><code>/cameras</code></td><td>카메라 online/stale/offline 및 capture/probe 상태 확인</td>", dashboard_html)
        self.assertIn("<td>이벤트/처리</td><td><code>/events</code></td><td>신규 위험 이벤트 확인, acknowledged 처리, resolved 완료</td>", dashboard_html)
        self.assertIn("<td>인증/세션</td><td><code>/auth</code>, <code>/session</code></td><td>로컬 mock 사용자/세션 수와 브라우저 세션 상태 확인</td>", dashboard_html)
        self.assertIn("<td>모델/YOLO</td><td><code>/model</code></td><td>YOLO 설정 여부와 fallback detector 준비 상태 확인</td>", dashboard_html)
        self.assertIn("<td>DB 확인 안내</td><td><code>/db-guide</code></td><td>매니저용 SQLite 위치와 읽기 전용 조회 명령 확인</td>", dashboard_html)
        self.assertIn("<td>작업 현황</td><td><code>/work-status</code></td><td>9520 작업 현황 링크와 통합 작업/자동 검증 요약 확인</td>", dashboard_html)
        self.assertIn("<td>고급/API</td><td><code>/developer</code>, <code>/api-tools</code></td><td>개발자 전용 raw JSON, curl, smoke 링크 확인</td>", dashboard_html)
        self.assertIn("페이지 바로가기", dashboard_html)
        self.assertIn("운영자는 필요한 작업 화면으로 직접 이동합니다", dashboard_html)
        self.assertIn('id="overview-page-jump"', dashboard_html)
        self.assertIn('for="overview-page-jump-select">페이지 찾기</label>', dashboard_html)
        self.assertIn('<option value="/dashboard" selected>관리자 개요 - /dashboard</option>', dashboard_html)
        self.assertIn('<option value="/overview">관리자 개요 별칭 - /overview</option>', dashboard_html)
        self.assertIn('<option value="/events">이벤트/처리 - /events</option>', dashboard_html)
        self.assertIn('<option value="/db-guide">DB 확인 안내 - /db-guide</option>', dashboard_html)
        self.assertIn("목적에 맞는 별도 관리자 페이지로 바로 이동합니다", dashboard_html)
        self.assertIn("Priority 0 완료 상태", dashboard_html)
        self.assertIn("관리자 UI 전환 요구사항을 일반 운영 화면에서 요약합니다.", dashboard_html)
        self.assertIn("현재 전체 상태: <strong>통과</strong>", dashboard_html)
        self.assertIn("<th>항목</th><th>경로</th><th>상태</th><th>운영자 확인 내용</th>", dashboard_html)
        self.assertIn("<td>첫 화면 로그인/회원가입</td><td><code>/</code></td><td>통과</td>", dashboard_html)
        self.assertIn("<td>관리자 기능 별도 페이지</td><td><code>/dashboard, /cameras, /cctv-live, /events, /auth, /model, /settings</code></td><td>통과</td>", dashboard_html)
        self.assertIn("<td>고급/API 격리</td><td><code>/developer</code></td><td>통과</td>", dashboard_html)
        self.assertIn("<td>DB 확인 안내</td><td><code>/db-guide</code></td><td>통과</td>", dashboard_html)
        self.assertIn("<td>작업 현황 분리</td><td><code>/work-status</code></td><td>통과</td>", dashboard_html)
        self.assertIn("세부 raw 점검과 curl 링크는 고급/API 화면에만 있습니다", dashboard_html)
        self.assertIn("관리자 UI live readiness", dashboard_html)
        self.assertIn("운영자용 요약입니다. raw JSON 링크 없이 로그인-first, 별도 페이지, DB 안내, 작업 현황 분리 상태만 보여줍니다.", dashboard_html)
        self.assertIn("<div class=\"label\">전체 상태</div><div class=\"metric\">통과</div>", dashboard_html)
        self.assertIn("<div class=\"label\">첫 화면</div><div class=\"metric\">로그인/회원가입</div>", dashboard_html)
        self.assertIn("<div class=\"label\">렌더 점검</div>", dashboard_html)
        self.assertIn("<div class=\"label\">고급/API 경계</div><div class=\"metric\">분리</div>", dashboard_html)
        self.assertIn("<th>주요 운영 페이지</th><th>경로</th>", dashboard_html)
        self.assertIn("<td>관리자 개요</td><td><code>/dashboard</code></td>", dashboard_html)
        self.assertIn("<td>카메라 관리</td><td><code>/cameras</code></td>", dashboard_html)
        self.assertIn("<td>이벤트/처리 workflow</td><td><code>/events</code></td>", dashboard_html)
        self.assertIn("9620 첫 화면에서 로그인/회원가입 후 관리자 개요, 카메라 관리, 이벤트/처리 순서로 확인합니다.", dashboard_html)
        self.assertIn('href="/cameras"', dashboard_html)
        self.assertIn('href="/events"', dashboard_html)
        self.assertIn('href="/operator-checklist"', dashboard_html)
        self.assertIn('href="/session"', dashboard_html)
        self.assertIn('href="/db-guide"', dashboard_html)
        self.assertIn("DB 확인 안내", dashboard_html)
        self.assertIn('href="/work-status"', dashboard_html)
        self.assertIn("빠른 점검 순서", dashboard_html)
        self.assertIn("비전문 운영자는 아래 순서대로 별도 페이지를 열어 확인합니다", dashboard_html)
        self.assertIn("<th>순서</th><th>확인</th><th>이동</th>", dashboard_html)
        self.assertIn("<td>1</td><td>로그인/회원가입 후 관리자 개요 진입</td>", dashboard_html)
        self.assertIn('href="/login">로그인 화면</a>', dashboard_html)
        self.assertIn("<td>2</td><td>카메라 online/stale/offline 상태 확인</td>", dashboard_html)
        self.assertIn('href="/cameras">카메라 관리</a>', dashboard_html)
        self.assertIn("<td>3</td><td>신규/미해결 이벤트 처리</td>", dashboard_html)
        self.assertIn('href="/events?unresolved_only=1">미해결 이벤트</a>', dashboard_html)
        self.assertIn("<td>4</td><td>현재 브라우저 세션과 서버 세션 상태 확인</td>", dashboard_html)
        self.assertIn('href="/session">현재 세션</a>', dashboard_html)
        self.assertIn("<td>5</td><td>모델/YOLO 준비 상태 확인</td>", dashboard_html)
        self.assertIn('href="/model">모델/YOLO</a>', dashboard_html)
        self.assertIn("<td>6</td><td>필요할 때만 DB 읽기 전용 확인 절차 확인</td>", dashboard_html)
        self.assertIn('href="/db-guide">DB 확인 안내</a>', dashboard_html)
        self.assertIn("세션 빠른 작업", dashboard_html)
        self.assertIn("로그인 직후 현재 브라우저 세션이 유효한지 확인", dashboard_html)
        self.assertIn("서버 세션 폐기 또는 브라우저 로그아웃", dashboard_html)
        self.assertIn("세션 원문과 인증 검증값을 표시하지 않습니다", dashboard_html)
        self.assertIn('href="/session">현재 세션 확인</a>', dashboard_html)
        self.assertIn('href="/auth">로그인/회원가입 관리</a>', dashboard_html)
        self.assertIn('href="/logout">브라우저 로그아웃</a>', dashboard_html)
        self.assertNotIn('href="/api/health"', dashboard_html)

    def test_priority_zero_acceptance_api_is_developer_only_and_privacy_safe(self):
        acceptance = self.get_json("/api/admin-priority-zero-acceptance")
        developer = self.html("/developer")
        dashboard = self.html("/dashboard")
        cameras = self.html("/cameras")
        events = self.html("/events")
        raw = json.dumps(acceptance, ensure_ascii=False)

        self.assertEqual(acceptance["scope"], "admin_priority_zero_acceptance")
        self.assertTrue(acceptance["ok"])
        self.assertEqual(acceptance["visible_raw_link_page"], "/developer")
        self.assertFalse(acceptance["normal_operator_pages_render_this_link"])
        self.assertIn("첫 화면 로그인/회원가입", [check["item"] for check in acceptance["checks"]])
        self.assertIn("관리자 기능 별도 페이지", [check["item"] for check in acceptance["checks"]])
        self.assertIn("고급/API raw JSON 격리", [check["item"] for check in acceptance["checks"]])
        self.assertIn("DB 확인 안내", [check["item"] for check in acceptance["checks"]])
        self.assertIn("작업 현황 분리", [check["item"] for check in acceptance["checks"]])
        self.assertIn("9620 첫 화면은 로그인/회원가입", acceptance["definition_of_done"]["nontechnical_first_screen"])
        self.assertIn('href="/api/admin-priority-zero-acceptance"', developer)
        self.assertNotIn('href="/api/admin-priority-zero-acceptance"', dashboard)
        self.assertNotIn('href="/api/admin-priority-zero-acceptance"', cameras)
        self.assertNotIn('href="/api/admin-priority-zero-acceptance"', events)
        self.assertNotIn("session_token", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("stream_url", raw)

    def test_admin_page_task_guidance_is_visible_without_raw_links(self):
        guide = self.get_json("/api/admin-page-guide")
        pages = {page["path"]: page for page in guide["pages"]}

        self.assertEqual(guide["scope"], "admin_page_task_guidance")
        self.assertTrue(guide["visible_on_all_admin_pages"])
        self.assertEqual(guide["raw_json_link_visible_only_on"], "/developer")
        self.assertEqual(guide["aliases"]["/overview"], "/dashboard")
        self.assertEqual(pages["/dashboard"]["audience"], "일반 운영자")
        self.assertEqual(pages["/dashboard"]["next_path"], "/cameras")
        self.assertEqual(pages["/cameras"]["next_path"], "/cctv-register")
        self.assertEqual(pages["/cctv-register"]["next_path"], "/cctv-live")
        self.assertEqual(pages["/cctv-live"]["next_path"], "/events")
        self.assertEqual(pages["/developer"]["audience"], "개발자/매니저")
        raw = json.dumps(guide, ensure_ascii=False)
        self.assertNotIn("session_token", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)

        dashboard = self.html("/dashboard")
        cameras = self.html("/cameras")
        developer = self.html("/developer")
        self.assertIn("대상: 일반 운영자 / 현재 route: <code>/dashboard</code>", dashboard)
        self.assertIn("카메라, 이벤트, 인증, 모델 상태를 한눈에 보고 주의 항목을 먼저 엽니다.", dashboard)
        self.assertIn('href="/cameras">다음 추천: 카메라 관리</a>', dashboard)
        self.assertIn("대상: 카메라 담당 / 현재 route: <code>/cameras</code>", cameras)
        self.assertIn("카메라 online/stale/offline, heartbeat, probe/capture 상태를 확인합니다.", cameras)
        self.assertIn("한 대 카메라 개발 점검", cameras)
        self.assertIn("현재 운영 기준은 연결된 카메라 1대입니다.", cameras)
        self.assertIn("python3 scripts/camera_sender.py --server-url http://127.0.0.1:9620 --camera-id laptop-cam-1 --dev-camera-check", cameras)
        self.assertIn("등록, probe, 개발용 1프레임 캡처, heartbeat, probe-report", cameras)
        self.assertIn("<th>단계</th><th>화면에서 확인할 결과</th><th>비공개 유지 항목</th>", cameras)
        self.assertIn("connection 상태가 probe_ready 또는 capture_ready로 갱신", cameras)
        self.assertIn("Windows 카메라가 WSL에 직접 보이지 않으면", cameras)
        self.assertIn("<code>--windows-dshow</code>", cameras)
        self.assertIn('href="/cctv-register">다음 추천: CCTV 등록·지도 선택</a>', cameras)
        self.assertIn('href="/api/admin-page-guide"', developer)
        self.assertNotIn('href="/api/admin-page-guide"', dashboard)
        self.assertNotIn('href="/api/admin-page-guide"', cameras)
        self.assertNotIn('href="/api/cameras/probe-report"', cameras)
        self.assertNotIn("local_storage/camera_frames", cameras)
        self.assertNotIn("/home/jjy_laptop", cameras)
        self.assertNotIn("token_hash", cameras)
        self.assertNotIn("password_hash", cameras)

    def test_admin_route_flow_api_is_developer_only_and_privacy_safe(self):
        flow = self.get_json("/api/admin-route-flow")
        raw = json.dumps(flow, ensure_ascii=False)
        by_path = {route["path"]: route for route in flow["routes"]}
        developer = self.html("/developer")
        dashboard = self.html("/dashboard")
        cameras = self.html("/cameras")
        landing = self.html("/")

        self.assertEqual(flow["scope"], "admin_route_flow")
        self.assertTrue(flow["visible_on_all_admin_pages"])
        self.assertEqual(flow["visible_raw_link_page"], "/developer")
        self.assertEqual(flow["first_route"], "/login")
        self.assertEqual(flow["post_login_route"], "/dashboard")
        self.assertEqual(flow["route_count"], 14)
        self.assertTrue(flow["policy"]["login_signup_first"])
        self.assertTrue(flow["policy"]["separate_pages"])
        self.assertEqual(flow["policy"]["raw_json_links_visible_only_on"], "/developer")
        self.assertEqual(flow["policy"]["db_commands_visible_only_on"], "/db-guide")
        self.assertEqual(by_path["/login"]["next_path"], "/dashboard")
        self.assertEqual(by_path["/dashboard"]["previous_path"], "/login")
        self.assertEqual(by_path["/dashboard"]["next_path"], "/cameras")
        self.assertEqual(by_path["/events"]["next_path"], "/operator-checklist")
        self.assertEqual(by_path["/db-guide"]["next_path"], "/work-status")
        self.assertEqual(by_path["/developer"]["next_path"], "/login")
        self.assertFalse(by_path["/dashboard"]["raw_json_links_allowed"])
        self.assertFalse(by_path["/dashboard"]["db_read_only_commands_allowed"])
        self.assertTrue(by_path["/developer"]["raw_json_links_allowed"])
        self.assertTrue(by_path["/db-guide"]["db_read_only_commands_allowed"])
        self.assertIn("관리자 route flow", developer)
        self.assertIn('href="/api/admin-route-flow"', developer)
        self.assertIn("<th>순서</th><th>경로</th><th>제목</th><th>이전</th><th>다음</th><th>그룹</th>", developer)
        self.assertIn("<td>2</td><td><code>/dashboard</code></td><td>관리자 개요</td><td><code>/login</code></td><td><code>/cameras</code></td><td>operator</td>", developer)
        self.assertNotIn('href="/api/admin-route-flow"', dashboard)
        self.assertNotIn('href="/api/admin-route-flow"', cameras)
        self.assertNotIn('href="/api/admin-route-flow"', landing)
        self.assertNotIn("session_token", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("stream_url", raw)
        self.assertNotIn("/home/jjy_laptop", raw)

    def test_admin_user_journey_api_is_developer_only_and_privacy_safe(self):
        journey = self.get_json("/api/admin-user-journey")
        developer = self.html("/developer")
        dashboard = self.html("/dashboard")
        landing = self.html("/")
        raw = json.dumps(journey, ensure_ascii=False)
        by_role = {item["role"]: item for item in journey["journeys"]}

        self.assertEqual(journey["scope"], "admin_user_journey")
        self.assertEqual(journey["first_screen"], "/")
        self.assertEqual(journey["first_screen_title"], "로그인/회원가입")
        self.assertEqual(journey["post_login_default"], "/dashboard")
        self.assertTrue(journey["policy"]["login_signup_first"])
        self.assertTrue(journey["policy"]["separate_pages"])
        self.assertEqual(journey["policy"]["raw_json_links_visible_only_on"], "/developer")
        self.assertEqual(by_role["일반 운영자"]["start_route"], "/dashboard")
        self.assertIn("/cameras", by_role["일반 운영자"]["next_routes"])
        self.assertEqual(by_role["카메라 담당"]["start_route"], "/cameras")
        self.assertEqual(by_role["이벤트 담당"]["start_route"], "/events")
        self.assertEqual(by_role["계정 담당"]["start_route"], "/session")
        self.assertEqual(by_role["매니저"]["start_route"], "/db-guide")
        self.assertIn('href="/api/admin-user-journey"', developer)
        self.assertNotIn('href="/api/admin-user-journey"', dashboard)
        self.assertNotIn('href="/api/admin-user-journey"', landing)
        self.assertNotIn("session_token", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("/home/", raw)

    def test_admin_pages_render_visible_boundary_policy_by_page_group(self):
        landing = self.html("/")
        dashboard = self.html("/dashboard")
        cameras = self.html("/cameras")
        developer = self.html("/developer")
        db_guide = self.html("/db-guide")
        work_status = self.html("/work-status")

        for rendered in (landing, dashboard, cameras, developer, db_guide, work_status):
            self.assertIn('aria-label="페이지 경계 정책"', rendered)
            self.assertIn("페이지 경계 정책", rendered)

        self.assertIn("인증 시작 화면입니다. 대시보드 본문, raw API 링크, DB 조회 명령을 먼저 표시하지 않습니다.", landing)
        self.assertIn("허용 표시: 로그인/회원가입 및 안전한 관리자 route 이동", landing)
        self.assertIn("일반 운영 화면입니다. raw API 링크와 DB 직접 조회 명령은 숨기고 업무별 관리자 화면만 표시합니다.", dashboard)
        self.assertIn("허용 표시: 카메라, 이벤트, 인증, 세션, 모델, 설정 운영", dashboard)
        self.assertIn("일반 운영 화면입니다. raw API 링크와 DB 직접 조회 명령은 숨기고 업무별 관리자 화면만 표시합니다.", cameras)
        self.assertIn("고급/API 전용 화면입니다. raw JSON 링크, curl, smoke 점검은 이 페이지에서만 확인합니다.", developer)
        self.assertIn("허용 표시: API 원문 링크와 개발자 점검", developer)
        self.assertIn("매니저 DB 확인 화면입니다. SQLite 위치와 읽기 전용 명령만 표시하고 행 값과 인증 검증값은 표시하지 않습니다.", db_guide)
        self.assertIn("허용 표시: sqlite3 -readonly, mode=ro, PRAGMA query_only 안내", db_guide)
        self.assertIn("작업 현황 화면입니다. 9520 현황 링크와 통합 작업/자동 검증 설명만 표시합니다.", work_status)
        self.assertIn("허용 표시: 프로젝트 상태, 비용 상태, 작업자 요약", work_status)
        self.assertNotIn('href="/api/health"', dashboard)
        self.assertNotIn("sqlite3 -readonly local_storage/abc_road_cctv.db", dashboard)

    def test_admin_pages_explain_9620_product_ui_separate_from_9520_work_status(self):
        pages = {
            "/": "이 화면에서 로그인 또는 회원가입을 먼저 선택",
            "/dashboard": "로그인 후 이 별도 관리자 페이지에서 업무 처리",
            "/cameras": "로그인 후 이 별도 관리자 페이지에서 업무 처리",
            "/developer": "로그인 후 이 별도 관리자 페이지에서 업무 처리",
            "/work-status": "로그인 후 이 별도 관리자 페이지에서 업무 처리",
        }

        for route, expected_first_step in pages.items():
            rendered = self.html(route)
            self.assertIn('aria-label="9620 관리자 화면 안내"', rendered)
            self.assertIn("9620 관리자 화면 안내", rendered)
            self.assertIn("9620은 제품 관리자 UI, 9520은 작업 현황 UI입니다.", rendered)
            self.assertIn("<th>화면</th><th>역할</th><th>첫 동작</th>", rendered)
            self.assertIn("<td>9620 관리자</td><td>로그인/회원가입, 카메라, 이벤트, 인증, 모델, DB 안내</td>", rendered)
            self.assertIn("<td>9520 작업 현황</td><td>작업자, 비용, Codex 사용량, 장기 실행 상태</td>", rendered)
            self.assertIn(expected_first_step, rendered)
            self.assertIn("일반 운영자는 업무별 관리자 route를 사용하고, raw JSON은 고급/API에서만 확인합니다.", rendered)

        for route in ("/", "/dashboard", "/cameras", "/work-status"):
            rendered = self.html(route)
            self.assertNotIn('href="/api/dashboard-state"', rendered)
            self.assertNotIn('href="/api/status"', rendered)
        self.assertIn('href="/api/dashboard-state"', self.html("/developer"))

    def test_admin_top_nav_splits_operator_manager_and_advanced_pages(self):
        normal_pages = {
            "/dashboard": "관리자 개요",
            "/cameras": "카메라 관리",
            "/events": "이벤트/처리",
        }
        manager_html = self.html("/db-guide")
        developer_html = self.html("/developer")

        for route, label in normal_pages.items():
            rendered = self.html(route)
            self.assertIn('aria-label="운영자 핵심 메뉴"', rendered)
            self.assertIn('aria-label="매니저·고급 메뉴"', rendered)
            self.assertIn("운영자 핵심", rendered)
            self.assertIn("매니저·고급", rendered)
            self.assertIn(f'href="{route}"', rendered)
            self.assertIn(f'aria-current="page">{label}</a>', rendered)
            self.assertIn('href="/db-guide">DB 확인</a>', rendered)
            self.assertIn('href="/work-status">작업 현황</a>', rendered)
            self.assertIn('href="/developer" title="고급/API/테스트">고급/API</a>', rendered)
            self.assertNotIn('href="/api/health"', rendered)
            self.assertNotIn('href="/api/dashboard-state"', rendered)
            self.assertNotIn("sqlite3 -readonly local_storage/abc_road_cctv.db", rendered)

        self.assertIn('href="/db-guide" aria-current="page">DB 확인</a>', manager_html)
        self.assertIn("매니저 DB 확인 화면입니다.", manager_html)
        self.assertIn("sqlite3 -readonly local_storage/abc_road_cctv.db", manager_html)
        self.assertNotIn('href="/api/dashboard-state"', manager_html)

        self.assertIn('href="/developer" title="고급/API/테스트" aria-current="page">고급/API</a>', developer_html)
        self.assertIn('href="/events" title="이벤트/처리 workflow">이벤트/처리</a>', developer_html)
        self.assertIn('href="/model" title="모델/YOLO 상태">모델/YOLO</a>', developer_html)
        self.assertIn("API raw JSON 링크", developer_html)
        self.assertIn('href="/api/health"', developer_html)
        self.assertIn('href="/api/dashboard-state"', developer_html)

    def test_admin_first_screen_contract_api_matches_visible_landing_policy(self):
        contract = self.get_json("/api/admin-first-screen")
        landing = self.html("/")
        developer = self.html("/developer")
        raw = json.dumps(contract, ensure_ascii=False)

        self.assertTrue(contract["ok"])
        self.assertEqual(contract["scope"], "admin_first_screen_contract")
        self.assertEqual(contract["first_screen"]["path"], "/")
        self.assertEqual(contract["first_screen"]["renders_as"], "/login")
        self.assertEqual(contract["first_screen"]["required_visible_choices"], ["로그인", "회원가입"])
        self.assertTrue(contract["first_screen"]["must_not_render_full_dashboard_first"])
        self.assertEqual(contract["success_flow"]["default_route"], "/dashboard")
        self.assertIn("/dashboard", contract["route_boundary"]["normal_operator_routes"])
        self.assertEqual(contract["route_boundary"]["raw_json_links_allowed_only_on"], "/developer")
        self.assertIn("첫 화면 계약", landing)
        self.assertIn("성공 후 기본 목적지는 <code>/dashboard</code>입니다.", landing)
        self.assertNotIn('href="/api/admin-first-screen"', landing)
        self.assertIn('href="/api/admin-first-screen"', developer)
        self.assertNotIn("session_token", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("/home/", raw)

    def test_admin_source_no_long_anchor_dashboard_regression(self):
        source = (Path(__file__).resolve().parents[1] / "app" / "server.py").read_text(encoding="utf-8")

        self.assertIn("def render_dashboard(db_path: Path) -> bytes:", source)
        self.assertIn('return render_admin_page(db_path, "/dashboard")', source)
        self.assertNotIn('href="#overview"', source)
        self.assertNotIn('href="#cameras"', source)
        self.assertNotIn('href="#api-tests"', source)
        self.assertNotIn('class="section-nav"', source)

    def test_admin_protected_pages_have_login_first_client_gate(self):
        protected_pages = [
            "/dashboard",
            "/cameras",
            "/events",
            "/operator-checklist",
            "/auth",
            "/session",
            "/model",
            "/settings",
            "/developer",
            "/db-guide",
            "/work-status",
        ]
        for route in protected_pages:
            rendered = self.html(route)
            self.assertIn("className = 'auth-gate'", rendered)
            self.assertIn("로그인/회원가입 먼저 진행합니다", rendered)
            self.assertIn("abcRoadCctvSessionToken", rendered)
            self.assertIn("abcRoadSessionToken", rendered)
            self.assertIn("const returnTo = encodeURIComponent(window.location.pathname + window.location.search)", rendered)
            self.assertIn("window.location.href = `/login?return_to=${returnTo}`", rendered)
            self.assertNotIn("session_token", rendered)
            self.assertNotIn("token_hash", rendered)
            self.assertNotIn("password_hash", rendered)

        self.assertNotIn("className = 'auth-gate'", self.html("/login"))
        self.assertNotIn("className = 'auth-gate'", self.html("/signup"))
        self.assertNotIn("className = 'auth-gate'", self.html("/logout"))

    def test_current_session_page_checks_browser_local_mock_session_safely(self):
        rendered = self.html("/session")

        self.assertIn("현재 세션", rendered)
        self.assertIn("페이지 구분: 일반 운영 화면", rendered)
        self.assertIn("로그인/회원가입 후 이 브라우저가 가진 로컬 mock 세션", rendered)
        self.assertIn("내 활성 세션: <span id=\"session-active-count\">0</span> / 전체: <span id=\"session-total-count\">0</span>", rendered)
        self.assertIn("진단: <span id=\"session-diagnostic-state\">대기</span>", rendered)
        self.assertIn("id=\"session-refresh-button\"", rendered)
        self.assertIn("id=\"session-server-logout-button\"", rendered)
        self.assertIn("id=\"session-server-logout-all-button\"", rendered)
        self.assertIn("현재 서버 세션 폐기", rendered)
        self.assertIn("내 모든 서버 세션 폐기", rendered)
        self.assertIn("세션 조치 기준", rendered)
        self.assertIn("현재 브라우저를 더 쓰지 않음", rendered)
        self.assertIn("현재 서버 세션을 폐기하고 브라우저 저장값 삭제", rendered)
        self.assertIn("다른 장치의 활성 세션이 남아 있음", rendered)
        self.assertIn("내 세션 목록에서 해당 ID만 개별 폐기", rendered)
        self.assertIn("모든 장치에서 다시 로그인해야 함", rendered)
        self.assertIn("내 계정의 활성 서버 세션을 한 번에 폐기", rendered)
        self.assertIn("세션이 만료/폐기 완료 상태", rendered)
        self.assertIn("추가 조치 없이 읽기 전용으로 확인", rendered)
        self.assertIn("세션 상태가 불명확함", rendered)
        self.assertIn("세션 다시 확인 후 필요 시 로그인 화면으로 복귀", rendered)
        self.assertIn("내 세션 목록", rendered)
        self.assertIn("<th>현재 브라우저</th>", rendered)
        self.assertIn("현재 브라우저 세션은 별도 표시", rendered)
        self.assertIn('id="session-list-body"', rendered)
        self.assertIn("data-session-id", rendered)
        self.assertIn("revokeListedSession", rendered)
        self.assertIn("const currentLabel = item.is_current_session ? '현재 세션' : '다른 세션';", rendered)
        self.assertIn("폐기 가능", rendered)
        self.assertIn("폐기 완료/만료", rendered)
        self.assertIn("localStorage.getItem('abcRoadCctvSessionToken') || localStorage.getItem('abcRoadSessionToken')", rendered)
        self.assertIn("async function refreshSessionDiagnostic(token)", rendered)
        self.assertIn("fetch('/api/auth/session-check'", rendered)
        self.assertIn("data.authenticated ? '세션 유효' : (data.reason_label || '로그인 필요')", rendered)
        self.assertIn("fetch('/api/auth/sessions'", rendered)
        self.assertIn("fetch('/api/auth/logout'", rendered)
        self.assertIn("async function revokeAllServerSessions()", rendered)
        self.assertIn("fetch('/api/auth/logout-all'", rendered)
        self.assertIn("모든 세션 폐기됨", rendered)
        self.assertIn("fetch('/api/auth/sessions/revoke'", rendered)
        self.assertIn("method: 'DELETE'", rendered)
        self.assertIn("Authorization: `Bearer ${token}`", rendered)
        self.assertIn("localStorage.removeItem('abcRoadCctvSessionToken')", rendered)
        self.assertIn("localStorage.removeItem('abcRoadSessionToken')", rendered)
        self.assertIn("폐기됨", rendered)
        self.assertIn("브라우저 로그아웃", rendered)
        self.assertIn('href="/logout"', rendered)
        self.assertIn("표시 제한", rendered)
        self.assertNotIn('href="/api/health"', rendered)
        self.assertNotIn("session_token", rendered)
        self.assertNotIn("token_hash", rendered)
        self.assertNotIn("password_hash", rendered)
        self.assertNotIn("token hash", rendered)
        self.assertNotIn("password hash", rendered)

    def test_logout_page_clears_local_mock_token_without_exposing_secrets(self):
        rendered = self.html("/logout")

        self.assertIn("로그아웃", rendered)
        self.assertIn("페이지 구분: 로그인/회원가입", rendered)
        self.assertIn("localStorage.removeItem('abcRoadSessionToken')", rendered)
        self.assertIn("localStorage.removeItem('abcRoadCctvSessionToken')", rendered)
        self.assertIn("id=\"logout-server-result\"", rendered)
        self.assertIn("id=\"logout-server-retry\"", rendered)
        self.assertIn("서버 세션 폐기 결과", rendered)
        self.assertIn("서버 세션 폐기 다시 시도", rendered)
        self.assertIn("revokeLogoutPageServerSession", rendered)
        self.assertIn("fetch('/api/auth/logout'", rendered)
        self.assertIn("method: 'DELETE'", rendered)
        self.assertIn("Authorization: `Bearer ${token}`", rendered)
        self.assertIn("서버 세션 폐기 완료", rendered)
        self.assertIn("저장된 브라우저 세션 없음", rendered)
        self.assertIn('href="/login"', rendered)
        self.assertIn('href="/dashboard"', rendered)
        self.assertIn("인증 검증값", rendered)
        self.assertNotIn("/api/dashboard-state", rendered)
        self.assertNotIn("session_token", rendered)
        self.assertNotIn("token_hash", rendered)
        self.assertNotIn("password_hash", rendered)
        self.assertNotIn("token hash", rendered)
        self.assertNotIn("password hash", rendered)

    def test_admin_auth_js_accepts_landing_session_storage_key(self):
        rendered = self.html("/auth")

        self.assertIn("localStorage.getItem('abcRoadCctvSessionToken') || localStorage.getItem('abcRoadSessionToken')", rendered)
        self.assertIn("localStorage.setItem('abcRoadCctvSessionToken', token)", rendered)
        self.assertIn("localStorage.setItem('abcRoadSessionToken', token)", rendered)
        self.assertIn("localStorage.removeItem('abcRoadCctvSessionToken')", rendered)
        self.assertIn("localStorage.removeItem('abcRoadSessionToken')", rendered)

    def test_auth_page_has_local_login_signup_controls_without_secret_echo(self):
        rendered = self.html("/auth")

        self.assertIn("로컬 로그인", rendered)
        self.assertIn("로컬 회원가입", rendered)
        self.assertIn("세션 집계 새로고침", rendered)
        self.assertIn("인증 화면 이동", rendered)
        self.assertIn("처음 온 운영자는 로그인/회원가입 랜딩으로 돌아가고", rendered)
        self.assertIn("이미 로그인한 운영자는 현재 세션 페이지에서 서버 세션 폐기와 개별 세션 상태를 확인합니다.", rendered)
        self.assertIn("매니저 DB 절차와 raw API 점검은 각각 분리된 화면에서 확인합니다.", rendered)
        self.assertIn('href="/login?return_to=/dashboard">로그인 첫 화면</a>', rendered)
        self.assertIn('href="/session">현재 세션 확인</a>', rendered)
        self.assertIn('href="/db-guide">매니저 DB 절차</a>', rendered)
        self.assertIn('href="/developer">고급/API</a>', rendered)
        self.assertIn('id="auth-user-count"', rendered)
        self.assertIn('id="auth-active-session-count"', rendered)
        self.assertIn('id="auth-revoked-session-count"', rendered)
        self.assertIn('id="auth-expired-session-count"', rendered)
        self.assertIn('id="auth-summary-refresh-button"', rendered)
        self.assertIn('id="auth-summary-refresh-result"', rendered)
        self.assertIn('id="auth-login-form"', rendered)
        self.assertIn('id="auth-signup-form"', rendered)
        self.assertIn("runAuthPageFlow('/api/auth/login'", rendered)
        self.assertIn("runAuthPageFlow('/api/auth/signup'", rendered)
        self.assertIn("async function refreshAuthSummary()", rendered)
        self.assertIn("fetch('/api/auth/status'", rendered)
        self.assertIn("refreshAuthSummary();", rendered)
        self.assertIn("성공 - 세션 저장됨", rendered)
        self.assertIn("계정 생성됨 - 로그인 필요", rendered)
        self.assertIn("갱신됨", rendered)
        self.assertIn("data.session && data.session['session_' + 'token']", rendered)
        self.assertNotIn('href="/api/auth/status"', rendered)
        self.assertNotIn("session_token", rendered)
        self.assertNotIn("token_hash", rendered)
        self.assertNotIn("password_hash", rendered)

    def test_raw_api_links_and_db_guide_are_developer_page_only(self):
        normal_pages = ["/dashboard", "/cameras", "/events", "/operator-checklist", "/auth", "/session", "/model", "/settings"]
        for route in normal_pages:
            rendered = self.html(route)
            self.assertIn("페이지 구분: 일반 운영 화면", rendered)
            self.assertNotIn('href="/api/health"', rendered)
            self.assertNotIn('href="/api/dashboard-state"', rendered)
            self.assertNotIn('href="/api/admin-pages"', rendered)
            self.assertNotIn('href="/api/admin-page-boundary-matrix"', rendered)
            self.assertNotIn("sqlite3 -readonly", rendered)
            self.assertNotIn("PRAGMA query_only=ON", rendered)
            self.assertNotIn("file:local_storage/abc_road_cctv.db?mode=ro", rendered)
            self.assertNotIn("python3 - &lt;&lt;'PY'", rendered)
            if route == "/dashboard":
                self.assertIn("DB 확인 안내", rendered)
                self.assertIn('href="/db-guide"', rendered)
            else:
                self.assertNotIn("DB 확인 안내", rendered)
            self.assertNotIn("token hash", rendered)
            self.assertNotIn("password hash", rendered)
            self.assertNotIn("token_hash", rendered)
            self.assertNotIn("password_hash", rendered)
            self.assertNotIn("멀티페이지 구성 진단", rendered)

        developer = self.html("/developer")
        db_guide = self.html("/db-guide")
        self.assertIn("페이지 구분: 고급 전용", developer)
        self.assertIn("페이지 구분: 매니저 확인", db_guide)
        self.assertIn("고급/API 별칭", developer)
        self.assertIn("<code>/api-tools</code>는 같은 고급/API 전용 화면으로 연결되는 별칭입니다.", developer)
        self.assertIn('href="/api-tools">/api-tools 별칭으로 열기</a>', developer)
        self.assertIn("API raw JSON 링크", developer)
        self.assertIn("멀티페이지 구성 진단", developer)
        self.assertIn("페이지 경계 매트릭스", developer)
        self.assertIn("일반 운영 화면, 매니저 DB 확인, 고급/API 화면이 어떤 정보를 표시할 수 있는지 route별로 고정합니다.", developer)
        self.assertIn("<th>경로</th><th>그룹</th><th>raw JSON</th><th>DB 명령</th><th>표시 역할</th>", developer)
        self.assertIn("운영/고급 경계 요약", developer)
        self.assertIn("일반 운영 페이지가 raw JSON 링크와 DB 조회 명령을 숨기는지 고급/API에서만 요약합니다.", developer)
        self.assertIn("<th>경계 상태</th><th>일반 운영 페이지</th><th>실패 페이지</th>", developer)
        self.assertIn("<td>통과</td><td>9</td><td>없음</td>", developer)
        self.assertIn("완료 기준 체크리스트", developer)
        self.assertIn("Priority 0 관리자 UI 완료 조건을 고급/API 화면에서만 점검합니다", developer)
        self.assertIn("<th>항목</th><th>route</th><th>상태</th><th>증거</th>", developer)
        self.assertIn("<td>첫 화면 로그인/회원가입</td><td><code>/</code></td><td>통과</td>", developer)
        self.assertIn("<td>관리자 기능 별도 페이지</td><td><code>/dashboard /cameras /cctv-live /events /auth /model /settings</code></td><td>통과</td>", developer)
        self.assertIn("<td>raw JSON 고급/API 격리</td><td><code>/developer</code></td><td>통과</td>", developer)
        self.assertIn("<td>DB 읽기 전용 확인 안내</td><td><code>/db-guide</code></td><td>통과</td>", developer)
        self.assertIn("<td>작업 현황 분리</td><td><code>/work-status</code></td><td>통과</td>", developer)
        self.assertIn("필수 페이지 제목 매트릭스", developer)
        self.assertIn("로그인-first 관리자 UI의 필수 화면 제목과 raw JSON 노출 경계를 고급/API에서만 점검합니다.", developer)
        self.assertIn("<th>경로</th><th>제목</th><th>그룹</th><th>raw JSON</th>", developer)
        self.assertIn("<td><code>/dashboard</code></td><td>관리자 개요</td><td>operator</td><td>숨김</td>", developer)
        self.assertIn("<td><code>/developer</code></td><td>고급/API</td><td>developer_advanced</td><td>허용</td>", developer)
        self.assertIn("<tr><td>첫 화면</td><td><code>/</code>는 로그인/회원가입 랜딩이며 대시보드를 바로 열지 않음</td></tr>", developer)
        self.assertIn("<tr><td>개요 별칭</td><td><code>/overview</code>는 <code>/dashboard</code>와 같은 관리자 개요로 렌더링</td></tr>", developer)
        self.assertIn("<tr><td>필수 route 수</td><td>22</td></tr>", developer)
        self.assertIn("<tr><td>smoke 대상 수</td><td>33</td></tr>", developer)
        self.assertIn("<tr><td>일반 운영 페이지 수</td><td>9</td></tr>", developer)
        self.assertIn("<tr><td>고급/API 전용 페이지</td><td>/developer, /api-tools</td></tr>", developer)
        self.assertIn("<tr><td>DB 안내 별칭 수</td><td>5</td></tr>", developer)
        self.assertIn("<tr><td>일반 페이지 raw API 링크</td><td>노출 안 함</td></tr>", developer)
        self.assertIn("라이브 smoke URL 표", developer)
        self.assertIn("라이브 smoke 명령", developer)
        self.assertIn("curl -fsS http://127.0.0.1:9620/api/health", developer)
        self.assertIn("curl -fsS http://127.0.0.1:9620/api/summary", developer)
        self.assertIn("curl -fsS http://127.0.0.1:9620/api/admin-first-screen", developer)
        self.assertIn("curl -fsS --max-time 5 http://32.192.196.129:9620/api/health", developer)
        self.assertIn("host_network_may_timeout_even_when_local_9620_is_ok", developer)
        self.assertIn("http://127.0.0.1:9620/api/summary", developer)
        self.assertIn("http://32.192.196.129:9620/api/summary", developer)
        self.assertIn("http://127.0.0.1:9620/api/dashboard-state", developer)
        self.assertIn("http://32.192.196.129:9620/api/dashboard-state", developer)
        self.assertIn("http://32.192.196.129:9620/api/status", developer)
        self.assertIn('href="/api/health"', developer)
        self.assertIn('href="/api/admin-first-screen"', developer)
        self.assertIn('href="/api/dashboard-state"', developer)
        self.assertIn('href="/api/admin-pages"', developer)
        self.assertIn('href="/api/admin-required-routes"', developer)
        self.assertIn('href="/api/admin-page-cards"', developer)
        self.assertIn('href="/api/admin-smoke-plan"', developer)
        self.assertIn('href="/api/admin-route-audit"', developer)
        self.assertIn('href="/api/admin-page-boundary-matrix"', developer)
        self.assertIn('href="/api/admin-render-check"', developer)
        self.assertIn('href="/api/admin-page-policy"', developer)
        self.assertIn('href="/api/admin-operator-readiness"', developer)
        self.assertIn("관리자 smoke plan", developer)
        self.assertIn("다중 페이지 UI 수동 점검 순서", developer)
        self.assertIn('href="/api/readiness"', developer)
        self.assertIn('href="/api/cameras/health"', developer)
        self.assertIn('href="/api/captures/recent"', developer)
        self.assertIn('href="/api/db/inspection"', developer)
        self.assertIn("라이브 확인 URL", developer)
        self.assertIn("http://127.0.0.1:9620/", developer)
        self.assertIn("http://32.192.196.129:9620/", developer)
        self.assertIn("http://32.192.196.129:9620/api/health", developer)
        self.assertIn("http://127.0.0.1:9520/", developer)
        self.assertIn("http://32.192.196.129:9520/", developer)
        self.assertIn("DB 확인 안내", developer)
        self.assertIn('href="/db-guide"', developer)
        self.assertNotIn('sqlite3 -readonly local_storage/abc_road_cctv.db ".tables"', developer)
        self.assertNotIn("PRAGMA query_only=ON", developer)
        self.assertNotIn("file:local_storage/abc_road_cctv.db?mode=ro", developer)
        self.assertNotIn("python3 - &lt;&lt;'PY'", developer)
        self.assertIn("DB 확인 안내", db_guide)
        self.assertIn("SQLite DB 파일", db_guide)
        self.assertIn("DB 파일 상태", db_guide)
        self.assertIn("<div class=\"metric\">있음</div>", db_guide)
        self.assertIn("테이블 수", db_guide)
        self.assertIn("SQLite schema에서 확인한 일반 테이블 수", db_guide)
        self.assertIn("매니저 확인 상태", db_guide)
        self.assertIn("DB 파일과 테이블 메타데이터 확인 가능 / 아래 읽기 전용 명령으로 운영 컬럼만 조회", db_guide)
        self.assertIn("행 값 표시", db_guide)
        self.assertIn("<div class=\"metric\">안 함</div>", db_guide)
        self.assertIn("테이블명, 행 수, 공개 컬럼 메타데이터만 표시", db_guide)
        self.assertIn("현재 DB 안전 요약", db_guide)
        self.assertIn("안내 별칭: <code>/db</code>, <code>/database</code>, <code>/database-guide</code>, <code>/manager-db</code>도 이 페이지로 연결됩니다.", db_guide)
        self.assertIn("테이블", db_guide)
        self.assertIn("행 수", db_guide)
        self.assertIn("일반 확인용 컬럼", db_guide)
        self.assertIn("<td>cameras</td><td>2</td>", db_guide)
        self.assertIn("DB 빠른 확인 절차", db_guide)
        self.assertIn("9620 서버가 떠 있는지 먼저 <code>/api/health</code>로 확인합니다.", db_guide)
        self.assertIn("프로젝트 루트로 이동한 뒤 아래 <code>sqlite3 -readonly</code> 명령만 실행합니다.", db_guide)
        self.assertIn("카메라 ID, 이벤트 상태, 시간 같은 운영 컬럼만 공유", db_guide)
        self.assertIn("보고용 최소 확인 결과", db_guide)
        self.assertIn("매니저가 DB 점검 결과를 보고할 때는 아래 항목만 적습니다.", db_guide)
        self.assertIn("<th>보고 항목</th><th>허용 값</th><th>확인 명령 위치</th>", db_guide)
        self.assertIn("<td>DB 파일 상태</td><td>있음/없음</td><td>상단 DB 파일 상태 카드</td>", db_guide)
        self.assertIn("<td>카메라 운영 상태</td><td>camera_id, name, status, last_seen_at</td><td>테이블별 빠른 읽기 명령</td>", db_guide)
        self.assertIn("<td>이벤트 처리 상태</td><td>id, camera_id, label, risk, status, created_at</td><td>테이블별 빠른 읽기 명령</td>", db_guide)
        self.assertIn("<td>세션 안전 요약</td><td>id, user_id, created_at, expires_at, revoked_at</td><td>테이블별 빠른 읽기 명령</td>", db_guide)
        self.assertIn("읽기 전용 사전 환경 점검", db_guide)
        self.assertIn("DB 내용을 열기 전에 프로젝트 루트, DB 파일 존재, sqlite3 CLI 사용 가능 여부를 먼저 확인합니다.", db_guide)
        self.assertIn('test -f local_storage/abc_road_cctv.db && echo "db file exists"', db_guide)
        self.assertIn('command -v sqlite3 || echo "sqlite3 CLI 없음 - 아래 Python fallback 사용"', db_guide)
        self.assertIn("API 기반 안전 점검", db_guide)
        self.assertIn("고급/API 페이지에는 raw JSON 링크가 있고, 이 매니저 안내 페이지에는 링크 대신 점검용 경로와 curl 예시만 둡니다.", db_guide)
        self.assertIn("행 값 대신 테이블명, 행 수, 일반 확인용 컬럼, 읽기 전용 명령만 반환합니다.", db_guide)
        self.assertIn("curl -fsS http://127.0.0.1:9620/api/db/inspection", db_guide)
        self.assertIn("curl -fsS http://127.0.0.1:9620/api/health", db_guide)
        self.assertNotIn('href="/api/db/inspection"', db_guide)
        self.assertIn('sqlite3 -readonly local_storage/abc_road_cctv.db ".tables"', db_guide)
        self.assertIn("sqlite3 -readonly local_storage/abc_road_cctv.db", db_guide)
        self.assertIn(".headers on", db_guide)
        self.assertIn(".mode column", db_guide)
        self.assertIn("select name,type from sqlite_schema where type in ('table','index')", db_guide)
        self.assertIn("select tbl_name,name,sql from sqlite_schema", db_guide)
        self.assertIn("sql is not null order by tbl_name,name", db_guide)
        self.assertIn("select camera_id,name,status,last_seen_at from cameras", db_guide)
        self.assertIn("select id,camera_id,label,risk,status,created_at from events", db_guide)
        self.assertIn("select id,user_id,created_at,expires_at,revoked_at from sessions", db_guide)
        self.assertIn("테이블별 빠른 읽기 명령", db_guide)
        self.assertIn("매니저가 자주 확인하는 운영 컬럼만 선택합니다", db_guide)
        self.assertIn("<th>확인 목적</th><th>읽기 전용 명령</th>", db_guide)
        self.assertIn("<td>스키마/인덱스</td>", db_guide)
        self.assertIn("<td>카메라 상태</td>", db_guide)
        self.assertIn("select camera_id,name,status,last_seen_at,heartbeat_interval_seconds from cameras", db_guide)
        self.assertIn("<td>최근 이벤트</td>", db_guide)
        self.assertIn("<td>이벤트 처리 집계</td>", db_guide)
        self.assertIn("<td>이벤트 처리 이력</td>", db_guide)
        self.assertIn("select event_id,from_status,to_status,actor_user_id,created_at from event_status_history", db_guide)
        self.assertIn("<td>세션 안전 요약</td>", db_guide)
        self.assertIn("<td>카메라 heartbeat</td>", db_guide)
        self.assertIn("select id,camera_id,status,available,source,created_at from camera_heartbeats", db_guide)
        self.assertIn("쓰기 차단 확인", db_guide)
        self.assertIn("PRAGMA query_only=ON", db_guide)
        self.assertIn("file:local_storage/abc_road_cctv.db?mode=ro", db_guide)
        self.assertIn("select count(*) as camera_count from cameras", db_guide)
        self.assertIn("select status,count(*) as count from events group by status", db_guide)
        self.assertIn("sqlite3 CLI가 없을 때", db_guide)
        self.assertIn("Python 표준 라이브러리로 같은 DB를 읽기 전용으로 열 수 있습니다.", db_guide)
        self.assertIn("python3 - &lt;&lt;'PY'", db_guide)
        self.assertIn("sqlite3.connect('file:local_storage/abc_road_cctv.db?mode=ro', uri=True)", db_guide)
        self.assertIn("conn.execute('PRAGMA query_only=ON')", db_guide)
        self.assertIn("select name from sqlite_master where type='table'", db_guide)
        self.assertIn("조회 금지 체크리스트", db_guide)
        self.assertIn("비밀번호 검증값, 세션 검증값, 실제 세션 문자열", db_guide)
        self.assertIn("원본 stream 참조, 사설 네트워크 주소, 장치별 비공개 연결값", db_guide)
        self.assertIn("로컬 프레임/영상 절대경로, 원본 이미지/영상 데이터", db_guide)
        self.assertIn("토큰, 자격 증명, 개인 로컬 경로가 섞일 수 있는 로그 원문", db_guide)
        self.assertIn("조회 제외 정책", db_guide)
        self.assertIn("인증 검증값", db_guide)
        self.assertNotIn("users.password_hash", db_guide)
        self.assertNotIn("users.password_salt", db_guide)
        self.assertNotIn("sessions.token_hash", db_guide)
        self.assertNotIn("password_hash", db_guide)
        self.assertNotIn("password_salt", db_guide)
        self.assertNotIn("token_hash", db_guide)
        self.assertIn("Authorization: Bearer $ABC_SESSION_TOKEN", developer)
        self.assertIn('href="/api/auth/session-check"', developer)
        self.assertIn("curl -s http://127.0.0.1:9620/api/auth/session-check -H \"Authorization: Bearer $ABC_SESSION_TOKEN\"", developer)
        self.assertIn("paste-session-token-here", developer)
        self.assertNotIn("ABC_PROJECT/project_file", developer)
        self.assertNotIn("ABC_PROJECT/project_file", db_guide)

    def test_admin_page_cards_api_exposes_safe_route_metadata_only_in_advanced_page(self):
        cards = self.get_json("/api/admin-page-cards")
        raw = json.dumps(cards, ensure_ascii=False)
        by_path = {card["path"]: card for card in cards["cards"]}

        self.assertEqual(cards["scope"], "admin_page_cards")
        self.assertEqual(cards["visible_raw_link_page"], "/developer")
        self.assertEqual(cards["post_login_route"], "/dashboard")
        self.assertEqual(by_path["/dashboard"]["title"], "관리자 개요")
        self.assertEqual(by_path["/dashboard"]["audience"], "일반 운영자")
        self.assertEqual(by_path["/dashboard"]["next_path"], "/cameras")
        self.assertFalse(by_path["/dashboard"]["raw_json_links_allowed"])
        self.assertTrue(by_path["/developer"]["raw_json_links_allowed"])
        self.assertTrue(by_path["/db-guide"]["db_read_only_commands_allowed"])
        self.assertTrue(cards["policy"]["cards_contain_only_route_metadata"])
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("session_token", raw)
        self.assertNotIn("stream_url", raw)
        self.assertNotIn("/home/ubuntu", raw)
        self.assertIn('href="/api/admin-page-cards"', self.html("/developer"))
        self.assertNotIn('href="/api/admin-page-cards"', self.html("/dashboard"))

    def test_admin_page_summary_api_compacts_route_split_for_developer_only(self):
        summary = self.get_json("/api/admin-page-summary")
        raw = json.dumps(summary, ensure_ascii=False)
        developer = self.html("/developer")
        dashboard = self.html("/dashboard")

        self.assertTrue(summary["ok"])
        self.assertEqual(summary["scope"], "admin_page_summary")
        self.assertEqual(summary["first_screen"]["route"], "/")
        self.assertEqual(summary["first_screen"]["renders_route"], "/login")
        self.assertFalse(summary["first_screen"]["full_dashboard_first"])
        self.assertGreaterEqual(summary["route_counts"]["operator"], 7)
        self.assertEqual(summary["route_counts"]["developer_advanced"], 2)
        self.assertEqual(summary["boundaries"]["raw_json_links_allowed_only_on"], "/developer")
        self.assertEqual(summary["boundaries"]["db_commands_visible_only_on"], "/db-guide")
        self.assertFalse(summary["boundaries"]["normal_operator_pages_show_raw_json"])
        self.assertIn("/dashboard", summary["operator_next_routes"])
        self.assertIn("/cameras", summary["operator_next_routes"])
        self.assertIn("/events", summary["operator_next_routes"])
        self.assertIn('href="/api/admin-page-summary"', developer)
        self.assertNotIn('href="/api/admin-page-summary"', dashboard)
        self.assertNotIn("session_token", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("stream_url", raw)
        self.assertNotIn("/home/ubuntu", raw)

    def test_db_inspection_api_documents_manager_safe_check_flow(self):
        inspection = self.get_json("/api/db/inspection")
        raw = json.dumps(inspection, ensure_ascii=False)

        self.assertTrue(inspection["db_exists"])
        self.assertEqual(inspection["db_path"], "local_storage/abc_road_cctv.db")
        self.assertEqual(
            [item["path"] for item in inspection["sqlite_sidecar_files"]],
            ["local_storage/abc_road_cctv.db-wal", "local_storage/abc_road_cctv.db-shm"],
        )
        self.assertTrue(all("직접 열거나 삭제하지 않습니다" in item["purpose_ko"] for item in inspection["sqlite_sidecar_files"]))
        self.assertIn("check_9620_health_first", inspection["manager_check_steps"])
        self.assertIn("run_sqlite3_readonly_from_project_root", inspection["manager_check_steps"])
        self.assertIn("inspect_tables_counts_and_operational_rows", inspection["manager_check_steps"])
        self.assertIn("share_only_operational_columns", inspection["manager_check_steps"])
        self.assertFalse(inspection["ui_visibility_policy"]["normal_operator_pages_show_db_commands"])
        self.assertEqual(inspection["ui_visibility_policy"]["db_commands_visible_on"], "/db-guide")
        self.assertEqual(inspection["ui_visibility_policy"]["raw_json_links_visible_on"], "/developer")
        self.assertFalse(inspection["ui_visibility_policy"]["render_row_values_in_ui"])
        self.assertEqual(
            inspection["recommended_operational_columns"]["events"],
            ["id", "camera_id", "label", "risk", "status", "created_at"],
        )
        self.assertIn(
            'sqlite3 -readonly local_storage/abc_road_cctv.db "select event_id,from_status,to_status,actor_user_id,created_at from event_status_history order by id desc limit 20;"',
            inspection["safe_read_only_commands"],
        )
        self.assertIn(
            'sqlite3 -readonly local_storage/abc_road_cctv.db ".headers on" ".mode column" "select tbl_name,name,sql from sqlite_schema where type=\'index\' and sql is not null order by tbl_name,name;"',
            inspection["safe_read_only_commands"],
        )
        self.assertTrue(inspection["policy"]["read_only"])
        self.assertFalse(inspection["policy"]["row_values_returned"])
        self.assertTrue(inspection["policy"]["sensitive_columns_hidden"])
        self.assertTrue(inspection["policy"]["secret_column_names_returned"] is False)
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("password_salt", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("stream_url", raw)
        self.assertNotIn("/home/jjy_laptop", raw)
        self.assertNotIn("ABC_PROJECT/project_file", raw)

    def test_db_guide_api_is_manager_safe_and_developer_link_only(self):
        guide = self.get_json("/api/db/guide")
        raw = json.dumps(guide, ensure_ascii=False)
        developer = self.html("/developer")
        dashboard = self.html("/dashboard")
        db_guide = self.html("/db-guide")

        self.assertEqual(guide["scope"], "manager_db_read_only_guide")
        self.assertEqual(guide["db_path"], "local_storage/abc_road_cctv.db")
        self.assertEqual(guide["sidecar_policy"]["read_only_open_target"], "local_storage/abc_road_cctv.db")
        self.assertFalse(guide["sidecar_policy"]["delete_or_commit_sidecars"])
        self.assertEqual(guide["visible_page"], "/db-guide")
        self.assertEqual(guide["raw_json_link_visible_only_on"], "/developer")
        self.assertIn("check_9620_health_first", guide["steps"])
        self.assertIn("run_read_only_commands_from_project_root", guide["steps"])
        self.assertIn('sqlite3 -readonly local_storage/abc_road_cctv.db ".tables"', guide["safe_read_only_commands"])
        self.assertIn(
            'sqlite3 -readonly local_storage/abc_road_cctv.db ".headers on" ".mode column" "select name,type from sqlite_schema where type in (\'table\',\'index\') order by type,name;"',
            guide["safe_read_only_commands"],
        )
        self.assertIn(
            'sqlite3 "file:local_storage/abc_road_cctv.db?mode=ro" "PRAGMA query_only=ON; select count(*) as camera_count from cameras;"',
            guide["safe_read_only_commands"],
        )
        self.assertIn("쓰기 차단 확인", db_guide)
        self.assertIn("PRAGMA query_only=ON; select status,count(*) as count from events group by status;", db_guide)
        self.assertIn("auth_verifier_values", guide["do_not_query"])
        self.assertIn("local_capture_paths", guide["do_not_query"])
        self.assertTrue(guide["policy"]["read_only"])
        self.assertFalse(guide["policy"]["row_values_returned"])
        self.assertFalse(guide["policy"]["secret_column_names_returned"])
        self.assertFalse(guide["policy"]["normal_operator_pages_show_link"])
        self.assertIn('href="/api/db/guide"', developer)
        self.assertNotIn('href="/api/db/guide"', dashboard)
        self.assertNotIn('href="/api/db/guide"', db_guide)
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("password_salt", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("stream_url", raw)
        self.assertNotIn("/home/jjy_laptop", raw)
        self.assertNotIn("ABC_PROJECT/project_file", raw)

    def test_db_read_only_checklist_api_is_safe_and_developer_link_only(self):
        checklist = self.get_json("/api/db/read-only-checklist")
        raw = json.dumps(checklist, ensure_ascii=False)
        developer = self.html("/developer")
        db_guide = self.html("/db-guide")
        normal_operator_routes = ("/dashboard", "/cameras", "/events", "/auth", "/model", "/settings")

        self.assertEqual(checklist["scope"], "manager_db_read_only_checklist")
        self.assertEqual(checklist["visible_page"], "/db-guide")
        self.assertEqual(checklist["raw_json_link_visible_only_on"], "/developer")
        self.assertEqual(checklist["db_path"], "local_storage/abc_road_cctv.db")
        self.assertTrue(checklist["policy"]["read_only"])
        self.assertFalse(checklist["policy"]["row_values_returned"])
        self.assertFalse(checklist["policy"]["secret_column_names_returned"])
        self.assertFalse(checklist["policy"]["normal_operator_pages_show_link"])
        by_name = {item["name"]: item for item in checklist["checks"]}
        self.assertIn("9620 health 먼저 확인", by_name)
        self.assertIn("SQLite DB 파일 존재", by_name)
        self.assertIn("읽기 전용 연결 사용", by_name)
        self.assertIn("운영 컬럼만 선택", by_name)
        self.assertIn("결과 공유 범위 제한", by_name)
        self.assertTrue(checklist["policy"]["runbook_commands_are_read_only"])
        self.assertEqual([step["order"] for step in checklist["runbook"]], [1, 2, 3, 4])
        runbook_by_label = {step["label"]: step for step in checklist["runbook"]}
        self.assertEqual(runbook_by_label["서버 health 확인"]["command"], "curl -fsS http://127.0.0.1:9620/api/health")
        self.assertIn("sqlite3 -readonly local_storage/abc_road_cctv.db", runbook_by_label["테이블 목록 확인"]["command"])
        self.assertIn("id,camera_id,label,risk,status,created_at", runbook_by_label["카메라/이벤트 운영 컬럼 확인"]["command"])
        self.assertIn("id,user_id,created_at,expires_at,revoked_at", runbook_by_label["세션은 집계와 안전 컬럼만 확인"]["command"])
        for step in checklist["runbook"]:
            command = step["command"]
            self.assertTrue(command.startswith("curl -fsS http://127.0.0.1:9620/api/health") or command.startswith("sqlite3 -readonly local_storage/abc_road_cctv.db"))
            self.assertNotIn("select *", command.lower())
            self.assertNotIn("token_hash", command)
            self.assertNotIn("password_hash", command)
        self.assertIn("읽기 전용 실행 전 점검", db_guide)
        self.assertIn("매니저 DB 점검 runbook", db_guide)
        self.assertIn("점검 API 경로: <code>/api/db/read-only-checklist</code>", db_guide)
        self.assertIn('href="/api/db/read-only-checklist"', developer)
        self.assertNotIn('href="/api/db/read-only-checklist"', db_guide)
        for route in normal_operator_routes:
            self.assertNotIn('href="/api/db/read-only-checklist"', self.html(route))
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("password_salt", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("stream_url", raw)
        self.assertNotIn("/home/jjy_laptop", raw)
        self.assertNotIn("ABC_PROJECT/project_file", raw)

    def test_db_table_previews_are_read_only_allowlisted_and_developer_link_only(self):
        previews = self.get_json("/api/db/table-previews?limit=3")
        raw = json.dumps(previews, ensure_ascii=False)
        developer = self.html("/developer")
        db_guide = self.html("/db-guide")
        normal_operator_routes = ("/dashboard", "/cameras", "/events", "/auth", "/model", "/settings")
        by_table = {preview["table"]: preview for preview in previews["previews"]}

        self.assertEqual(previews["scope"], "manager_db_table_previews")
        self.assertTrue(previews["db_exists"])
        self.assertEqual(previews["db_path"], "local_storage/abc_road_cctv.db")
        self.assertEqual(previews["limit"], 3)
        self.assertEqual(previews["visible_page"], "/db-guide")
        self.assertEqual(previews["raw_json_link_visible_only_on"], "/developer")
        self.assertTrue(previews["policy"]["read_only"])
        self.assertTrue(previews["policy"]["query_only_pragma"])
        self.assertTrue(previews["policy"]["uses_explicit_column_allowlist"])
        self.assertFalse(previews["policy"]["secret_columns_returned"])
        self.assertFalse(previews["policy"]["normal_operator_pages_show_link"])
        self.assertFalse(previews["policy"]["normal_operator_pages_show_row_previews"])
        self.assertEqual(by_table["events"]["columns"], ["id", "camera_id", "label", "risk", "status", "created_at"])
        self.assertEqual(by_table["sessions"]["columns"], ["id", "user_id", "created_at", "expires_at", "revoked_at"])
        for preview in previews["previews"]:
            self.assertLessEqual(preview["preview_count"], 3)
            for row in preview["rows"]:
                self.assertEqual(set(row), set(preview["columns"]))

        self.assertIn('href="/api/db/table-previews"', developer)
        self.assertIn("curl -fsS http://127.0.0.1:9620/api/db/table-previews?limit=5", db_guide)
        self.assertNotIn('href="/api/db/table-previews"', db_guide)
        for route in normal_operator_routes:
            self.assertNotIn('href="/api/db/table-previews"', self.html(route))
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("password_salt", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("stream_url", raw)
        self.assertNotIn("/home/jjy_laptop", raw)
        self.assertNotIn("ABC_PROJECT/project_file", raw)

    def test_admin_page_policy_api_documents_operator_and_advanced_boundary(self):
        policy = self.get_json("/api/admin-page-policy")
        completion = self.get_json("/api/admin-completion-status")
        raw = json.dumps({"policy": policy, "completion": completion}, ensure_ascii=False)

        self.assertTrue(policy["ok"])
        self.assertEqual(policy["scope"], "admin_page_boundary_policy")
        self.assertEqual(policy["first_screen"]["path"], "/")
        self.assertEqual(policy["first_screen"]["renders_as"], "/login")
        self.assertTrue(policy["first_screen"]["login_signup_first"])
        self.assertEqual(policy["first_screen"]["post_login_route"], "/dashboard")
        self.assertEqual(policy["landing_entrypoint"]["must_show_before_dashboard"], ["로그인", "회원가입"])
        self.assertEqual(policy["landing_entrypoint"]["default_success_route"], "/dashboard")
        self.assertIn("/cameras", policy["landing_entrypoint"]["allowed_success_routes"])
        self.assertIn("/db-guide", policy["landing_entrypoint"]["allowed_success_routes"])
        self.assertTrue(policy["landing_entrypoint"]["blocks_api_return_to"])
        self.assertTrue(policy["landing_entrypoint"]["normal_landing_hides_raw_json_links"])
        self.assertTrue(policy["landing_entrypoint"]["normal_landing_hides_secret_fields"])
        self.assertEqual(policy["page_boundaries"]["raw_json_links_allowed_only_on"], "/developer")
        self.assertEqual(policy["page_boundaries"]["db_commands_visible_on"], "/db-guide")
        self.assertEqual(policy["page_boundaries"]["work_status_visible_on"], "/work-status")
        self.assertIn("/dashboard", policy["page_boundaries"]["operator_paths"])
        self.assertIn("/cameras", policy["page_boundaries"]["operator_paths"])
        self.assertIn("/events", policy["page_boundaries"]["operator_paths"])
        self.assertIn("/auth", policy["page_boundaries"]["operator_paths"])
        self.assertIn("/model", policy["page_boundaries"]["operator_paths"])
        self.assertIn("/developer", policy["page_boundaries"]["advanced_paths"])
        self.assertIn("/db-guide", policy["page_boundaries"]["manager_paths"])
        self.assertIn("/work-status", policy["page_boundaries"]["manager_paths"])
        self.assertTrue(policy["operator_policy"]["normal_pages_hide_raw_json_links"])
        self.assertTrue(policy["operator_policy"]["normal_pages_hide_secret_fields"])
        self.assertTrue(policy["operator_policy"]["protected_pages_use_login_gate"])
        self.assertTrue(policy["operator_policy"]["db_guide_uses_read_only_commands"])
        self.assertEqual(policy["render_summary"]["failed_route_count"], 0)
        self.assertFalse(policy["privacy"]["contains_session_tokens"])
        self.assertFalse(policy["privacy"]["contains_auth_hashes"])
        self.assertFalse(completion["privacy"]["contains_auth_hashes"])
        self.assertTrue(completion["summary"]["page_policy_ok"])
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("/home/jjy_laptop", raw)
        self.assertNotIn("ABC_PROJECT/project_file", raw)

    def test_admin_route_audit_confirms_page_split_policy(self):
        audit = self.get_json("/api/admin-route-audit")
        raw = json.dumps(audit, ensure_ascii=False)
        checks = audit["route_checks"]
        developer = self.html("/developer")

        self.assertTrue(audit["ok"])
        self.assertTrue(checks["auth_first_routes_registered"])
        self.assertTrue(checks["landing_is_auth_first"])
        self.assertTrue(checks["first_screen_not_full_dashboard"])
        self.assertTrue(checks["dashboard_is_separate_route"])
        self.assertTrue(checks["operator_routes_registered"])
        self.assertTrue(checks["developer_routes_registered"])
        self.assertTrue(checks["db_guide_routes_registered"])
        self.assertTrue(checks["db_read_only_commands_documented"])
        self.assertTrue(checks["db_write_block_commands_documented"])
        self.assertTrue(checks["db_guide_aliases_are_manager_only"])
        self.assertTrue(checks["work_status_registered"])
        self.assertTrue(checks["route_flow_navigation_visible"])
        self.assertTrue(checks["raw_json_links_developer_only"])
        self.assertTrue(checks["normal_operator_pages_hide_raw_json"])
        self.assertEqual(audit["summary"]["post_login_route"], "/dashboard")
        self.assertEqual(audit["summary"]["raw_json_links_page"], "/developer")
        self.assertEqual(audit["summary"]["operator_route_count"], 7)
        self.assertEqual(audit["summary"]["developer_route_count"], 2)
        self.assertEqual(audit["summary"]["db_guide_route_count"], 5)
        self.assertEqual(audit["summary"]["db_read_only_command_count"], 4)
        self.assertEqual(audit["summary"]["db_write_block_command_count"], 2)
        self.assertIn('href="/api/admin-route-audit"', developer)
        for route in ["/dashboard", "/cameras", "/events", "/operator-checklist", "/auth", "/session", "/model", "/settings"]:
            self.assertNotIn('href="/api/admin-route-audit"', self.html(route))
        self.assertFalse(audit["privacy"]["exposes_auth_values"])
        self.assertFalse(audit["privacy"]["contains_auth_hashes"])
        self.assertFalse(audit["privacy"]["contains_private_paths"])
        self.assertNotIn("session_token", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("stream_url", raw)
        self.assertNotIn("/home/jjy_laptop", raw)

    def test_admin_smoke_plan_is_advanced_only_and_privacy_safe(self):
        plan = self.get_json("/api/admin-smoke-plan")
        raw = json.dumps(plan, ensure_ascii=False)
        html_routes = {route["path"]: route for route in plan["html_routes"]}
        developer = self.html("/developer")

        self.assertEqual(plan["scope"], "advanced_manual_smoke_plan")
        self.assertEqual(plan["local_base_url"], "http://127.0.0.1:9620/")
        self.assertEqual(plan["wifi_base_url"], "http://32.192.196.129:9620/")
        self.assertEqual(plan["wifi_health_url"], "http://32.192.196.129:9620/api/health")
        self.assertEqual(plan["live_smoke_urls"]["local"]["landing"], "http://127.0.0.1:9620/")
        self.assertEqual(plan["live_smoke_urls"]["local"]["summary"], "http://127.0.0.1:9620/api/summary")
        self.assertEqual(plan["live_smoke_urls"]["local"]["dashboard_state"], "http://127.0.0.1:9620/api/dashboard-state")
        self.assertEqual(plan["live_smoke_urls"]["wifi"]["landing"], "http://32.192.196.129:9620/")
        self.assertEqual(plan["live_smoke_urls"]["wifi"]["health"], "http://32.192.196.129:9620/api/health")
        self.assertEqual(plan["live_smoke_urls"]["wifi"]["summary"], "http://32.192.196.129:9620/api/summary")
        self.assertEqual(plan["live_smoke_urls"]["wifi"]["status"], "http://32.192.196.129:9620/api/status")
        self.assertEqual(html_routes["/"]["expected_title"], "로그인 / 회원가입")
        self.assertEqual(html_routes["/"]["purpose"], "first_screen_auth_landing")
        self.assertEqual(html_routes["/signup"]["expected_title"], "로그인 / 회원가입")
        self.assertEqual(html_routes["/signup"]["purpose"], "signup_landing")
        self.assertEqual(html_routes["/dashboard"]["expected_title"], "관리자 개요")
        self.assertEqual(html_routes["/overview"]["purpose"], "operator_overview_alias")
        self.assertEqual(html_routes["/developer"]["purpose"], "advanced_api_only")
        self.assertEqual(html_routes["/api-tools"]["expected_title"], "고급/API/테스트")
        self.assertEqual(html_routes["/api-tools"]["purpose"], "advanced_api_alias")
        self.assertEqual(html_routes["/db-guide"]["purpose"], "manager_read_only_db_guide")
        for db_alias in ("/db", "/database", "/database-guide", "/manager-db"):
            self.assertEqual(html_routes[db_alias]["expected_title"], "DB 확인 안내")
            self.assertEqual(html_routes[db_alias]["purpose"], "manager_read_only_db_alias")
        self.assertEqual(html_routes["/logout"]["purpose"], "browser_local_session_clear")
        self.assertIn("/api/health", plan["api_routes"])
        self.assertIn("/api/dashboard-state", plan["api_routes"])
        self.assertIn("/api/admin-pages", plan["api_routes"])
        self.assertIn("/api/admin-required-routes", plan["api_routes"])
        self.assertIn("/api/admin-smoke-plan", plan["api_routes"])
        self.assertIn("/api/admin-route-audit", plan["api_routes"])
        self.assertIn("/api/admin-navigation", plan["api_routes"])
        self.assertIn("/api/admin-site-map", plan["api_routes"])
        self.assertIn("curl -fsS http://127.0.0.1:9620/api/summary", plan["manual_commands"])
        self.assertIn("curl -fsS http://127.0.0.1:9620/api/admin-smoke-plan", plan["manual_commands"])
        self.assertIn("curl -fsS http://127.0.0.1:9620/api/admin-required-routes", plan["manual_commands"])
        self.assertIn("curl -fsS http://127.0.0.1:9620/api/admin-route-audit", plan["manual_commands"])
        self.assertIn("curl -fsS http://127.0.0.1:9620/api/admin-navigation", plan["manual_commands"])
        self.assertIn("curl -fsS http://127.0.0.1:9620/api/admin-site-map", plan["manual_commands"])
        self.assertIn("/api/admin-render-check", plan["api_routes"])
        self.assertIn("/api/admin-completion-status", plan["api_routes"])
        self.assertIn("curl -fsS http://127.0.0.1:9620/api/admin-render-check", plan["manual_commands"])
        self.assertIn("curl -fsS http://127.0.0.1:9620/api/admin-completion-status", plan["manual_commands"])
        self.assertTrue(plan["operator_visibility_policy"]["first_screen_login_signup"])
        self.assertTrue(plan["operator_visibility_policy"]["normal_pages_hide_raw_json_links"])
        self.assertTrue(plan["operator_visibility_policy"]["raw_json_links_only_on_developer_page"])
        self.assertTrue(plan["operator_visibility_policy"]["db_commands_only_on_db_guide"])
        done_checks = {check["item"]: check for check in plan["definition_of_done_checks"]}
        self.assertEqual(len(done_checks), 5)
        self.assertTrue(all(check["ok"] for check in done_checks.values()))
        self.assertEqual(done_checks["첫 화면 로그인/회원가입"]["route"], "/")
        self.assertEqual(done_checks["관리자 기능 별도 페이지"]["route"], "/dashboard /cameras /cctv-live /events /auth /model /settings")
        self.assertEqual(done_checks["raw JSON 고급/API 격리"]["route"], "/developer")
        self.assertEqual(done_checks["DB 읽기 전용 확인 안내"]["route"], "/db-guide")
        self.assertEqual(done_checks["작업 현황 분리"]["route"], "/work-status")
        self.assertIn("developer page owns smoke/API links", done_checks["raw JSON 고급/API 격리"]["evidence"])
        self.assertFalse(plan["privacy"]["contains_auth_token_values"])
        self.assertFalse(plan["privacy"]["contains_auth_hashes"])
        self.assertFalse(plan["privacy"]["contains_private_paths"])
        self.assertIn('href="/api/admin-smoke-plan"', developer)
        self.assertIn('href="/api/admin-required-routes"', developer)
        self.assertIn('href="/api/admin-navigation"', developer)
        self.assertIn('href="/api/admin-completion-status"', developer)
        for route in ["/dashboard", "/cameras", "/events", "/operator-checklist", "/auth", "/session", "/model", "/settings"]:
            self.assertNotIn('href="/api/admin-smoke-plan"', self.html(route))
            self.assertNotIn('href="/api/admin-required-routes"', self.html(route))
            self.assertNotIn('href="/api/admin-navigation"', self.html(route))
            self.assertNotIn('href="/api/admin-completion-status"', self.html(route))
        self.assertNotIn("session_token", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("stream_url", raw)
        self.assertNotIn("/home/jjy_laptop", raw)

    def test_admin_html_route_smoke_checklist_is_advanced_only_and_complete(self):
        checklist = self.get_json("/api/admin-html-route-smoke-checklist")
        raw = json.dumps(checklist, ensure_ascii=False)
        developer = self.html("/developer")
        dashboard = self.html("/dashboard")
        route_by_path = {route["path"]: route for route in checklist["routes"]}

        self.assertTrue(checklist["ok"])
        self.assertEqual(checklist["scope"], "admin_html_route_smoke_checklist")
        self.assertEqual(checklist["local_base_url"], "http://127.0.0.1:9620/")
        self.assertEqual(checklist["wifi_base_url"], "http://32.192.196.129:9620/")
        self.assertEqual(checklist["wifi_health_url"], "http://32.192.196.129:9620/api/health")
        self.assertEqual(checklist["missing_paths"], [])
        for path in (
            "/",
            "/login",
            "/signup",
            "/dashboard",
            "/overview",
            "/cameras",
            "/events",
            "/auth",
            "/model",
            "/settings",
            "/developer",
            "/api-tools",
            "/db-guide",
            "/work-status",
        ):
            self.assertIn(path, route_by_path)
            self.assertEqual(route_by_path[path]["local_command"], f"curl -fsS http://127.0.0.1:9620{path}")
            self.assertEqual(
                route_by_path[path]["wifi_command"],
                f"curl -fsS --max-time 5 http://32.192.196.129:9620{path}",
            )
        self.assertEqual(route_by_path["/"]["expected_title"], "로그인 / 회원가입")
        self.assertEqual(route_by_path["/overview"]["expected_title"], "관리자 개요")
        self.assertTrue(route_by_path["/developer"]["raw_json_links_expected"])
        self.assertTrue(route_by_path["/api-tools"]["raw_json_links_expected"])
        self.assertTrue(route_by_path["/db-guide"]["db_commands_expected"])
        for path in ("/dashboard", "/cameras", "/events", "/auth", "/model", "/settings"):
            self.assertTrue(route_by_path[path]["operator_visible"])
            self.assertFalse(route_by_path[path]["raw_json_links_expected"])
            self.assertFalse(route_by_path[path]["db_commands_expected"])
        self.assertEqual(
            checklist["post_restart_required_api_smoke"],
            ["/api/health", "/api/summary", "/api/dashboard-state", "/api/status"],
        )
        self.assertTrue(checklist["policy"]["developer_page_only"])
        self.assertTrue(checklist["policy"]["normal_operator_pages_hide_raw_json_links"])
        self.assertEqual(checklist["policy"]["db_commands_visible_only_on"], "/db-guide")
        self.assertTrue(checklist["policy"]["wifi_timeout_when_local_ok_is_network_path"])
        self.assertIn("/api/admin-html-route-smoke-checklist", self.get_json("/api/admin-smoke-plan")["api_routes"])
        self.assertIn("curl -fsS http://127.0.0.1:9620/api/admin-html-route-smoke-checklist", self.get_json("/api/admin-smoke-plan")["manual_commands"])
        self.assertIn('href="/api/admin-html-route-smoke-checklist"', developer)
        self.assertNotIn('href="/api/admin-html-route-smoke-checklist"', dashboard)
        for route in ["/cameras", "/events", "/operator-checklist", "/auth", "/session", "/model", "/settings"]:
            self.assertNotIn('href="/api/admin-html-route-smoke-checklist"', self.html(route))
        self.assertFalse(checklist["privacy"]["contains_auth_token_values"])
        self.assertFalse(checklist["privacy"]["contains_auth_hashes"])
        self.assertFalse(checklist["privacy"]["contains_private_paths"])
        self.assertFalse(checklist["privacy"]["contains_stream_references"])
        self.assertNotIn("session_token", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("stream_url", raw)
        self.assertNotIn("/home/jjy_laptop", raw)

    def test_admin_required_routes_api_is_advanced_only_and_derived_from_manifest(self):
        required = self.get_json("/api/admin-required-routes")
        manifest = self.get_json("/api/admin-pages")
        developer = self.html("/developer")
        dashboard = self.html("/dashboard")
        raw = json.dumps(required, ensure_ascii=False)

        self.assertEqual(required["scope"], "admin_required_routes")
        self.assertEqual(required["html_routes"], manifest["required_route_paths"])
        self.assertEqual(required["api_routes"], manifest["required_smoke_paths"])
        self.assertEqual(required["route_counts"]["html"], len(manifest["required_route_paths"]))
        self.assertEqual(required["route_counts"]["api"], len(manifest["required_smoke_paths"]))
        self.assertEqual(required["first_screen"]["renders_route"], "/login")
        self.assertEqual(required["post_login_route"], "/dashboard")
        self.assertEqual(required["raw_json_links_page"], "/developer")
        self.assertFalse(required["normal_operator_pages_expose_raw_json_links"])
        self.assertEqual(required["db_guide_route"], "/db-guide")
        self.assertEqual(required["work_status_route"], "/work-status")
        self.assertEqual(required["wifi_health_url"], "http://32.192.196.129:9620/api/health")
        self.assertTrue(required["policy"]["advanced_smoke_only"])
        self.assertTrue(required["policy"]["derived_from_admin_pages_manifest"])
        self.assertTrue(required["policy"]["login_signup_first"])
        self.assertTrue(required["policy"]["separate_pages"])
        self.assertTrue(required["policy"]["db_guide_read_only"])
        self.assertIn("/", required["html_routes"])
        self.assertIn("/login", required["html_routes"])
        self.assertIn("/dashboard", required["html_routes"])
        self.assertIn("/developer", required["html_routes"])
        self.assertIn("/api/dashboard-state", required["api_routes"])
        self.assertIn("/api/admin-required-routes", required["api_routes"])
        self.assertIn('href="/api/admin-required-routes"', developer)
        self.assertNotIn('href="/api/admin-required-routes"', dashboard)
        self.assertNotIn("session_token", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("stream_url", raw)
        self.assertNotIn("/home/jjy_laptop", raw)

    def test_admin_site_map_is_advanced_only_and_documents_page_purposes(self):
        site_map = self.get_json("/api/admin-site-map")
        raw = json.dumps(site_map, ensure_ascii=False)
        pages = {page["path"]: page for page in site_map["pages"]}
        groups = {group["key"]: group for group in site_map["groups"]}
        developer = self.html("/developer")

        self.assertEqual(site_map["scope"], "advanced_site_map_verification")
        self.assertEqual(site_map["first_screen"]["path"], "/")
        self.assertEqual(site_map["first_screen"]["title"], "로그인/회원가입")
        self.assertFalse(site_map["first_screen"]["full_dashboard_first"])
        self.assertEqual(site_map["post_login_default"], "/dashboard")
        self.assertIn("auth_first", groups)
        self.assertIn("operator", groups)
        self.assertIn("manager_db_guide", groups)
        self.assertIn("operations_link", groups)
        self.assertIn("developer_advanced", groups)
        self.assertEqual(groups["auth_first"]["page_count"], 4)
        self.assertEqual(groups["auth_first"]["paths"], ["/", "/login", "/signup", "/logout"])
        self.assertEqual(groups["operator"]["page_count"], 8)
        self.assertIn("/dashboard", groups["operator"]["paths"])
        self.assertIn("/cameras", groups["operator"]["paths"])
        self.assertIn("/events", groups["operator"]["paths"])
        self.assertEqual(pages["/"]["group"], "auth_first")
        self.assertFalse(pages["/"]["requires_browser_session"])
        self.assertFalse(pages["/"]["raw_json_links_allowed"])
        self.assertEqual(pages["/login"]["group"], "auth_first")
        self.assertEqual(pages["/login"]["purpose"], "기존 로컬 mock 계정으로 로그인")
        self.assertFalse(pages["/login"]["requires_browser_session"])
        self.assertFalse(pages["/login"]["raw_json_links_allowed"])
        self.assertEqual(pages["/signup"]["group"], "auth_first")
        self.assertEqual(pages["/signup"]["title"], "회원가입")
        self.assertIn("새 로컬 mock 관리자 계정", pages["/signup"]["purpose"])
        self.assertFalse(pages["/signup"]["requires_browser_session"])
        self.assertFalse(pages["/signup"]["raw_json_links_allowed"])
        self.assertEqual(pages["/dashboard"]["title"], "관리자 개요")
        self.assertTrue(pages["/dashboard"]["operator_visible"])
        self.assertFalse(pages["/dashboard"]["raw_json_links_allowed"])
        self.assertEqual(pages["/db-guide"]["group"], "manager_db_guide")
        self.assertFalse(pages["/db-guide"]["operator_visible"])
        self.assertFalse(pages["/db-guide"]["raw_json_links_allowed"])
        self.assertEqual(pages["/developer"]["group"], "developer_advanced")
        self.assertTrue(pages["/developer"]["raw_json_links_allowed"])
        self.assertEqual(pages["/logout"]["group"], "auth_first")
        self.assertFalse(pages["/logout"]["requires_browser_session"])
        self.assertFalse(pages["/logout"]["raw_json_links_allowed"])
        self.assertEqual(site_map["operator_policy"]["raw_json_links_page"], "/developer")
        self.assertEqual(site_map["operator_policy"]["db_guide_page"], "/db-guide")
        self.assertEqual(site_map["operator_policy"]["work_status_page"], "/work-status")
        self.assertTrue(site_map["operator_policy"]["normal_operator_pages_hide_raw_json_links"])
        self.assertIn("관리자 사이트맵", developer)
        self.assertIn("<td><code>/signup</code></td><td>회원가입</td><td>auth_first</td><td>숨김</td>", developer)
        self.assertIn("<td><code>/dashboard</code></td><td>관리자 개요</td><td>operator</td><td>숨김</td>", developer)
        self.assertIn("<td><code>/developer</code></td><td>고급/API/테스트</td><td>developer_advanced</td><td>허용</td>", developer)
        self.assertIn('href="/api/admin-site-map"', developer)
        for route in ["/dashboard", "/cameras", "/events", "/operator-checklist", "/auth", "/session", "/model", "/settings", "/db-guide", "/work-status"]:
            self.assertNotIn('href="/api/admin-site-map"', self.html(route))
        self.assertFalse(site_map["privacy"]["contains_auth_values"])
        self.assertFalse(site_map["privacy"]["contains_auth_hashes"])
        self.assertFalse(site_map["privacy"]["contains_private_paths"])
        self.assertFalse(site_map["privacy"]["contains_stream_references"])
        self.assertNotIn("session_token", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("stream_url", raw)
        self.assertNotIn("/home/jjy_laptop", raw)

    def test_admin_navigation_map_is_advanced_only_and_groups_routes(self):
        navigation = self.get_json("/api/admin-navigation")
        raw = json.dumps(navigation, ensure_ascii=False)
        groups = {group["key"]: group for group in navigation["groups"]}
        developer = self.html("/developer")

        self.assertEqual(navigation["scope"], "advanced_navigation_verification")
        self.assertEqual(navigation["first_screen"]["renders_route"], "/login")
        self.assertEqual(navigation["post_login_route"], "/dashboard")
        self.assertIn("auth_first", groups)
        self.assertIn("operator", groups)
        self.assertIn("manager_db_guide", groups)
        self.assertIn("work_status", groups)
        self.assertIn("developer_advanced", groups)
        self.assertIn({"path": "/dashboard", "label": "관리자 개요"}, groups["operator"]["routes"])
        self.assertIn({"path": "/cameras", "label": "카메라 관리"}, groups["operator"]["routes"])
        self.assertIn({"path": "/events", "label": "이벤트/처리"}, groups["operator"]["routes"])
        self.assertIn({"path": "/db-guide", "label": "DB 확인"}, groups["manager_db_guide"]["routes"])
        self.assertIn({"path": "/work-status", "label": "작업 현황"}, groups["work_status"]["routes"])
        self.assertIn({"path": "/developer", "label": "고급/API"}, groups["developer_advanced"]["routes"])
        self.assertEqual(navigation["operator_policy"]["raw_json_links_page"], "/developer")
        self.assertEqual(navigation["operator_policy"]["db_guide_route"], "/db-guide")
        self.assertEqual(navigation["operator_policy"]["work_status_route"], "/work-status")
        self.assertTrue(navigation["operator_policy"]["normal_pages_hide_raw_json_links"])
        self.assertIn({"from": "/login", "to": "/dashboard"}, navigation["route_flow"])
        self.assertIn({"from": "/work-status", "to": "/developer"}, navigation["route_flow"])
        self.assertIn('href="/api/admin-navigation"', developer)
        for route in ["/dashboard", "/cameras", "/events", "/operator-checklist", "/auth", "/session", "/model", "/settings", "/db-guide", "/work-status"]:
            self.assertNotIn('href="/api/admin-navigation"', self.html(route))
        self.assertFalse(navigation["privacy"]["contains_auth_token_values"])
        self.assertFalse(navigation["privacy"]["contains_auth_hashes"])
        self.assertFalse(navigation["privacy"]["contains_private_paths"])
        self.assertNotIn("session_token", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("stream_url", raw)
        self.assertNotIn("/home/jjy_laptop", raw)

    def test_admin_render_check_verifies_visible_multi_page_split(self):
        check = self.get_json("/api/admin-render-check")
        raw = json.dumps(check, ensure_ascii=False)
        routes = {route["path"]: route for route in check["routes"]}
        developer = self.html("/developer")
        required_visible_routes = {
            "/": ("로그인 / 회원가입", "auth_first"),
            "/login": ("로그인 / 회원가입", "auth_first"),
            "/signup": ("로그인 / 회원가입", "auth_first"),
            "/dashboard": ("관리자 개요", "operator"),
            "/cameras": ("카메라 관리", "operator"),
            "/events": ("이벤트/처리 workflow", "operator"),
            "/auth": ("인증/세션 관리", "operator"),
            "/model": ("모델/YOLO 상태", "operator"),
            "/settings": ("운영 설정", "operator"),
            "/developer": ("고급/API/테스트", "developer_advanced"),
            "/db-guide": ("DB 확인 안내", "manager_db_guide"),
            "/work-status": ("작업 현황", "operations_link"),
            "/logout": ("로그아웃", "auth_first"),
        }

        self.assertTrue(check["ok"])
        self.assertGreaterEqual(check["route_count"], 18)
        self.assertEqual(check["summary"]["checked_route_count"], check["route_count"])
        self.assertEqual(check["summary"]["failed_route_count"], 0)
        self.assertEqual(check["summary"]["failed_routes"], [])
        self.assertTrue(check["summary"]["developer_page_included"])
        self.assertGreaterEqual(check["summary"]["group_counts"]["operator"], 8)
        self.assertEqual(check["summary"]["group_counts"]["developer_advanced"], 2)
        for route, (title, group) in required_visible_routes.items():
            self.assertIn(route, routes)
            self.assertEqual(routes[route]["group"], group)
            self.assertTrue(routes[route]["checks"]["title_present"], route)
            rendered_html = self.html(route)
            self.assertIn(title, rendered_html)
            self.assertIn("관리자 페이지 이동 흐름", rendered_html)
        for route in ["/dashboard", "/cameras", "/events", "/auth", "/model", "/settings", "/db-guide", "/work-status"]:
            self.assertNotIn('href="/api/health"', self.html(route))
        self.assertIn('href="/api/health"', developer)
        self.assertIn("sqlite3 -readonly", self.html("/db-guide"))
        self.assertIn("dashboardworker와 qaworker는", self.html("/work-status"))
        self.assertEqual(routes["/"]["renders_as"], "/login")
        self.assertEqual(routes["/"]["group"], "auth_first")
        self.assertTrue(routes["/"]["checks"]["login_signup_visible"])
        self.assertTrue(routes["/"]["checks"]["login_destination_shortcuts_visible"])
        self.assertTrue(routes["/"]["checks"]["auth_landing_not_dashboard"])
        self.assertTrue(routes["/"]["checks"]["top_nav_uses_page_routes"])
        self.assertTrue(routes["/"]["checks"]["top_nav_is_grouped"])
        self.assertTrue(routes["/"]["checks"]["operator_core_nav_visible"])
        self.assertTrue(routes["/"]["checks"]["manager_advanced_nav_visible"])
        self.assertTrue(routes["/"]["checks"]["landing_has_success_path_notice"])
        self.assertEqual(routes["/overview"]["renders_as"], "/dashboard")
        self.assertTrue(routes["/dashboard"]["checks"]["raw_api_links_allowed_only_when_expected"])
        self.assertTrue(routes["/cameras"]["checks"]["raw_api_links_allowed_only_when_expected"])
        self.assertTrue(routes["/events"]["checks"]["raw_api_links_allowed_only_when_expected"])
        self.assertTrue(routes["/auth"]["checks"]["raw_api_links_allowed_only_when_expected"])
        self.assertTrue(routes["/model"]["checks"]["raw_api_links_allowed_only_when_expected"])
        self.assertTrue(routes["/settings"]["checks"]["raw_api_links_allowed_only_when_expected"])
        self.assertTrue(routes["/developer"]["checks"]["raw_api_links_allowed_only_when_expected"])
        self.assertTrue(routes["/api-tools"]["checks"]["raw_api_links_allowed_only_when_expected"])
        self.assertTrue(routes["/db-guide"]["checks"]["db_readonly_guide_visible"])
        self.assertTrue(routes["/db-guide"]["checks"]["db_readonly_commands_only_on_db_guide"])
        for route in ["/dashboard", "/cameras", "/events", "/auth", "/session", "/model", "/settings", "/developer", "/work-status"]:
            self.assertTrue(routes[route]["checks"]["db_readonly_commands_only_on_db_guide"])
        self.assertTrue(routes["/"]["checks"]["client_auth_gate_policy"])
        self.assertTrue(routes["/"]["checks"]["login_redirect_policy"])
        self.assertTrue(routes["/"]["checks"]["route_flow_navigation_visible"])
        self.assertTrue(routes["/dashboard"]["checks"]["route_flow_navigation_visible"])
        self.assertTrue(routes["/dashboard"]["checks"]["top_nav_uses_page_routes"])
        self.assertTrue(routes["/dashboard"]["checks"]["top_nav_is_grouped"])
        self.assertTrue(routes["/dashboard"]["checks"]["operator_core_nav_visible"])
        self.assertTrue(routes["/dashboard"]["checks"]["manager_advanced_nav_visible"])
        self.assertTrue(routes["/developer"]["checks"]["route_flow_navigation_visible"])
        self.assertTrue(routes["/developer"]["checks"]["top_nav_uses_page_routes"])
        self.assertTrue(routes["/developer"]["checks"]["top_nav_is_grouped"])
        self.assertTrue(routes["/login"]["checks"]["client_auth_gate_policy"])
        self.assertTrue(routes["/signup"]["checks"]["client_auth_gate_policy"])
        self.assertTrue(routes["/logout"]["checks"]["client_auth_gate_policy"])
        self.assertTrue(routes["/logout"]["checks"]["login_redirect_policy"])
        self.assertTrue(routes["/logout"]["checks"]["route_flow_navigation_visible"])
        for protected_route in ["/dashboard", "/cameras", "/events", "/auth", "/session", "/model", "/settings", "/developer", "/db-guide", "/work-status"]:
            self.assertTrue(routes[protected_route]["checks"]["client_auth_gate_policy"])
            self.assertTrue(routes[protected_route]["checks"]["login_redirect_policy"])
        self.assertTrue(check["policy"]["first_screen_login_signup"])
        self.assertTrue(check["policy"]["normal_operator_pages_hide_raw_json_links"])
        self.assertTrue(check["policy"]["developer_page_owns_raw_json_links"])
        self.assertTrue(check["policy"]["db_guide_uses_read_only_commands"])
        self.assertTrue(check["policy"]["db_read_only_commands_visible_only_on_db_guide"])
        self.assertTrue(check["policy"]["protected_pages_require_login_gate"])
        self.assertTrue(check["policy"]["auth_first_pages_skip_login_gate"])
        self.assertTrue(check["policy"]["route_flow_navigation_visible"])
        self.assertTrue(check["policy"]["top_navigation_uses_separate_routes"])
        self.assertTrue(check["policy"]["top_navigation_grouped_by_user_task"])
        self.assertTrue(check["policy"]["landing_success_path_explained"])
        self.assertFalse(check["policy"]["contains_rendered_html"])
        self.assertFalse(check["privacy"]["exposes_session_values"])
        self.assertFalse(check["privacy"]["contains_auth_hashes"])
        self.assertFalse(check["privacy"]["contains_private_paths"])
        self.assertIn('href="/api/admin-render-check"', developer)
        self.assertIn("렌더링 self-check 요약", developer)
        self.assertIn("서버가 로그인/회원가입 첫 화면, 별도 관리자 route, raw JSON 격리, DB 안내 노출을 HTML 렌더링 기준으로 점검한 결과입니다.", developer)
        self.assertIn("<tr><td>점검 상태</td><td>통과</td></tr>", developer)
        self.assertIn("<tr><td>실패 route 수</td><td>0</td></tr>", developer)
        self.assertIn("<tr><td>developer 페이지 포함</td><td>false</td></tr>", developer)
        self.assertIn("전체 developer 페이지까지 포함한 원문 점검은 <code>/api/admin-render-check</code>에서 확인합니다.", developer)
        for route in ["/dashboard", "/cameras", "/events", "/operator-checklist", "/auth", "/session", "/model", "/settings"]:
            self.assertNotIn('href="/api/admin-render-check"', self.html(route))
            self.assertNotIn("렌더링 self-check 요약", self.html(route))
        self.assertNotIn("session_token", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("stream_url", raw)
        self.assertNotIn("/home/jjy_laptop", raw)

    def test_admin_live_check_lists_required_live_routes_without_secret_data(self):
        live_check = self.get_json("/api/admin-live-check")
        raw = json.dumps(live_check, ensure_ascii=False)
        developer_html = self.html("/developer")
        dashboard_html = self.html("/dashboard")

        self.assertTrue(live_check["ok"])
        self.assertEqual(live_check["scope"], "admin_live_route_check")
        self.assertEqual(live_check["local_base_url"], "http://127.0.0.1:9620/")
        self.assertEqual(live_check["wifi_health_url"], "http://32.192.196.129:9620/api/health")
        for path in ("/", "/login", "/signup", "/dashboard", "/cameras", "/events", "/auth", "/model", "/developer", "/db-guide", "/work-status"):
            self.assertIn(path, live_check["html_paths"])
        for path in ("/api/health", "/api/summary", "/api/dashboard-state", "/api/status", "/api/network/health-links", "/api/admin-render-check", "/api/db/inspection"):
            self.assertIn(path, live_check["api_paths"])
        command_by_label = {command["label"]: command for command in live_check["operator_smoke_commands"]}
        self.assertEqual(command_by_label["local health"]["command"], "curl -fsS http://127.0.0.1:9620/api/health")
        self.assertEqual(command_by_label["local summary"]["command"], "curl -fsS http://127.0.0.1:9620/api/summary")
        self.assertEqual(command_by_label["local dashboard-state"]["command"], "curl -fsS http://127.0.0.1:9620/api/dashboard-state")
        self.assertEqual(command_by_label["local status"]["command"], "curl -fsS http://127.0.0.1:9620/api/status")
        self.assertEqual(
            command_by_label["Wi-Fi health"]["command"],
            "curl -fsS --max-time 5 http://32.192.196.129:9620/api/health",
        )
        self.assertEqual(command_by_label["Wi-Fi health"]["note"], "host_network_may_timeout_even_when_local_9620_is_ok")
        self.assertEqual(live_check["browser_sequence"][0]["path"], "/")
        self.assertIn("로그인/회원가입 첫 화면", live_check["browser_sequence"][0]["expected"])
        self.assertEqual(live_check["browser_sequence"][1]["path"], "/signup")
        self.assertIn("회원가입 선택 화면", live_check["browser_sequence"][1]["expected"])
        self.assertIn("SQLite 읽기 전용 DB 확인 안내", live_check["browser_sequence"][-1]["expected"])
        self.assertIn('href="/api/admin-live-check"', developer_html)
        self.assertIn("라이브 smoke 명령", developer_html)
        self.assertIn("host_network_may_timeout_even_when_local_9620_is_ok", developer_html)
        self.assertNotIn('href="/api/admin-live-check"', dashboard_html)
        self.assertNotIn("라이브 smoke 명령", dashboard_html)
        self.assertFalse(live_check["privacy"]["contains_auth_hashes"])
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("stream_url", raw)
        self.assertNotIn("/home/jjy_laptop", raw)

    def test_admin_live_smoke_targets_expose_local_and_wifi_urls_only_in_developer_page(self):
        targets = self.get_json("/api/admin-live-smoke-targets")
        raw = json.dumps(targets, ensure_ascii=False)
        developer_html = self.html("/developer")
        dashboard_html = self.html("/dashboard")
        html_by_path = {target["path"]: target for target in targets["html_targets"]}
        api_by_path = {target["path"]: target for target in targets["api_targets"]}

        self.assertEqual(targets["scope"], "advanced_live_smoke_targets")
        self.assertEqual(targets["local_base_url"], "http://127.0.0.1:9620/")
        self.assertEqual(targets["wifi_base_url"], "http://32.192.196.129:9620/")
        self.assertEqual(targets["wifi_health_url"], "http://32.192.196.129:9620/api/health")
        self.assertEqual(html_by_path["/"]["expected_title"], "로그인 / 회원가입")
        self.assertEqual(html_by_path["/dashboard"]["local_url"], "http://127.0.0.1:9620/dashboard")
        self.assertEqual(html_by_path["/dashboard"]["wifi_url"], "http://32.192.196.129:9620/dashboard")
        self.assertEqual(api_by_path["/api/health"]["local_command"], "curl -fsS http://127.0.0.1:9620/api/health")
        self.assertEqual(
            api_by_path["/api/dashboard-state"]["wifi_command"],
            "curl -fsS --max-time 5 http://32.192.196.129:9620/api/dashboard-state",
        )
        for path in ("/api/health", "/api/summary", "/api/dashboard-state", "/api/status"):
            self.assertIn(path, targets["required_local_api_smoke"])
            self.assertIn(path, api_by_path)
        for path in ("/", "/login", "/signup", "/dashboard", "/cameras", "/events", "/developer", "/api-tools", "/db-guide", "/work-status"):
            self.assertIn(path, targets["required_local_html_smoke"])
            self.assertIn(path, html_by_path)
        self.assertEqual(html_by_path["/signup"]["expected_title"], "로그인 / 회원가입")
        self.assertEqual(html_by_path["/signup"]["purpose"], "signup_landing")
        self.assertEqual(html_by_path["/signup"]["local_command"], "curl -fsS http://127.0.0.1:9620/signup")
        self.assertEqual(html_by_path["/signup"]["wifi_command"], "curl -fsS --max-time 5 http://32.192.196.129:9620/signup")
        self.assertTrue(targets["policy"]["does_not_probe_network"])
        self.assertTrue(targets["policy"]["developer_page_only"])
        self.assertFalse(targets["policy"]["normal_operator_pages_show_raw_json_links"])
        self.assertIn('href="/api/admin-live-smoke-targets"', developer_html)
        self.assertNotIn('href="/api/admin-live-smoke-targets"', dashboard_html)
        self.assertFalse(targets["privacy"]["contains_auth_hashes"])
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("stream_url", raw)
        self.assertNotIn("/home/jjy_laptop", raw)

    def test_admin_live_smoke_result_runs_local_self_check_from_developer_page_only(self):
        result = self.get_json("/api/admin-live-smoke-result")
        raw = json.dumps(result, ensure_ascii=False)
        developer_html = self.html("/developer")
        dashboard_html = self.html("/dashboard")
        html_by_path = {row["path"]: row for row in result["local"]["html"]}
        api_by_path = {row["path"]: row for row in result["local"]["api"]}

        self.assertTrue(result["ok"])
        self.assertEqual(result["scope"], "advanced_live_smoke_result")
        self.assertEqual(result["raw_json_link_visible_only_on"], "/developer")
        self.assertEqual(result["local"]["base_url"], f"http://127.0.0.1:{self.port}/")
        self.assertTrue(result["summary"]["local_ok"])
        self.assertFalse(result["summary"]["wifi_checked"])
        self.assertIsNone(result["summary"]["wifi_health_ok"])
        self.assertEqual(result["summary"]["local_html_checked"], 11)
        self.assertEqual(result["summary"]["local_api_checked"], 4)
        self.assertEqual(result["summary"]["failed_local_paths"], [])
        self.assertEqual(result["summary"]["failed_wifi_paths"], [])
        self.assertIn("/api/dashboard-state", result["summary"]["required_local_api_smoke"])
        self.assertIn("/dashboard", result["summary"]["required_local_html_smoke"])
        self.assertIn("Wi-Fi health는 include_wifi=1로 별도 확인", result["summary"]["operator_message_ko"])
        self.assertFalse(result["wifi"]["checked"])
        self.assertEqual(result["wifi"]["health_url"], "http://32.192.196.129:9620/api/health")
        self.assertEqual(result["wifi"]["interpretation"]["required_url"], "http://32.192.196.129:9620/api/health")
        self.assertTrue(result["wifi"]["interpretation"]["local_health_is_primary_evidence"])
        self.assertEqual(result["wifi"]["interpretation"]["timeout_category_when_local_ok"], "network_path_or_firewall")
        self.assertTrue(result["wifi"]["interpretation"]["do_not_block_local_live_reflection_on_wifi_timeout"])
        self.assertTrue(result["policy"]["developer_page_only"])
        self.assertFalse(result["policy"]["response_bodies_returned"])
        for path in (
            "/",
            "/login",
            "/dashboard",
            "/cameras",
            "/events",
            "/auth",
            "/model",
            "/settings",
            "/developer",
            "/db-guide",
            "/work-status",
        ):
            self.assertIn(path, html_by_path)
            self.assertTrue(html_by_path[path]["ok"])
            self.assertEqual(html_by_path[path]["status_code"], 200)
            self.assertTrue(html_by_path[path]["expected_text_found"])
            self.assertIn("text/html", html_by_path[path]["content_type"])
        for path in ("/api/health", "/api/summary", "/api/dashboard-state", "/api/status"):
            self.assertIn(path, api_by_path)
            self.assertTrue(api_by_path[path]["ok"])
            self.assertEqual(api_by_path[path]["status_code"], 200)
            self.assertTrue(api_by_path[path]["expected_text_found"])
            self.assertIn("application/json", api_by_path[path]["content_type"])
        self.assertIn('href="/api/admin-live-smoke-result"', developer_html)
        self.assertNotIn('href="/api/admin-live-smoke-result"', dashboard_html)
        self.assertFalse(result["privacy"]["contains_auth_hashes"])
        self.assertNotIn("로그인 / 회원가입", raw)
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("stream_url", raw)
        self.assertNotIn("/home/jjy_laptop", raw)

    def test_admin_post_restart_smoke_summary_is_developer_only_and_local_authoritative(self):
        summary = self.get_json("/api/admin-post-restart-smoke-summary")
        raw = json.dumps(summary, ensure_ascii=False)
        developer_html = self.html("/developer")
        dashboard_html = self.html("/dashboard")

        self.assertTrue(summary["ok"])
        self.assertEqual(summary["scope"], "admin_post_restart_smoke_summary")
        self.assertEqual(summary["raw_json_link_visible_only_on"], "/developer")
        self.assertEqual(summary["local_base_url"], f"http://127.0.0.1:{self.port}/")
        self.assertEqual(summary["wifi_health_url"], "http://32.192.196.129:9620/api/health")
        self.assertTrue(summary["required_api_smoke_ok"])
        self.assertTrue(summary["required_html_smoke_ok"])
        self.assertEqual(summary["failed_local_paths"], [])
        for path in ("/api/health", "/api/summary", "/api/dashboard-state", "/api/status"):
            self.assertIn(path, summary["required_api_smoke"])
        for path in ("/", "/login", "/dashboard", "/cameras", "/events", "/auth", "/model", "/settings", "/developer", "/db-guide", "/work-status"):
            self.assertIn(path, summary["required_html_smoke"])
        self.assertFalse(summary["wifi_health"]["checked"])
        self.assertIn("네트워크 경로/방화벽 문제", summary["wifi_health"]["timeout_when_local_ok_means_ko"])
        self.assertTrue(summary["policy"]["developer_page_only"])
        self.assertTrue(summary["policy"]["local_health_summary_dashboard_state_status_required"])
        self.assertTrue(summary["policy"]["wifi_health_is_informational_when_local_ok"])
        self.assertIn("Wi-Fi health는 별도 네트워크 경로 확인 항목", summary["operator_message_ko"])
        self.assertIn('href="/api/admin-post-restart-smoke-summary"', developer_html)
        self.assertNotIn('href="/api/admin-post-restart-smoke-summary"', dashboard_html)
        self.assertFalse(summary["privacy"]["contains_auth_hashes"])
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("stream_url", raw)
        self.assertNotIn("/home/jjy_laptop", raw)

    def test_network_health_links_are_developer_only_and_privacy_safe(self):
        links = self.get_json("/api/network/health-links")
        summary = self.get_json("/api/network/health-summary")
        raw = json.dumps({"links": links, "summary": summary}, ensure_ascii=False)
        developer_html = self.html("/developer")
        dashboard_html = self.html("/dashboard")
        work_status_html = self.html("/work-status")

        self.assertEqual(links["scope"], "admin_network_health_links")
        self.assertEqual(links["local"]["health_url"], "http://127.0.0.1:9620/api/health")
        self.assertEqual(links["wifi"]["health_url"], "http://32.192.196.129:9620/api/health")
        self.assertEqual(links["wifi"]["command"], "curl -fsS --max-time 5 http://32.192.196.129:9620/api/health")
        self.assertTrue(links["policy"]["does_not_probe_network"])
        self.assertFalse(links["policy"]["normal_operator_pages_show_raw_json_links"])
        self.assertEqual(summary["scope"], "operator_network_health_summary")
        self.assertEqual(summary["primary_check"]["command"], "curl -fsS http://127.0.0.1:9620/api/health")
        self.assertTrue(summary["primary_check"]["authoritative_when_wifi_times_out"])
        self.assertEqual(summary["wifi_check"]["timeout_note"], "host_network_may_timeout_even_when_local_9620_is_ok")
        self.assertEqual(summary["wifi_interpretation"]["required_url"], "http://32.192.196.129:9620/api/health")
        self.assertTrue(summary["wifi_interpretation"]["local_health_is_primary_evidence"])
        self.assertEqual(summary["wifi_interpretation"]["timeout_category_when_local_ok"], "network_path_or_firewall")
        self.assertTrue(summary["wifi_interpretation"]["do_not_block_local_live_reflection_on_wifi_timeout"])
        self.assertIn("네트워크 경로/방화벽 문제", summary["wifi_interpretation"]["operator_message_ko"])
        self.assertTrue(summary["post_restart_smoke"]["required"])
        smoke_by_label = {command["label"]: command for command in summary["post_restart_smoke"]["commands"]}
        self.assertEqual(smoke_by_label["health"]["command"], "curl -fsS http://127.0.0.1:9620/api/health")
        self.assertEqual(smoke_by_label["summary"]["command"], "curl -fsS http://127.0.0.1:9620/api/summary")
        self.assertEqual(smoke_by_label["dashboard-state"]["command"], "curl -fsS http://127.0.0.1:9620/api/dashboard-state")
        self.assertEqual(smoke_by_label["status"]["command"], "curl -fsS http://127.0.0.1:9620/api/status")
        self.assertTrue(summary["post_restart_smoke"]["local_authoritative"])
        self.assertTrue(summary["html_route_smoke"]["required"])
        self.assertTrue(summary["html_route_smoke"]["local_authoritative"])
        html_smoke_by_path = {route["path"]: route for route in summary["html_route_smoke"]["routes"]}
        for path in ("/", "/dashboard", "/cameras", "/events", "/auth", "/model", "/developer", "/db-guide", "/work-status", "/cctv-live"):
            self.assertIn(path, html_smoke_by_path)
            self.assertTrue(html_smoke_by_path[path]["command"].startswith("curl -fsS http://127.0.0.1:9620"))
        self.assertEqual(html_smoke_by_path["/"]["expected"], "로그인 / 회원가입 first screen")
        self.assertEqual(html_smoke_by_path["/cctv-live"]["expected"], "CCTV 실시간 관제 page")
        self.assertIn("raw JSON links remain on /developer only", summary["html_route_smoke"]["success_criteria"])
        self.assertEqual(summary["visible_pages"]["work_status"], "/work-status")
        self.assertTrue(summary["policy"]["safe_for_work_status_page"])
        self.assertEqual(summary["policy"]["raw_json_link_visible_only_on"], "/developer")
        self.assertIn('href="/api/network/health-links"', developer_html)
        self.assertIn('href="/api/network/health-summary"', developer_html)
        self.assertNotIn('href="/api/network/health-links"', dashboard_html)
        self.assertNotIn('href="/api/network/health-summary"', dashboard_html)
        self.assertNotIn('href="/api/network/health-summary"', work_status_html)
        self.assertIn("9620 접속 점검 순서", work_status_html)
        self.assertIn("<td>1</td><td>로컬 9620 health</td><td><code>curl -fsS http://127.0.0.1:9620/api/health</code></td>", work_status_html)
        self.assertIn("<td>2</td><td>Wi-Fi 9620 health</td><td><code>curl -fsS --max-time 5 http://32.192.196.129:9620/api/health</code></td>", work_status_html)
        self.assertIn("Wi-Fi health 판정 기준", work_status_html)
        self.assertIn("로컬 9620 health가 정상이면 Wi-Fi health timeout은 앱 장애가 아니라 네트워크 경로/방화벽 문제로 먼저 분리합니다.", work_status_html)
        self.assertIn("<tr><td>필수 Wi-Fi health URL</td><td><code>http://32.192.196.129:9620/api/health</code></td></tr>", work_status_html)
        self.assertIn("<tr><td>로컬 정상 시 Wi-Fi timeout 분류</td><td>network_path_or_firewall</td></tr>", work_status_html)
        self.assertIn("<tr><td>라이브 반영 차단 여부</td><td>true</td></tr>", work_status_html)
        self.assertIn("재시작 후 필수 smoke", work_status_html)
        self.assertIn("<td>health</td><td><code>curl -fsS http://127.0.0.1:9620/api/health</code></td>", work_status_html)
        self.assertIn("<td>summary</td><td><code>curl -fsS http://127.0.0.1:9620/api/summary</code></td>", work_status_html)
        self.assertIn("<td>dashboard-state</td><td><code>curl -fsS http://127.0.0.1:9620/api/dashboard-state</code></td>", work_status_html)
        self.assertIn("<td>status</td><td><code>curl -fsS http://127.0.0.1:9620/api/status</code></td>", work_status_html)
        self.assertIn("raw JSON 본문 링크는 고급/API 화면에만 둡니다.", work_status_html)
        self.assertNotIn("/api/network/health-summary", self.html("/cameras"))
        self.assertNotIn("/api/network/health-summary", self.html("/events"))
        self.assertNotIn("/api/network/health-summary", self.html("/auth"))
        self.assertFalse(links["privacy"]["contains_auth_hashes"])
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("session_token", raw)
        self.assertNotIn("stream_url", raw)
        self.assertNotIn("/home/jjy_laptop", raw)

    def test_admin_wifi_route_checklist_is_visible_on_work_status_and_raw_only_on_developer(self):
        checklist = self.get_json("/api/admin-wifi-route-checklist")
        developer_html = self.html("/developer")
        work_status_html = self.html("/work-status")
        dashboard_html = self.html("/dashboard")
        raw = json.dumps(checklist, ensure_ascii=False)
        html_by_path = {route["path"]: route for route in checklist["html_routes"]}
        api_by_path = {route["path"]: route for route in checklist["api_routes"]}

        self.assertEqual(checklist["scope"], "admin_wifi_route_checklist")
        self.assertEqual(checklist["wifi_base_url"], "http://32.192.196.129:9620/")
        self.assertTrue(checklist["policy"]["does_not_probe_network"])
        self.assertTrue(checklist["policy"]["wifi_urls_are_targets_not_probe_results"])
        self.assertEqual(checklist["policy"]["developer_raw_json_page"], "/developer")
        self.assertTrue(checklist["policy"]["work_status_summary_visible"])
        self.assertFalse(checklist["policy"]["normal_operator_pages_show_raw_json_links"])
        self.assertEqual(checklist["required_visible_outcomes"]["first_screen"], "/")
        self.assertEqual(checklist["required_visible_outcomes"]["post_login_home"], "/dashboard")
        self.assertEqual(checklist["required_visible_outcomes"]["raw_json_links_visible_only_on"], "/developer")
        self.assertEqual(checklist["required_visible_outcomes"]["db_read_only_commands_visible_only_on"], "/db-guide")

        for path in ("/", "/login", "/dashboard", "/cameras", "/events", "/auth", "/model", "/settings", "/developer", "/db-guide", "/work-status", "/cctv-live"):
            self.assertIn(path, html_by_path)
            self.assertTrue(html_by_path[path]["wifi_url"].startswith("http://32.192.196.129:9620"))
            self.assertTrue(html_by_path[path]["wifi_command"].startswith("curl -fsS --max-time 5 http://32.192.196.129:9620"))
        for path in ("/api/health", "/api/summary", "/api/dashboard-state", "/api/status"):
            self.assertIn(path, api_by_path)
            self.assertEqual(api_by_path[path]["expected_ko"], "HTTP 200과 공개 JSON 응답")

        self.assertIn('href="/api/admin-wifi-route-checklist"', developer_html)
        self.assertNotIn('href="/api/admin-wifi-route-checklist"', dashboard_html)
        self.assertNotIn('href="/api/admin-wifi-route-checklist"', work_status_html)
        self.assertIn("Wi-Fi route 체크리스트", work_status_html)
        self.assertIn("<td>로그인/회원가입 첫 화면</td><td><code>http://32.192.196.129:9620/</code></td>", work_status_html)
        self.assertIn("<td>관리자 개요</td><td><code>http://32.192.196.129:9620/dashboard</code></td>", work_status_html)
        self.assertIn("<td>CCTV 실시간 관제</td><td><code>http://32.192.196.129:9620/cctv-live</code></td>", work_status_html)
        self.assertIn("<td><code>/api/dashboard-state</code></td><td><code>curl -fsS --max-time 5 http://32.192.196.129:9620/api/dashboard-state</code></td>", work_status_html)
        self.assertIn("네트워크 경로/방화벽 문제", work_status_html)
        self.assertFalse(checklist["privacy"]["contains_auth_hashes"])
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("session_token", raw)
        self.assertNotIn("stream_url", raw)
        self.assertNotIn("/home/jjy_laptop", raw)

    def test_admin_completion_status_summarizes_priority_zero_without_secret_data(self):
        completion = self.get_json("/api/admin-completion-status")
        readiness = self.get_json("/api/admin-operator-readiness")
        raw = json.dumps({"completion": completion, "readiness": readiness}, ensure_ascii=False)
        developer_html = self.html("/developer")

        self.assertTrue(completion["ok"])
        self.assertEqual(completion["scope"], "priority_0_admin_ui_completion")
        self.assertEqual(completion["summary"]["post_login_route"], "/dashboard")
        self.assertEqual(completion["summary"]["raw_json_links_page"], "/developer")
        self.assertEqual(completion["summary"]["db_guide_route"], "/db-guide")
        self.assertEqual(completion["summary"]["work_status_route"], "/work-status")
        self.assertGreaterEqual(completion["summary"]["checked_render_routes"], 18)
        self.assertEqual(completion["summary"]["failed_render_routes"], 0)
        done_by_item = {item["item"]: item for item in completion["definition_of_done_checks"]}
        title_by_path = {item["path"]: item for item in completion["page_title_matrix"]}
        self.assertEqual(done_by_item["첫 화면 로그인/회원가입"]["route"], "/")
        self.assertEqual(done_by_item["관리자 기능 별도 페이지"]["route"], "/dashboard /cameras /cctv-live /events /auth /model /settings")
        self.assertEqual(done_by_item["raw JSON 고급/API 격리"]["route"], "/developer")
        self.assertEqual(done_by_item["DB 읽기 전용 확인 안내"]["route"], "/db-guide")
        self.assertEqual(done_by_item["작업 현황 분리"]["route"], "/work-status")
        self.assertIn("/ and /login render 로그인 / 회원가입 before dashboard", done_by_item["첫 화면 로그인/회원가입"]["evidence"])
        self.assertIn("normal operator pages hide /api links", done_by_item["raw JSON 고급/API 격리"]["evidence"])
        self.assertIn("SQLite path and sqlite3 -readonly commands", done_by_item["DB 읽기 전용 확인 안내"]["evidence"])
        outcome_names = {item["name"] for item in completion["visible_outcomes"]}
        self.assertIn("첫 화면 로그인/회원가입", outcome_names)
        self.assertIn("관리자 기능 별도 페이지", outcome_names)
        self.assertIn("고급/API raw JSON 격리", outcome_names)
        self.assertIn("DB 읽기 전용 확인 안내", outcome_names)
        self.assertIn("9520 작업 현황 분리", outcome_names)
        self.assertTrue(all(item["ok"] for item in completion["visible_outcomes"]))
        self.assertTrue(all(item["ok"] for item in completion["definition_of_done_checks"]))
        self.assertEqual(title_by_path["/login"]["title"], "로그인/회원가입")
        self.assertEqual(title_by_path["/dashboard"]["title"], "관리자 개요")
        self.assertEqual(title_by_path["/cameras"]["group"], "operator")
        self.assertEqual(title_by_path["/developer"]["group"], "developer_advanced")
        self.assertTrue(title_by_path["/developer"]["raw_json_links_allowed"])
        self.assertFalse(title_by_path["/dashboard"]["raw_json_links_allowed"])
        self.assertFalse(title_by_path["/db-guide"]["raw_json_links_allowed"])
        self.assertTrue(completion["operator_policy"]["landing_is_login_signup"])
        self.assertTrue(completion["operator_policy"]["normal_pages_hide_raw_json_links"])
        self.assertTrue(completion["operator_policy"]["developer_page_owns_api_tools"])
        self.assertTrue(completion["operator_policy"]["db_commands_are_read_only"])
        self.assertEqual(completion["urls"]["wifi_health"], "http://32.192.196.129:9620/api/health")
        self.assertIn('href="/api/admin-completion-status"', developer_html)
        self.assertIn('href="/api/admin-operator-readiness"', developer_html)
        for route in ["/dashboard", "/cameras", "/events", "/operator-checklist", "/auth", "/session", "/model", "/settings", "/db-guide", "/work-status"]:
            self.assertNotIn('href="/api/admin-completion-status"', self.html(route))
            self.assertNotIn('href="/api/admin-operator-readiness"', self.html(route))
        self.assertFalse(completion["privacy"]["contains_auth_token_values"])
        self.assertFalse(completion["privacy"]["contains_auth_hashes"])
        self.assertFalse(completion["privacy"]["contains_private_paths"])
        self.assertFalse(completion["privacy"]["contains_stream_references"])
        self.assertTrue(readiness["ok"])
        self.assertEqual(readiness["first_screen"]["path"], "/")
        self.assertEqual(readiness["first_screen"]["title"], "로그인/회원가입")
        self.assertTrue(readiness["first_screen"]["login_signup_first"])
        self.assertEqual(readiness["summary"]["raw_json_links_page"], "/developer")
        self.assertEqual(readiness["summary"]["db_guide_route"], "/db-guide")
        self.assertEqual(readiness["summary"]["work_status_route"], "/work-status")
        self.assertEqual(readiness["summary"]["failed_route_count"], 0)
        self.assertIn({"path": "/dashboard", "title": "관리자 개요"}, readiness["operator_routes"])
        self.assertIn({"path": "/cameras", "title": "카메라 관리"}, readiness["operator_routes"])
        self.assertIn({"path": "/events", "title": "이벤트/처리 workflow"}, readiness["operator_routes"])
        self.assertIn({"path": "/db-guide", "title": "DB 확인 안내"}, readiness["manager_routes"])
        self.assertEqual(readiness["operator_text"]["status"], "다중 페이지 관리자 UI 사용 가능")
        self.assertIn("9620 첫 화면에서 로그인/회원가입", readiness["operator_text"]["next"])
        self.assertTrue(readiness["policy"]["normal_operator_payload"])
        self.assertFalse(readiness["policy"]["raw_json_links_rendered"])
        self.assertFalse(readiness["policy"]["contains_session_values"])
        self.assertFalse(readiness["policy"]["contains_auth_hashes"])
        self.assertFalse(readiness["policy"]["contains_private_paths"])
        self.assertFalse(readiness["policy"]["contains_stream_references"])
        self.assertNotIn("session_token", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("stream_url", raw)
        self.assertNotIn("/home/jjy_laptop", raw)

    def test_nontechnical_admin_flow_is_login_first_and_page_split(self):
        completion = self.get_json("/api/admin-completion-status")
        landing_html = self.html("/")
        overview_html = self.html("/dashboard")
        developer_html = self.html("/developer")
        db_guide_html = self.html("/db-guide")
        work_status_html = self.html("/work-status")

        self.assertTrue(completion["ok"])
        self.assertIn("로그인 / 회원가입", landing_html)
        self.assertIn("이 랜딩 화면은 관리자 전체 대시보드가 아니라 인증 시작점입니다.", landing_html)
        self.assertIn("운영/매니저/고급 경계", landing_html)
        self.assertIn("일반 운영 메뉴", landing_html)
        self.assertIn("매니저 확인 메뉴", landing_html)
        self.assertIn("고급/API 전용 메뉴", landing_html)
        self.assertIn('<a href="/dashboard">/dashboard</a>', landing_html)
        self.assertIn('<a href="/db-guide">/db-guide</a>', landing_html)
        self.assertIn('<a href="/developer">/developer</a>', landing_html)
        self.assertIn("이 표에는 <code>/api</code> raw 링크를 넣지 않습니다.", landing_html)
        self.assertNotIn("카메라 수/온라인", landing_html)
        self.assertNotIn('href="/api/dashboard-state"', landing_html)
        self.assertIn("관리자 개요", overview_html)
        self.assertIn("카메라 수/온라인", overview_html)
        self.assertIn("이벤트 수/신규/미해결", overview_html)
        self.assertIn("raw JSON과 curl 예시는 고급/API 페이지에만 있습니다", overview_html)
        self.assertIn("API raw JSON 링크", developer_html)
        self.assertIn('href="/api/dashboard-state"', developer_html)
        self.assertNotIn('href="/api/dashboard-state"', overview_html)
        self.assertIn("DB 확인 안내", db_guide_html)
        self.assertIn("sqlite3 -readonly local_storage/abc_road_cctv.db", db_guide_html)
        self.assertIn("PRAGMA query_only=ON", db_guide_html)
        self.assertIn("안전 조회 원칙", db_guide_html)
        self.assertIn("운영 컬럼 allowlist 방식", db_guide_html)
        self.assertIn("select *</code>처럼 전체 컬럼을 한 번에 출력하는 조회는 사용하지 않고", db_guide_html)
        self.assertIn("작업 현황", work_status_html)
        self.assertIn("dashboardworker와 qaworker는", work_status_html)
        self.assertIn("통합 작업에 포함/자동 검증 단계에 포함", work_status_html)

    def test_admin_pages_show_role_summary_for_page_split(self):
        landing_html = self.html("/")
        overview_html = self.html("/dashboard")
        db_guide_html = self.html("/db-guide")
        developer_html = self.html("/developer")
        work_status_html = self.html("/work-status")

        for rendered in (landing_html, overview_html, db_guide_html, developer_html, work_status_html):
            self.assertIn("페이지 역할 요약", rendered)
            self.assertIn("<th>현재 그룹</th><th>주요 동작</th><th>분리된 항목</th>", rendered)

        self.assertIn("<td>인증 시작</td><td>로그인/회원가입을 먼저 선택</td><td>관리자 개요와 raw API</td>", landing_html)
        self.assertIn("<td>일반 운영</td><td>업무별 관리자 페이지에서 상태 확인</td><td>raw JSON, DB 직접 조회 명령</td>", overview_html)
        self.assertIn("<td>매니저 DB 확인</td><td>SQLite 읽기 전용 명령 확인</td><td>행 값, 인증 검증값, raw 운영 API</td>", db_guide_html)
        self.assertIn("<td>고급/API</td><td>raw JSON, curl, smoke 점검</td><td>일반 운영 화면</td>", developer_html)
        self.assertIn("<td>작업 현황</td><td>9520 작업자/비용/Codex 상태 확인</td><td>9620 제품 운영 화면</td>", work_status_html)
        self.assertNotIn('href="/api/dashboard-state"', overview_html)
        self.assertNotIn("sqlite3 -readonly local_storage/abc_road_cctv.db", overview_html)

    def test_admin_route_purpose_summary_is_developer_only_metadata(self):
        summary = self.get_json("/api/admin-route-purpose-summary")
        developer_html = self.html("/developer")
        overview_html = self.html("/dashboard")
        cameras_html = self.html("/cameras")
        raw = json.dumps(summary, ensure_ascii=False)
        by_path = {route["path"]: route for route in summary["routes"]}

        self.assertEqual(summary["scope"], "admin_route_purpose_summary")
        self.assertEqual(summary["first_screen"], "/")
        self.assertEqual(summary["post_login_route"], "/dashboard")
        self.assertEqual(summary["raw_json_links_visible_only_on"], "/developer")
        self.assertEqual(summary["db_commands_visible_only_on"], "/db-guide")
        self.assertGreaterEqual(summary["route_count"], 12)
        self.assertTrue(summary["policy"]["login_signup_first"])
        self.assertTrue(summary["policy"]["separate_html_routes"])
        self.assertTrue(summary["policy"]["normal_operator_pages_hide_raw_json_links"])
        self.assertTrue(by_path["/login"]["first_screen"])
        self.assertFalse(by_path["/dashboard"]["raw_json_links_allowed"])
        self.assertTrue(by_path["/dashboard"]["normal_operator_page"])
        self.assertEqual(by_path["/dashboard"]["audience"], "일반 운영자")
        self.assertTrue(by_path["/developer"]["raw_json_links_allowed"])
        self.assertTrue(by_path["/db-guide"]["db_read_only_commands_allowed"])
        self.assertIn('href="/api/admin-route-purpose-summary"', developer_html)
        self.assertNotIn('href="/api/admin-route-purpose-summary"', overview_html)
        self.assertNotIn('href="/api/admin-route-purpose-summary"', cameras_html)
        self.assertNotIn("session_token", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("stream_url", raw)
        self.assertNotIn("/home/", raw)

    def test_operator_overview_shows_priority_zero_readiness_without_api_buttons(self):
        completion = self.get_json("/api/admin-completion-status")
        readiness = self.get_json("/api/admin-operator-readiness")
        overview_html = self.html("/dashboard")

        self.assertTrue(completion["ok"])
        self.assertTrue(readiness["ok"])
        self.assertIn("Priority 0 완료 상태", overview_html)
        self.assertIn("관리자 UI live readiness", overview_html)
        self.assertIn("첫 화면 로그인/회원가입", overview_html)
        self.assertIn("관리자 기능 별도 페이지", overview_html)
        self.assertIn("고급/API 격리", overview_html)
        self.assertIn("DB 확인 안내", overview_html)
        self.assertIn("작업 현황 분리", overview_html)
        self.assertIn("다중 페이지 관리자 UI 사용 가능", overview_html)
        self.assertIn("raw JSON 링크 없이 로그인-first, 별도 페이지, DB 안내, 작업 현황 분리 상태만 보여줍니다.", overview_html)
        self.assertIn('href="/cameras"', overview_html)
        self.assertIn('href="/events"', overview_html)
        self.assertIn('href="/db-guide"', overview_html)
        self.assertIn('href="/work-status"', overview_html)
        self.assertNotIn('href="/api/admin-completion-status"', overview_html)
        self.assertNotIn('href="/api/admin-operator-readiness"', overview_html)
        self.assertNotIn("session_token", overview_html)
        self.assertNotIn("token_hash", overview_html)

    def test_admin_live_reflection_is_developer_only_and_privacy_safe(self):
        reflection = self.get_json("/api/admin-live-reflection")
        developer_html = self.html("/developer")
        overview_html = self.html("/dashboard")
        db_guide_html = self.html("/db-guide")
        raw = json.dumps(reflection, ensure_ascii=False)

        self.assertTrue(reflection["ok"])
        self.assertEqual(reflection["scope"], "priority_0_live_reflection")
        self.assertEqual(reflection["first_screen"]["route"], "/")
        self.assertEqual(reflection["first_screen"]["expected"], "로그인/회원가입")
        self.assertFalse(reflection["first_screen"]["full_dashboard_first"])
        self.assertIn("/dashboard", reflection["operator_pages"])
        self.assertIn("/developer", reflection["advanced_pages"])
        self.assertIn("/db-guide", reflection["manager_pages"])
        self.assertEqual(reflection["live_urls"]["wifi_health"], "http://32.192.196.129:9620/api/health")
        self.assertEqual(reflection["status"]["raw_json_links_page"], "/developer")
        self.assertEqual(reflection["status"]["db_guide_route"], "/db-guide")
        self.assertEqual(reflection["status"]["work_status_route"], "/work-status")
        self.assertIn("9620 첫 화면은 로그인/회원가입", reflection["operator_text"]["summary"])
        self.assertIn('href="/api/admin-live-reflection"', developer_html)
        self.assertNotIn('href="/api/admin-live-reflection"', overview_html)
        self.assertNotIn('href="/api/admin-live-reflection"', db_guide_html)
        self.assertNotIn("session_token", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("stream_url", raw)
        self.assertNotIn("password_hash", overview_html)

    def test_cameras_page_has_operator_filters_and_sanitized_rows(self):
        old_seen = (datetime.now(timezone.utc) - timedelta(seconds=95)).isoformat()
        self.post_json(
            "/api/cameras",
            {
                "camera_id": "camera-filter-stale",
                "name": "지연 카메라",
                "location": "local",
                "status": "online",
                "heartbeat_interval_seconds": 10,
                "settings": {"fps": 2, "private_path": "/home/jjy_laptop/private/frame.jpg"},
                "stream_url": "http://127.0.0.1:9621/private",
            },
        )
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("update cameras set last_seen_at=? where camera_id='camera-filter-stale'", (old_seen,))
            conn.commit()
        self.post_json(
            "/api/cameras/probe-report",
            {
                "camera_id": "camera-filter-ready",
                "status": "online",
                "probe": {"available": True, "backend": "mock"},
                "capture": {"captured": True, "file_name": "ready.jpg", "frame_path": "/home/jjy_laptop/private/ready.jpg"},
            },
        )

        all_html = self.html("/cameras")
        stale_html = self.html("/cameras?health=stale")
        ready_html = self.html("/cameras?connection=capture_ready")

        self.assertIn("카메라 필터", all_html)
        self.assertIn("현재 필터: 전체", all_html)
        self.assertIn('href="/cameras?health=online"', all_html)
        self.assertIn('href="/cameras?health=stale"', all_html)
        self.assertIn('href="/cameras?health=offline"', all_html)
        self.assertIn('href="/cameras?connection=capture_ready"', all_html)
        self.assertIn('href="/cameras?connection=unavailable"', all_html)
        self.assertIn("capture ready", all_html)
        self.assertIn("camera-filter-stale", all_html)
        self.assertIn("camera-filter-ready", all_html)
        self.assertIn("현재 필터: health=stale", stale_html)
        self.assertIn("camera-filter-stale", stale_html)
        self.assertNotIn("camera-filter-ready", stale_html)
        self.assertIn("현재 필터: connection=capture_ready", ready_html)
        self.assertIn("camera-filter-ready", ready_html)
        self.assertNotIn("camera-filter-stale", ready_html)
        self.assertNotIn('href="/api/cameras"', all_html)
        self.assertNotIn('href="/api/dashboard-state"', all_html)
        self.assertNotIn("stream_url", all_html)
        self.assertNotIn("http://127.0.0.1:9621/private", all_html)
        self.assertNotIn("/home/jjy_laptop/private", all_html)
        self.assertNotIn("token_hash", all_html)
        self.assertNotIn("password_hash", all_html)

    def test_admin_pages_manifest_documents_multi_page_operator_split(self):
        manifest = self.get_json("/api/admin-pages")
        raw = json.dumps(manifest, ensure_ascii=False)
        pages = {page["path"]: page for page in manifest["pages"]}

        self.assertTrue(manifest["login_signup_first"])
        self.assertTrue(manifest["separate_pages"])
        self.assertTrue(manifest["client_side_auth_gate"])
        self.assertTrue(manifest["auth_return_to_supported"])
        self.assertEqual(manifest["default_route"], "/")
        self.assertEqual(manifest["first_screen"]["route"], "/")
        self.assertEqual(manifest["first_screen"]["renders_route"], "/login")
        self.assertEqual(manifest["first_screen"]["title"], "로그인/회원가입")
        self.assertFalse(manifest["first_screen"]["full_dashboard_first"])
        self.assertEqual(manifest["post_login_route"], "/dashboard")
        self.assertEqual(manifest["raw_json_links_page"], "/developer")
        self.assertFalse(manifest["normal_operator_pages_expose_raw_json_links"])
        self.assertTrue(manifest["visible_done_checklist"]["login_signup_landing_first"])
        self.assertTrue(manifest["visible_done_checklist"]["separate_operator_routes"])
        self.assertTrue(manifest["visible_done_checklist"]["login_destination_shortcuts_visible"])
        self.assertTrue(manifest["visible_done_checklist"]["route_flow_navigation_visible"])
        self.assertTrue(manifest["visible_done_checklist"]["operator_priority_queue_visible"])
        self.assertTrue(manifest["visible_done_checklist"]["raw_json_links_developer_only"])
        self.assertTrue(manifest["visible_done_checklist"]["db_read_only_guide_visible"])
        self.assertTrue(manifest["visible_done_checklist"]["work_status_9520_link_visible"])
        self.assertEqual(manifest["non_technical_user_done"]["first_view"], "9620 첫 화면에서 로그인/회원가입을 먼저 본다")
        self.assertEqual(manifest["non_technical_user_done"]["after_login"], "관리자 개요에서 카메라/이벤트/인증/모델 상태를 한눈에 본다")
        self.assertEqual(manifest["non_technical_user_done"]["normal_operator_flow"], "일반 운영자는 카메라 관리와 이벤트/처리 페이지를 별도 화면으로 사용한다")
        self.assertEqual(manifest["non_technical_user_done"]["advanced_boundary"], "raw JSON과 curl 예시는 고급/API 페이지에서만 본다")
        self.assertEqual(manifest["non_technical_user_done"]["db_check"], "DB 확인 안내에서 SQLite 위치와 읽기 전용 조회 명령을 본다")
        self.assertEqual(manifest["operator_completion_check"]["landing_route"], "/")
        self.assertEqual(manifest["operator_completion_check"]["overview_route"], "/dashboard")
        self.assertEqual(
            manifest["operator_completion_check"]["operator_routes"],
            ["/cameras", "/cctv-live", "/events", "/auth", "/session", "/model", "/settings"],
        )
        self.assertEqual(manifest["operator_completion_check"]["advanced_route"], "/developer")
        self.assertEqual(manifest["operator_completion_check"]["db_route"], "/db-guide")
        self.assertEqual(manifest["operator_completion_check"]["work_status_route"], "/work-status")
        self.assertTrue(manifest["operator_completion_check"]["route_flow_navigation"])
        self.assertEqual(manifest["operator_completion_check"]["operator_priority_queue_route"], "/operator-checklist")
        self.assertTrue(manifest["operator_completion_check"]["normal_pages_hide_raw_api_links"])
        self.assertTrue(manifest["operator_completion_check"]["normal_pages_hide_secret_fields"])
        self.assertEqual(manifest["page_groups"]["auth_first"], ["/", "/login", "/signup", "/logout"])
        self.assertIn("/dashboard", manifest["page_groups"]["operator"])
        self.assertIn("/cameras", manifest["page_groups"]["operator"])
        self.assertIn("/events", manifest["page_groups"]["operator"])
        self.assertIn("/developer", manifest["page_groups"]["developer_advanced"])
        self.assertIn("/api-tools", manifest["page_groups"]["developer_advanced"])
        self.assertEqual(manifest["page_groups"]["manager_db_guide"], ["/db-guide", "/db", "/database", "/database-guide", "/manager-db"])
        self.assertEqual(manifest["page_groups"]["work_status"], ["/work-status"])
        self.assertEqual(manifest["db_guide"]["route"], "/db-guide")
        self.assertEqual(manifest["db_guide"]["db_path"], "local_storage/abc_road_cctv.db")
        self.assertTrue(manifest["db_guide"]["read_only"])
        self.assertTrue(manifest["db_guide"]["query_only"])
        self.assertFalse(manifest["db_guide"]["normal_ui_exposes_secret_columns"])
        self.assertIn('sqlite3 -readonly local_storage/abc_road_cctv.db ".tables"', manifest["db_guide"]["safe_command_examples"])
        self.assertIn(
            'sqlite3 -readonly local_storage/abc_road_cctv.db ".headers on" ".mode column" "select name,type from sqlite_schema where type in (\'table\',\'index\') order by type,name;"',
            manifest["db_guide"]["safe_command_examples"],
        )
        self.assertTrue(any("select camera_id,name,status,last_seen_at from cameras" in command for command in manifest["db_guide"]["safe_command_examples"]))
        self.assertTrue(any("select id,camera_id,label,risk,status,created_at from events" in command for command in manifest["db_guide"]["safe_command_examples"]))
        self.assertTrue(all("password_hash" not in command for command in manifest["db_guide"]["safe_command_examples"]))
        self.assertTrue(all("token_hash" not in command for command in manifest["db_guide"]["safe_command_examples"]))
        self.assertEqual(len(manifest["db_guide"]["write_block_command_examples"]), 2)
        self.assertTrue(all("file:local_storage/abc_road_cctv.db?mode=ro" in command for command in manifest["db_guide"]["write_block_command_examples"]))
        self.assertTrue(all("PRAGMA query_only=ON" in command for command in manifest["db_guide"]["write_block_command_examples"]))
        self.assertEqual(
            manifest["db_guide"]["python_fallback_examples"],
            ["python3 stdlib sqlite3 + file:local_storage/abc_road_cctv.db?mode=ro + PRAGMA query_only=ON"],
        )
        self.assertIn("/", manifest["required_route_paths"])
        self.assertIn("/login", manifest["required_route_paths"])
        self.assertIn("/operator-checklist", manifest["required_route_paths"])
        self.assertIn("/api-tools", manifest["required_route_paths"])
        self.assertIn("/db", manifest["required_route_paths"])
        self.assertIn("/database", manifest["required_route_paths"])
        self.assertIn("/database-guide", manifest["required_route_paths"])
        self.assertIn("/manager-db", manifest["required_route_paths"])
        self.assertIn("/api/health", manifest["required_smoke_paths"])
        self.assertIn("/api/dashboard-state", manifest["required_smoke_paths"])
        self.assertIn("/api/admin-route-flow", manifest["required_smoke_paths"])
        self.assertIn("/api/admin-page-map", manifest["required_smoke_paths"])
        self.assertIn("/api/admin-user-journey", manifest["required_smoke_paths"])
        self.assertIn("/api/admin-db-safety-check", manifest["required_smoke_paths"])
        self.assertIn("/api/admin-role-start-map", manifest["required_smoke_paths"])
        self.assertIn("/api/admin-safe-return-targets", manifest["required_smoke_paths"])
        self.assertIn("/overview", manifest["required_smoke_paths"])
        self.assertIn("/settings", manifest["required_smoke_paths"])
        self.assertIn("/api-tools", manifest["required_smoke_paths"])
        self.assertIn("/db-guide", manifest["required_smoke_paths"])
        self.assertIn("/db", manifest["required_smoke_paths"])
        self.assertIn("/database", manifest["required_smoke_paths"])
        self.assertIn("/database-guide", manifest["required_smoke_paths"])
        self.assertIn("/manager-db", manifest["required_smoke_paths"])
        self.assertIn("/work-status", manifest["required_smoke_paths"])
        self.assertEqual(manifest["route_diagnostics"]["required_route_count"], 22)
        self.assertEqual(manifest["route_diagnostics"]["required_smoke_count"], 33)
        self.assertIn("/signup", manifest["required_smoke_paths"])
        self.assertEqual(manifest["route_diagnostics"]["operator_page_count"], 9)
        self.assertEqual(manifest["route_diagnostics"]["advanced_page_count"], 2)
        self.assertEqual(manifest["route_diagnostics"]["manager_db_alias_count"], 5)
        self.assertTrue(manifest["route_diagnostics"]["route_flow_navigation_visible"])
        self.assertFalse(manifest["route_diagnostics"]["normal_operator_pages_have_raw_api_links"])
        self.assertFalse(manifest["route_diagnostics"]["landing_is_dashboard"])
        self.assertEqual(manifest["route_diagnostics"]["diagnostic_owner_page"], "/developer")
        self.assertEqual(manifest["route_diagnostics"]["page_map_diagnostic"], "/api/admin-page-map")
        self.assertEqual(manifest["route_diagnostics"]["route_flow_diagnostic"], "/api/admin-route-flow")
        self.assertEqual(manifest["live_urls"]["local_admin"], "http://127.0.0.1:9620/")
        self.assertEqual(manifest["live_urls"]["wifi_admin"], "http://32.192.196.129:9620/")
        self.assertEqual(manifest["live_urls"]["wifi_health"], "http://32.192.196.129:9620/api/health")
        self.assertEqual(manifest["live_urls"]["local_work_status"], "http://127.0.0.1:9520/")
        self.assertEqual(manifest["live_urls"]["wifi_work_status"], "http://32.192.196.129:9520/")
        for route in ("/dashboard", "/cameras", "/events", "/operator-checklist", "/auth", "/session", "/model", "/settings"):
            self.assertIn(route, pages)
            self.assertTrue(pages[route]["normal_operator_page"])
            self.assertFalse(pages[route]["raw_json_links_allowed"])
        self.assertEqual(pages["/developer"]["category"], "developer_advanced")
        self.assertTrue(pages["/developer"]["raw_json_links_allowed"])
        self.assertEqual(pages["/db-guide"]["category"], "manager_db_guide")
        self.assertEqual(manifest["aliases"]["/api-tools"], "/developer")
        self.assertEqual(manifest["aliases"]["/db"], "/db-guide")
        self.assertEqual(manifest["aliases"]["/database"], "/db-guide")
        self.assertEqual(manifest["aliases"]["/database-guide"], "/db-guide")
        self.assertEqual(manifest["aliases"]["/manager-db"], "/db-guide")
        self.assertFalse(manifest["privacy"]["contains_auth_hashes"])
        self.assertFalse(manifest["privacy"]["contains_stream_references"])
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("stream_url", raw)
        self.assertNotIn("/home/jjy_laptop", raw)

    def test_admin_page_boundary_matrix_is_developer_only_policy_data(self):
        matrix = self.get_json("/api/admin-page-boundary-matrix")
        raw = json.dumps(matrix, ensure_ascii=False)
        rows = matrix["matrix"]
        by_path = {row["path"]: row for row in rows}
        operator_rows = [row for row in rows if row["group"] == "operator"]

        self.assertTrue(matrix["ok"])
        self.assertEqual(matrix["scope"], "admin_page_boundary_matrix")
        self.assertEqual(matrix["policy"]["raw_json_links_allowed_only_on"], "/developer")
        self.assertEqual(matrix["policy"]["db_commands_allowed_only_on"], "/db-guide")
        self.assertTrue(matrix["policy"]["normal_operator_pages_hide_raw_json_links"])
        self.assertTrue(matrix["policy"]["normal_operator_pages_hide_db_commands"])
        self.assertTrue(operator_rows)
        self.assertTrue(all(not row["raw_json_links_allowed"] for row in operator_rows))
        self.assertTrue(all(not row["db_read_only_commands_allowed"] for row in operator_rows))
        self.assertTrue(all(row["requires_login_gate"] for row in operator_rows))
        self.assertTrue(by_path["/developer"]["raw_json_links_allowed"])
        self.assertFalse(by_path["/developer"]["db_read_only_commands_allowed"])
        self.assertTrue(by_path["/api-tools"]["raw_json_links_allowed"])
        self.assertTrue(by_path["/db-guide"]["db_read_only_commands_allowed"])
        self.assertTrue(by_path["/db"]["db_read_only_commands_allowed"])
        self.assertFalse(by_path["/login"]["requires_login_gate"])
        self.assertEqual(by_path["/dashboard"]["operator_note"], "일반 운영 화면")
        self.assertEqual(by_path["/developer"]["operator_note"], "고급/API 전용")
        self.assertEqual(by_path["/db-guide"]["operator_note"], "DB 읽기 전용 안내")
        self.assertFalse(matrix["privacy"]["contains_auth_hashes"])
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("stream_url", raw)
        self.assertNotIn("/home/jjy_laptop", raw)

    def test_admin_page_titles_contract_is_developer_only_and_privacy_safe(self):
        titles = self.get_json("/api/admin-page-titles")
        raw = json.dumps(titles, ensure_ascii=False)
        checks = {check["path"]: check for check in titles["title_checks"]}
        developer = self.html("/developer")
        dashboard = self.html("/dashboard")
        cameras = self.html("/cameras")
        landing = self.html("/")

        self.assertTrue(titles["ok"])
        self.assertEqual(titles["scope"], "admin_page_titles_contract")
        self.assertEqual(titles["raw_json_link_visible_only_on"], "/developer")
        self.assertEqual(checks["/login"]["expected_title"], "로그인/회원가입")
        self.assertEqual(checks["/dashboard"]["expected_title"], "관리자 개요")
        self.assertEqual(checks["/developer"]["expected_title"], "고급/API")
        self.assertEqual(checks["/api-tools"]["expected_title"], "고급/API")
        for db_alias in ("/db-guide", "/db", "/database", "/database-guide", "/manager-db"):
            self.assertEqual(checks[db_alias]["expected_title"], "DB 확인")
            self.assertFalse(checks[db_alias]["raw_json_links_allowed"])
        self.assertTrue(checks["/developer"]["raw_json_links_allowed"])
        self.assertFalse(checks["/dashboard"]["raw_json_links_allowed"])
        self.assertTrue(titles["policy"]["developer_page_owns_title_contract_endpoint"])
        self.assertIn("필수 페이지 제목 매트릭스", developer)
        self.assertIn('href="/api/admin-page-titles"', developer)
        self.assertNotIn('href="/api/admin-page-titles"', dashboard)
        self.assertNotIn('href="/api/admin-page-titles"', cameras)
        self.assertNotIn('href="/api/admin-page-titles"', landing)
        self.assertFalse(titles["privacy"]["contains_auth_hashes"])
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("stream_url", raw)
        self.assertNotIn("/home/jjy_laptop", raw)

    def test_admin_login_flow_contract_is_developer_only_and_privacy_safe(self):
        flow = self.get_json("/api/admin-login-flow")
        raw = json.dumps(flow, ensure_ascii=False)
        developer = self.html("/developer")
        landing = self.html("/")
        dashboard = self.html("/dashboard")
        cameras = self.html("/cameras")
        db_guide = self.html("/db-guide")

        self.assertTrue(flow["ok"])
        self.assertEqual(flow["scope"], "admin_login_flow_contract")
        self.assertEqual(flow["first_screen"]["path"], "/")
        self.assertEqual(flow["first_screen"]["renders_as"], "/login")
        self.assertEqual(flow["first_screen"]["title"], "로그인/회원가입")
        self.assertFalse(flow["first_screen"]["shows_full_dashboard_first"])
        self.assertEqual(flow["first_screen"]["visible_choices"], ["로그인", "회원가입"])
        self.assertEqual(flow["auth_routes"]["post_success_default"], "/dashboard")
        self.assertEqual(flow["return_to_policy"]["default"], "/dashboard")
        self.assertIn("/dashboard", flow["return_to_policy"]["allowed_routes"])
        self.assertIn("/events", flow["return_to_policy"]["allowed_routes"])
        self.assertIn("/db-guide", flow["return_to_policy"]["allowed_routes"])
        self.assertIn("/work-status", flow["return_to_policy"]["allowed_routes"])
        self.assertTrue(flow["return_to_policy"]["blocks_api_routes"])
        self.assertTrue(flow["return_to_policy"]["blocks_external_urls"])
        self.assertTrue(flow["return_to_policy"]["blocks_protocol_relative_urls"])
        self.assertEqual(flow["visible_pages"]["raw_json"], "/developer")
        self.assertFalse(flow["visible_pages"]["normal_operator_pages_show_raw_json"])
        self.assertTrue(flow["policy"]["login_signup_first"])
        self.assertTrue(flow["policy"]["separate_pages_after_login"])
        self.assertTrue(flow["policy"]["normal_operator_pages_hide_raw_json_links"])
        self.assertIn({"label": "관리자 개요", "path": "/dashboard", "group": "operator"}, flow["operator_destinations"])
        self.assertIn({"label": "고급/API/테스트", "path": "/developer", "group": "developer_advanced"}, flow["operator_destinations"])
        shortcuts = flow["role_login_shortcuts"]
        self.assertIn(
            {
                "role": "일반 운영자",
                "label": "관리자 개요",
                "return_to": "/dashboard",
                "purpose": "카메라 수, 신규/미해결 이벤트, 인증/세션, 모델 준비 상태 확인",
            },
            shortcuts,
        )
        self.assertIn(
            {
                "role": "이벤트 담당",
                "label": "미해결 이벤트",
                "return_to": "/events?unresolved_only=1",
                "purpose": "new 이벤트 확인 후 acknowledged/resolved 순서로 처리",
            },
            shortcuts,
        )
        self.assertIn(
            {
                "role": "개발자",
                "label": "고급/API",
                "return_to": "/developer",
                "purpose": "raw JSON, curl, smoke 점검 화면으로 분리 확인",
            },
            shortcuts,
        )
        self.assertNotIn("/api/dashboard-state", {shortcut["return_to"] for shortcut in shortcuts})
        self.assertIn('href="/api/admin-login-flow"', developer)
        self.assertNotIn('href="/api/admin-login-flow"', landing)
        self.assertNotIn('href="/api/admin-login-flow"', dashboard)
        self.assertNotIn('href="/api/admin-login-flow"', cameras)
        self.assertNotIn('href="/api/admin-login-flow"', db_guide)
        self.assertNotIn("session_token", raw)
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("password_salt", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("stream_url", raw)
        self.assertNotIn("/home/jjy_laptop", raw)

    def test_admin_landing_session_policy_is_developer_only_and_privacy_safe(self):
        policy = self.get_json("/api/admin-landing-session-policy")
        raw = json.dumps(policy, ensure_ascii=False)
        developer = self.html("/developer")
        landing = self.html("/")
        dashboard = self.html("/dashboard")
        auth = self.html("/auth")
        db_guide = self.html("/db-guide")

        self.assertTrue(policy["ok"])
        self.assertEqual(policy["scope"], "admin_landing_session_policy")
        self.assertEqual(policy["visible_raw_link_page"], "/developer")
        self.assertEqual(policy["landing_routes"], ["/", "/login", "/signup"])
        self.assertEqual(policy["post_success_default"], "/dashboard")
        self.assertIn("/dashboard", policy["allowed_return_to_routes"])
        self.assertIn("/events", policy["allowed_return_to_routes"])
        self.assertIn("/db-guide", policy["allowed_return_to_routes"])
        self.assertIn("/api/*", policy["blocked_return_to_patterns"])
        self.assertIn("http://*", policy["blocked_return_to_patterns"])
        self.assertEqual(policy["browser_storage"]["type"], "localStorage")
        self.assertEqual(
            policy["browser_storage"]["session_key_names"],
            ["abcRoadSessionToken", "abcRoadCctvSessionToken"],
        )
        self.assertFalse(policy["browser_storage"]["token_values_returned"])
        self.assertFalse(policy["browser_storage"]["auth_verifier_values_returned"])
        self.assertEqual(policy["browser_storage"]["clear_route"], "/logout")
        self.assertTrue(policy["policy"]["normal_operator_pages_hide_session_values"])
        self.assertIn("로그인/회원가입 랜딩은 세션 값을 화면에 표시하지 않고", policy["operator_text"]["summary"])
        self.assertIn('href="/api/admin-landing-session-policy"', developer)
        self.assertNotIn('href="/api/admin-landing-session-policy"', landing)
        self.assertNotIn('href="/api/admin-landing-session-policy"', dashboard)
        self.assertNotIn('href="/api/admin-landing-session-policy"', auth)
        self.assertNotIn('href="/api/admin-landing-session-policy"', db_guide)
        self.assertNotIn("session_token", raw)
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("password_salt", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("stream_url", raw)
        self.assertNotIn("/home/jjy_laptop", raw)

    def test_operator_checklist_page_is_normal_ui_without_raw_api_links(self):
        self.post_json(
            "/api/events",
            {
                "camera_id": "operator-checklist-cam",
                "label": "road_obstacle",
                "confidence": 0.91,
                "risk": "high",
                "status": "new",
                "details": {"private_path": "/home/jjy_laptop/private/frame.jpg"},
            },
        )
        rendered = self.html("/operator-checklist")
        checklist = self.get_json("/api/admin-operator-checklist")
        raw = json.dumps(checklist, ensure_ascii=False)
        developer = self.html("/developer")

        self.assertIn("운영 체크리스트", rendered)
        self.assertIn("오늘 확인할 항목", rendered)
        self.assertIn("카메라 연결", rendered)
        self.assertIn("이벤트 처리 대기", rendered)
        self.assertIn("관리자 세션", rendered)
        self.assertIn("모델 준비", rendered)
        self.assertIn("DB 확인", rendered)
        self.assertIn("우선순위 작업 큐", rendered)
        self.assertIn("현재 상태에서 먼저 열어볼 운영 페이지를 순서대로 제안합니다", rendered)
        self.assertIn("<th>순서</th><th>영역</th><th>작업</th><th>이동</th>", rendered)
        self.assertIn("카메라 관리에서 heartbeat/probe 상태 확인", rendered)
        self.assertIn("미해결 이벤트를 확인 또는 해결 상태로 처리", rendered)
        self.assertIn("로컬 mock 로그인 후 현재 세션 확인", rendered)
        self.assertIn("매니저 필요 시 읽기 전용 DB 확인 절차 사용", rendered)
        self.assertIn('href="/events?unresolved_only=1"', rendered)
        self.assertIn('href="/db-guide"', rendered)
        self.assertIn("다음 운영 행동", rendered)
        self.assertIn("페이지 구분: 일반 운영 화면", rendered)
        self.assertIn('href="/cameras"', rendered)
        self.assertIn('href="/events"', rendered)
        self.assertIn('href="/session"', rendered)
        self.assertEqual(checklist["scope"], "admin_operator_checklist")
        self.assertEqual(checklist["visible_page"], "/operator-checklist")
        self.assertEqual(checklist["raw_json_link_visible_only_on"], "/developer")
        self.assertTrue(checklist["policy"]["normal_operator_payload"])
        self.assertFalse(checklist["policy"]["raw_json_links_rendered"])
        self.assertFalse(checklist["policy"]["db_commands_rendered"])
        self.assertIn("SLA 초과", next(item["detail"] for item in checklist["items"] if item["name"] == "이벤트 처리 대기"))
        self.assertTrue(any(task["route"] == "/events?unresolved_only=1" for task in checklist["priority_tasks"]))
        self.assertTrue(any(task["route"] == "/db-guide" for task in checklist["priority_tasks"]))
        self.assertIn('href="/api/admin-operator-checklist"', developer)
        self.assertNotIn('href="/api/admin-operator-checklist"', rendered)
        self.assertNotIn('href="/api/health"', rendered)
        self.assertNotIn('href="/api/dashboard-state"', rendered)
        self.assertNotIn("token_hash", rendered)
        self.assertNotIn("password_hash", rendered)
        self.assertNotIn("stream_url", rendered)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("stream_url", raw)
        self.assertNotIn("/home/jjy_laptop", raw)

    def test_operator_next_actions_are_visible_without_raw_links(self):
        self.post_json(
            "/api/events",
            {
                "camera_id": "operator-next-cam",
                "label": "road_obstacle",
                "confidence": 0.89,
                "risk": "high",
                "status": "new",
                "details": {"private_path": "/home/jjy_laptop/private/next.jpg"},
            },
        )
        actions = self.get_json("/api/admin-operator-next-actions")
        dashboard = self.html("/dashboard")
        events = self.html("/events")
        developer = self.html("/developer")
        raw = json.dumps(actions, ensure_ascii=False)

        self.assertEqual(actions["scope"], "admin_operator_next_actions")
        self.assertEqual(actions["raw_json_link_visible_only_on"], "/developer")
        self.assertIn("/dashboard", actions["visible_pages"])
        self.assertIn("/events", actions["visible_pages"])
        self.assertTrue(actions["policy"]["normal_operator_payload"])
        self.assertFalse(actions["policy"]["raw_json_links_rendered"])
        self.assertFalse(actions["policy"]["db_commands_rendered"])
        self.assertEqual(actions["workflow_hint"]["route"], "/events?unresolved_only=1")
        self.assertTrue(any(action["route"] == "/events?unresolved_only=1" for action in actions["actions"]))
        self.assertIn("운영 우선 조치", dashboard)
        self.assertIn("이 표는 raw JSON이나 DB 조회 명령 대신 관리자 페이지 링크만 제공합니다.", dashboard)
        self.assertIn("이벤트 다음 조치", events)
        self.assertIn("SLA 초과와 미해결 상태를 기준으로 운영자가 먼저 열 페이지를 보여줍니다.", events)
        self.assertIn('href="/events?unresolved_only=1"', events)
        self.assertIn('href="/api/admin-operator-next-actions"', developer)
        self.assertNotIn('href="/api/admin-operator-next-actions"', dashboard)
        self.assertNotIn('href="/api/admin-operator-next-actions"', events)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("stream_url", raw)
        self.assertNotIn("/home/jjy_laptop", raw)

    def test_operator_next_actions_link_directly_to_stale_camera_filter(self):
        upsert_camera(
            self.db_path,
            camera_id="stale-next-cam",
            name="지연 조치 카메라",
            location="local",
            status="online",
            heartbeat_interval_seconds=1,
        )
        old_seen_at = (datetime.now(timezone.utc) - timedelta(seconds=30)).isoformat()
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("update cameras set last_seen_at=? where camera_id=?", (old_seen_at, "stale-next-cam"))
            conn.commit()

        checklist = self.get_json("/api/admin-operator-checklist")
        actions = self.get_json("/api/admin-operator-next-actions")
        dashboard = self.html("/dashboard")
        checklist_page = self.html("/operator-checklist")
        stale_cameras_page = self.html("/cameras?health=stale")
        raw = json.dumps({"checklist": checklist, "actions": actions}, ensure_ascii=False)

        camera_item = next(item for item in checklist["items"] if item["name"] == "카메라 연결")
        self.assertEqual(camera_item["route"], "/cameras?health=stale")
        self.assertTrue(any(task["route"] == "/cameras?health=stale" for task in checklist["priority_tasks"]))
        self.assertTrue(any(action["route"] == "/cameras?health=stale" for action in actions["actions"]))
        self.assertIn('href="/cameras?health=stale"', dashboard)
        self.assertIn('href="/cameras?health=stale"', checklist_page)
        self.assertIn("현재 필터: health=stale", stale_cameras_page)
        self.assertIn("stale-next-cam", stale_cameras_page)
        self.assertNotIn('href="/api/admin-operator-next-actions"', dashboard)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("stream_url", raw)

    def test_operator_surface_contract_is_visible_without_raw_link_on_operator_page(self):
        contract = self.get_json("/api/admin-operator-surface-contract")
        checklist_page = self.html("/operator-checklist")
        developer = self.html("/developer")
        dashboard = self.html("/dashboard")
        raw = json.dumps(contract, ensure_ascii=False)
        routes = {row["route"]: row for row in contract["routes"]}

        self.assertEqual(contract["scope"], "admin_operator_surface_contract")
        self.assertTrue(contract["ok"])
        self.assertEqual(contract["visible_page"], "/operator-checklist")
        self.assertEqual(contract["raw_json_link_visible_only_on"], "/developer")
        self.assertGreaterEqual(contract["operator_route_count"], 8)
        self.assertTrue(contract["checks"]["login_first"])
        self.assertTrue(contract["checks"]["normal_operator_pages_hide_raw_api"])
        self.assertTrue(contract["checks"]["normal_operator_pages_hide_db_commands"])
        self.assertTrue(contract["checks"]["developer_is_only_raw_api_surface"])
        self.assertTrue(contract["checks"]["db_guide_is_only_db_command_surface"])
        self.assertFalse(routes["/dashboard"]["raw_api_links_visible"])
        self.assertFalse(routes["/events"]["db_commands_visible"])
        self.assertTrue(routes["/developer"]["raw_api_links_visible"])
        self.assertTrue(routes["/db-guide"]["db_commands_visible"])
        self.assertIn("운영 화면 경계 계약", checklist_page)
        self.assertIn("일반 운영자는 업무 화면에서 처리하고, raw API는 고급/API, DB 명령은 DB 확인 화면에서만 봅니다.", checklist_page)
        self.assertIn("<th>route</th><th>화면 구분</th><th>raw API</th><th>DB 명령</th>", checklist_page)
        self.assertIn("<td>/dashboard</td><td>일반 운영 화면</td><td>숨김</td><td>숨김</td>", checklist_page)
        self.assertIn('href="/api/admin-operator-surface-contract"', developer)
        self.assertNotIn('href="/api/admin-operator-surface-contract"', checklist_page)
        self.assertNotIn('href="/api/admin-operator-surface-contract"', dashboard)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("stream_url", raw)
        self.assertNotIn("/home/jjy_laptop", raw)

    def test_settings_page_shows_read_only_operational_policy_without_raw_api_links(self):
        rendered = self.html("/settings")
        developer = self.html("/developer")
        policy = self.get_json("/api/settings/policy")
        raw = json.dumps(policy, ensure_ascii=False)

        self.assertIn("운영 설정", rendered)
        self.assertIn("실행 모드", rendered)
        self.assertIn("server-first-always-on", rendered)
        self.assertIn("DB 파일", rendered)
        self.assertIn("local_storage/abc_road_cctv.db", rendered)
        self.assertIn("캡처 저장", rendered)
        self.assertIn("local only", rendered)
        self.assertIn("모델 설정", rendered)
        self.assertIn("변경 가능 정책", rendered)
        self.assertIn("카메라 ID/heartbeat", rendered)
        self.assertIn("FPS/confidence/ROI", rendered)
        self.assertIn("new → acknowledged → resolved", rendered)
        self.assertIn("인증 세션", rendered)
        self.assertIn("카메라 sender 동기화 범위", rendered)
        self.assertIn("노트북/서버 sender가 가져갈 수 있는 값은 운영 안전 설정으로 제한", rendered)
        self.assertIn("<th>동기화 항목</th><th>허용 범위</th><th>적용 대상</th>", rendered)
        self.assertIn("<td>fps</td><td>0.1~60.0</td><td>카메라 sender 처리 속도</td>", rendered)
        self.assertIn("<td>confidence_threshold</td><td>0.0~1.0</td><td>탐지 결과 이벤트 후보 기준</td>", rendered)
        self.assertIn("<td>event_cooldown_seconds</td><td>0~86400</td><td>중복 이벤트 억제 정책</td>", rendered)
        self.assertIn("<td>roi</td><td>문자열 또는 0~1 좌표 rectangle/polygon</td><td>도로 영역 필터 정책</td>", rendered)
        self.assertIn("스트림 주소, 로컬 캡처 경로, 인증 값은 동기화 대상이 아닙니다.", rendered)
        self.assertIn("운영 정책 기준값", rendered)
        self.assertIn("last_seen_at이 heartbeat interval의 2배를 넘으면 stale", rendered)
        self.assertIn("fps, confidence_threshold, event_cooldown_seconds, roi", rendered)
        self.assertIn("60분 이상 미해결이면 SLA 초과 미해결로 표시", rendered)
        self.assertIn("모델 경로 설정, 파일 존재, 로더 활성 조건이 모두 맞아야 실제 추론 활성", rendered)
        self.assertIn("읽기 전용 DB 확인 방식만 안내하고 실제 명령은 매니저 DB 전용 화면에만 표시", rendered)
        self.assertIn("설정 출처 경계", rendered)
        self.assertIn("하드코딩을 피해야 하는 값이 어디에서 관리되어야 하는지 운영자 기준으로 고정합니다.", rendered)
        self.assertIn("<th>값</th><th>정상 출처</th><th>운영 확인 화면</th>", rendered)
        self.assertIn("<td>서버 URL/포트</td><td>환경 변수 또는 실행 인자</td><td>작업 현황 / 고급/API</td>", rendered)
        self.assertIn("<td>카메라 ID/heartbeat/FPS/ROI</td><td>SQLite 카메라 설정</td><td>카메라 관리 / 운영 설정</td>", rendered)
        self.assertIn("<td>모델 경로/confidence</td><td>환경 변수와 모델 상태 계약</td><td>모델/YOLO 상태</td>", rendered)
        self.assertIn("<td>이벤트 처리 정책/SLA</td><td>서버 정책 상수와 DB 이벤트 상태</td><td>이벤트/처리 workflow</td>", rendered)
        self.assertIn("고급 변경", rendered)
        self.assertIn("페이지 구분: 일반 운영 화면", rendered)
        self.assertEqual(policy["scope"], "settings_policy")
        self.assertEqual(policy["operator_page"], "/settings")
        self.assertEqual(policy["raw_json_link_visible_only_on"], "/developer")
        self.assertEqual(policy["db_guide_route"], "/db-guide")
        self.assertTrue(policy["operator_policy"]["normal_operator_pages_hide_raw_json_links"])
        self.assertTrue(policy["operator_policy"]["normal_operator_pages_hide_db_commands"])
        self.assertTrue(policy["operator_policy"]["configuration_changes_must_use_validated_routes_or_api"])
        self.assertTrue(policy["operator_policy"]["avoid_hardcoded_runtime_values"])
        self.assertEqual(
            [item["key"] for item in policy["camera_sender_sync_allowlist"]],
            ["fps", "confidence_threshold", "event_cooldown_seconds", "roi"],
        )
        self.assertIn({"key": "fps", "range": "0.1-60.0", "applies_to": "sender_frame_rate"}, policy["camera_sender_sync_allowlist"])
        self.assertIn("sqlite_camera_settings", [item["source"] for item in policy["settings_sources"]])
        self.assertIn('href="/api/settings/policy"', developer)
        self.assertNotIn('href="/api/settings/policy"', rendered)
        self.assertNotIn('href="/api/health"', rendered)
        self.assertNotIn('href="/api/dashboard-state"', rendered)
        self.assertNotIn("token_hash", rendered)
        self.assertNotIn("password_hash", rendered)
        self.assertNotIn("stream_url", rendered)
        self.assertNotIn("/home/jjy_laptop", rendered)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("session_token", raw)
        self.assertNotIn("stream_url", raw)
        self.assertNotIn("/home/jjy_laptop", raw)
        self.assertNotIn("/home/ubuntu", raw)

    def test_events_page_has_operator_workflow_buttons_without_raw_api_links(self):
        created = self.post_json(
            "/api/events",
            {
                "camera_id": "events-page-cam",
                "label": "road_obstacle",
                "confidence": 0.91,
                "risk": "high",
                "status": "new",
                "details": {
                    "private_path": "/home/jjy_laptop/private/frame.jpg",
                    "stream_url": "http://127.0.0.1:9621/private",
                    "token_hash": "must-not-leak",
                },
            },
        )

        rendered = self.html("/events")

        self.assertIn("이벤트/처리 workflow", rendered)
        self.assertIn("이벤트 필터", rendered)
        self.assertIn("현재 필터: 전체", rendered)
        self.assertIn("처리 단계 안내", rendered)
        self.assertIn("운영자는 이벤트를 삭제하거나 건너뛰지 않고 아래 순서로만 처리합니다.", rendered)
        self.assertIn("<th>현재 상태</th><th>운영자 버튼</th><th>다음 상태</th><th>확인 위치</th>", rendered)
        self.assertIn("<td><code>new</code></td><td>확인</td><td><code>acknowledged</code></td><td>확인됨 필터</td>", rendered)
        self.assertIn("<td><code>acknowledged</code></td><td>해결</td><td><code>resolved</code></td><td>해결됨 필터</td>", rendered)
        self.assertIn("<td><code>resolved</code></td><td>처리 완료</td><td><code>resolved</code> 유지</td><td>처리 이력/DB 안내</td>", rendered)
        self.assertIn("세션이 있으면 Bearer 인증으로 처리자 ID만 기록하고", rendered)
        self.assertIn('href="/events?status=new"', rendered)
        self.assertIn('href="/events?status=acknowledged"', rendered)
        self.assertIn('href="/events?status=resolved"', rendered)
        self.assertIn('href="/events?unresolved_only=1"', rendered)
        self.assertIn(f'data-event-id="{created["event"]["id"]}"', rendered)
        self.assertIn('data-next-status="acknowledged"', rendered)
        self.assertIn("function updateEventStatus(eventId, nextStatus)", rendered)
        self.assertIn("fetch('/api/events/status'", rendered)
        self.assertIn("Authorization = `Bearer ${token}`", rendered)
        self.assertIn("event-action-result", rendered)
        self.assertIn("admin_events_page", rendered)
        self.assertNotIn('href="/api/events/status"', rendered)
        self.assertNotIn('href="/api/dashboard-state"', rendered)
        self.assertNotIn("token_hash", rendered)
        self.assertNotIn("password_hash", rendered)
        self.assertNotIn("must-not-leak", rendered)
        self.assertNotIn("/home/jjy_laptop/private", rendered)
        self.assertNotIn("http://127.0.0.1:9621/private", rendered)

    def test_events_page_filters_rendered_rows_without_raw_api_links(self):
        self.post_json(
            "/api/events",
            {
                "camera_id": "events-filter-cam",
                "label": "filter_new_obstacle",
                "confidence": 0.91,
                "risk": "high",
                "status": "new",
                "details": {"privacy": "metadata_only_no_frame_storage"},
            },
        )
        self.post_json(
            "/api/events",
            {
                "camera_id": "events-filter-cam",
                "label": "filter_resolved_obstacle",
                "confidence": 0.83,
                "risk": "medium",
                "status": "resolved",
                "details": {"privacy": "metadata_only_no_frame_storage"},
            },
        )

        new_html = self.html("/events?status=new")
        resolved_html = self.html("/events?status=resolved")
        unresolved_html = self.html("/events?unresolved_only=1")

        self.assertIn("현재 필터: new", new_html)
        self.assertIn("filter_new_obstacle", new_html)
        self.assertNotIn("filter_resolved_obstacle", new_html)
        self.assertIn("현재 필터: resolved", resolved_html)
        self.assertIn("filter_resolved_obstacle", resolved_html)
        self.assertNotIn("filter_new_obstacle", resolved_html)
        self.assertIn("현재 필터: 미해결", unresolved_html)
        self.assertIn("filter_new_obstacle", unresolved_html)
        self.assertNotIn("filter_resolved_obstacle", unresolved_html)
        self.assertNotIn('href="/api/events"', new_html)
        self.assertNotIn('href="/api/dashboard-state"', resolved_html)
        self.assertNotIn("token_hash", unresolved_html)
        self.assertNotIn("password_hash", unresolved_html)

    def test_db_inspection_api_lists_tables_counts_without_secret_columns_or_rows(self):
        self.post_json(
            "/api/auth/signup",
            {"email": "admin@example.local", "password": "local-test-password", "display_name": "관리자"},
        )
        self.post_json(
            "/api/events",
            {
                "camera_id": "db-inspect-cam",
                "label": "road_obstacle",
                "confidence": 0.91,
                "risk": "high",
                "status": "new",
                "details": {"private_path": "/home/jjy_laptop/private/frame.jpg", "token_hash": "must-not-leak"},
            },
        )

        inspected = self.get_json("/api/db/inspection")
        raw = json.dumps(inspected, ensure_ascii=False)
        tables = {table["name"]: table for table in inspected["tables"]}

        self.assertTrue(inspected["db_exists"])
        self.assertEqual(inspected["db_path"], "local_storage/abc_road_cctv.db")
        self.assertTrue(inspected["policy"]["read_only"])
        self.assertTrue(inspected["policy"]["row_values_returned"] is False)
        self.assertIn("cameras", tables)
        self.assertIn("events", tables)
        self.assertIn("users", tables)
        self.assertIn("sessions", tables)
        self.assertGreaterEqual(tables["events"]["row_count"], 1)
        self.assertIn("camera_id", tables["events"]["public_columns"])
        self.assertIn("id", tables["sessions"]["public_columns"])
        self.assertGreaterEqual(tables["sessions"]["hidden_sensitive_column_count"], 1)
        self.assertIn('sqlite3 -readonly local_storage/abc_road_cctv.db ".tables"', inspected["safe_read_only_commands"])
        self.assertIn(
            'sqlite3 -readonly local_storage/abc_road_cctv.db ".headers on" ".mode column" "select name,type from sqlite_schema where type in (\'table\',\'index\') order by type,name;"',
            inspected["safe_read_only_commands"],
        )
        self.assertIn(
            'sqlite3 -readonly local_storage/abc_road_cctv.db "select id,user_id,created_at,expires_at,revoked_at from sessions order by id desc limit 20;"',
            inspected["safe_read_only_commands"],
        )
        self.assertIn(
            'sqlite3 -readonly local_storage/abc_road_cctv.db "select event_id,from_status,to_status,actor_user_id,created_at from event_status_history order by id desc limit 20;"',
            inspected["safe_read_only_commands"],
        )
        self.assertEqual(len(inspected["python_read_only_fallback_commands"]), 2)
        self.assertTrue(
            all("file:local_storage/abc_road_cctv.db?mode=ro" in command for command in inspected["python_read_only_fallback_commands"])
        )
        self.assertTrue(all("PRAGMA query_only=ON" in command for command in inspected["python_read_only_fallback_commands"]))
        self.assertIn("use_python_stdlib_fallback_if_sqlite3_cli_is_missing", inspected["manager_check_steps"])
        self.assertNotIn("admin@example.local", raw)
        self.assertNotIn("local-test-password", raw)
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("password_salt", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("stream_url", raw)
        self.assertNotIn("settings_json", raw)
        self.assertNotIn("details_json", raw)
        self.assertNotIn("metadata_json", raw)
        self.assertNotIn("must-not-leak", raw)
        self.assertNotIn("/home/jjy_laptop/private", raw)

    def test_db_read_only_checklist_includes_manager_copy_sequence_without_secret_values(self):
        checklist = self.get_json("/api/db/read-only-checklist")
        dashboard = self.html("/dashboard")
        db_guide = self.html("/db-guide")
        raw = json.dumps(checklist, ensure_ascii=False)
        by_title = {step["title"]: step for step in checklist["manager_copy_sequence"]}

        self.assertTrue(checklist["policy"]["manager_copy_sequence_commands_are_read_only"])
        self.assertEqual(checklist["visible_page"], "/db-guide")
        self.assertEqual(checklist["raw_json_link_visible_only_on"], "/developer")
        self.assertIn("앱 상태 확인", by_title)
        self.assertIn("DB 파일/테이블 확인", by_title)
        self.assertIn("스키마/인덱스 확인", by_title)
        self.assertIn("카메라 운영 상태 확인", by_title)
        self.assertIn("이벤트 처리 상태 확인", by_title)
        self.assertIn("세션 안전 요약 확인", by_title)
        self.assertIn("sqlite_schema where type in", by_title["스키마/인덱스 확인"]["command"])
        self.assertIn("테이블명, 인덱스명, 객체 type", by_title["스키마/인덱스 확인"]["allowed_to_share"])
        self.assertTrue(
            all(
                "curl -fsS http://127.0.0.1:9620/api/health" in step["command"]
                or "sqlite3 -readonly local_storage/abc_road_cctv.db" in step["command"]
                for step in checklist["manager_copy_sequence"]
            )
        )
        self.assertIn("매니저 복사용 DB 확인 순서", db_guide)
        self.assertIn("DB 파일/테이블 확인", db_guide)
        self.assertIn("스키마/인덱스 확인", db_guide)
        self.assertIn("sqlite_schema where type in", db_guide)
        self.assertIn("이벤트 처리 상태 확인", db_guide)
        self.assertNotIn("매니저 복사용 DB 확인 순서", dashboard)
        self.assertNotIn("스키마/인덱스 확인", dashboard)
        self.assertNotIn("admin@example.local", raw)
        self.assertNotIn("local-test-password", raw)
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("password_salt", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("stream_url", raw)
        self.assertNotIn("session_token", raw)

    def test_admin_db_safety_check_is_developer_only_and_privacy_safe(self):
        self.post_json(
            "/api/auth/signup",
            {"email": "admin@example.local", "password": "local-test-password", "display_name": "관리자"},
        )
        self.post_json(
            "/api/events",
            {
                "camera_id": "db-safety-cam",
                "label": "road_obstacle",
                "confidence": 0.91,
                "risk": "high",
                "status": "new",
                "details": {"private_path": "/home/jjy_laptop/private/frame.jpg", "token_hash": "must-not-leak"},
            },
        )

        safety = self.get_json("/api/admin-db-safety-check")
        raw = json.dumps(safety, ensure_ascii=False)
        developer = self.html("/developer")
        dashboard = self.html("/dashboard")
        db_guide = self.html("/db-guide")

        self.assertEqual(safety["scope"], "admin_db_safety_check")
        self.assertTrue(safety["ok"])
        self.assertTrue(safety["policy"]["developer_api_only"])
        self.assertTrue(safety["checks"]["safe_commands_are_read_only"])
        self.assertTrue(safety["checks"]["python_fallback_is_query_only"])
        self.assertTrue(safety["checks"]["row_values_not_returned"])
        self.assertTrue(safety["checks"]["secret_column_names_not_returned"])
        self.assertEqual(safety["visible_pages"]["db_commands"], "/db-guide")
        self.assertEqual(safety["visible_pages"]["raw_json"], "/developer")
        self.assertFalse(safety["visible_pages"]["normal_operator_pages_show_db_commands"])
        self.assertGreaterEqual(safety["command_summary"]["sqlite_read_only_command_count"], 1)
        self.assertIn("events", {table["name"] for table in safety["tables"]})
        self.assertIn('href="/api/admin-db-safety-check"', developer)
        self.assertNotIn('href="/api/admin-db-safety-check"', dashboard)
        self.assertNotIn('href="/api/admin-db-safety-check"', db_guide)
        self.assertNotIn("admin@example.local", raw)
        self.assertNotIn("local-test-password", raw)
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("password_salt", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("stream_url", raw)
        self.assertNotIn("settings_json", raw)
        self.assertNotIn("details_json", raw)
        self.assertNotIn("metadata_json", raw)
        self.assertNotIn("must-not-leak", raw)
        self.assertNotIn("/home/jjy_laptop/private", raw)

    def test_work_status_page_explains_integrated_dashboard_and_qa_roles(self):
        html = self.html("/work-status")

        self.assertIn("9520은 매니저/프로세스/비용/Codex 사용량 전용", html)
        self.assertIn("프로젝트 진행률", html)
        self.assertIn("Codex 5시간", html)
        self.assertIn("서버 비용/상태", html)
        self.assertIn("GPU 비용/상태", html)
        self.assertIn("작업자 요약", html)
        self.assertIn("<th>작업자</th><th>상태</th><th>현재 역할/요약</th><th>heartbeat</th>", html)
        self.assertIn("<td>dashboardworker</td>", html)
        self.assertIn("<td>qaworker</td>", html)
        self.assertIn("다음 작업", html)
        self.assertIn("Blocker/SKIP", html)
        self.assertIn("상태 출처", html)
        self.assertIn("runtime JSON의 allowlist 필드만 사용", html)
        self.assertIn("9620 관리자 화면", html)
        self.assertIn("제품 관리자 UI는 로그인/회원가입 첫 화면에서 시작합니다.", html)
        self.assertIn("http://127.0.0.1:9620/", html)
        self.assertIn("http://32.192.196.129:9620/", html)
        self.assertIn("9620 health 확인", html)
        self.assertIn("Wi-Fi health는 호스트 네트워크 상태에 따라 타임아웃될 수 있으므로 로컬 health와 함께 판정합니다.", html)
        self.assertIn("http://127.0.0.1:9620/api/health", html)
        self.assertIn("http://32.192.196.129:9620/api/health", html)
        self.assertIn("http://127.0.0.1:9520/", html)
        self.assertIn("http://32.192.196.129:9520/", html)
        self.assertIn("9620/9520 역할 분리 확인", html)
        self.assertIn("필수 HTML route smoke", html)
        self.assertIn("다중 페이지 관리자 UI가 실제 별도 HTML route로 살아 있는지 재시작 직후 확인합니다.", html)
        self.assertIn("<td>로그인/회원가입 첫 화면</td><td><code>curl -fsS http://127.0.0.1:9620/</code></td><td>대시보드가 아니라 로그인/회원가입 선택이 먼저 보여야 함</td>", html)
        self.assertIn("<td>관리자 개요</td><td><code>curl -fsS http://127.0.0.1:9620/dashboard</code></td><td>카메라/이벤트/인증/모델 한눈에 보기</td>", html)
        self.assertIn("<td>관리자 개요 별칭</td><td><code>curl -fsS http://127.0.0.1:9620/overview</code></td><td>관리자 개요와 같은 별도 HTML route</td>", html)
        self.assertIn("<td>운영 설정</td><td><code>curl -fsS http://127.0.0.1:9620/settings</code></td><td>하드코딩 금지와 설정 출처 경계</td>", html)
        self.assertIn("<td>고급/API/테스트</td><td><code>curl -fsS http://127.0.0.1:9620/developer</code></td><td>raw JSON/curl smoke 전용</td>", html)
        self.assertIn("<td>고급/API 별칭</td><td><code>curl -fsS http://127.0.0.1:9620/api-tools</code></td><td>고급/API/테스트와 같은 화면</td>", html)
        self.assertIn("<td>DB 확인 안내</td><td><code>curl -fsS http://127.0.0.1:9620/db-guide</code></td><td>SQLite 읽기 전용 확인 명령</td>", html)
        self.assertIn("worker 이름만 보고 미작업으로 판단하지 않습니다.", html)
        self.assertIn("<th>대상</th><th>역할</th><th>확인 화면</th>", html)
        self.assertIn("<td>9620 관리자 UI</td><td>로그인/회원가입, 카메라, 이벤트, 인증, 모델, DB 안내의 제품 화면</td>", html)
        self.assertIn("<td>9520 작업 현황</td><td>작업자, 비용, Codex 사용량, 장기 실행 상태 확인</td>", html)
        self.assertIn("<td>dashboardworker/qaworker</td><td>통합 작업에 포함/자동 검증 단계에 포함될 수 있음</td>", html)
        self.assertIn("작업 현황 판단 기준", html)
        self.assertIn("검증된 기능, 테스트 결과, 9620 live smoke 기준", html)
        self.assertIn("<th>판단 항목</th><th>우선 증거</th><th>오해 방지</th>", html)
        self.assertIn("<td>제품 기능 완료</td><td>9620 HTML route와 API smoke HTTP 200</td><td>담당 worker가 달라도 실제 화면 반영을 우선</td>", html)
        self.assertIn("<td>dashboardworker 역할</td><td>관리자 UI route, 한국어 화면, raw API 격리 테스트</td><td>backendworker가 UI를 구현해도 통합 작업에 포함</td>", html)
        self.assertIn("<td>qaworker 역할</td><td><code>python3 -m unittest discover -s tests -v</code>와 smoke 결과</td><td>자동 검증이 통과하면 단순 미작업으로 표시하지 않음</td>", html)
        self.assertIn("dashboardworker와 qaworker는", html)
        self.assertIn("통합 작업에 포함/자동 검증 단계에 포함", html)
        self.assertNotIn("token_hash", html)
        self.assertNotIn("password_hash", html)
        self.assertNotIn("session_token", html)
        self.assertNotIn("local_storage/camera_frames", html)

    def test_api_status_alias_returns_public_status(self):
        status = self.get_json("/api/status")
        raw = json.dumps(status, ensure_ascii=False)

        self.assertEqual(status["project"], "ABC_ROAD_CCTV_PROJECT")
        self.assertEqual(status["mode"], "server-first-always-on")
        self.assertIn("summary", status)
        self.assertIn("camera_health_counts", status)
        self.assertFalse(status["privacy"]["contains_stream_urls"])
        self.assertFalse(status["privacy"]["contains_private_paths"])
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("token_hash", raw)

    def test_camera_event_summary_api_and_page_show_safe_workload_counts(self):
        self.post_json(
            "/api/events",
            {
                "camera_id": "camera-workload-a",
                "label": "road_obstacle",
                "confidence": 0.91,
                "risk": "high",
                "status": "new",
                "details": {
                    "private_path": "/home/jjy_laptop/private/frame-a.jpg",
                    "stream_url": "http://127.0.0.1:9621/private-video",
                    "token_hash": "must-not-leak",
                },
            },
        )
        self.post_json(
            "/api/events",
            {
                "camera_id": "camera-workload-a",
                "label": "road_obstacle",
                "confidence": 0.82,
                "risk": "medium",
                "status": "acknowledged",
                "details": {"private_path": "/home/jjy_laptop/private/frame-b.jpg"},
            },
        )
        self.post_json(
            "/api/events",
            {
                "camera_id": "camera-workload-b",
                "label": "road_obstacle",
                "confidence": 0.75,
                "risk": "medium",
                "status": "resolved",
                "details": {"privacy": "metadata_only_no_frame_storage"},
            },
        )

        summary = self.get_json("/api/cameras/event-summary")
        state = self.get_json("/api/dashboard-state")
        cameras_html = self.html("/cameras")
        developer_html = self.html("/developer")
        raw = json.dumps({"summary": summary, "state": state}, ensure_ascii=False)
        by_camera = {record["camera_id"]: record for record in summary["records"]}

        self.assertIn("camera-workload-a", by_camera)
        self.assertEqual(by_camera["camera-workload-a"]["event_count"], 2)
        self.assertEqual(by_camera["camera-workload-a"]["unresolved_count"], 2)
        self.assertEqual(by_camera["camera-workload-a"]["status_counts"]["new"], 1)
        self.assertEqual(by_camera["camera-workload-a"]["status_counts"]["acknowledged"], 1)
        self.assertEqual(by_camera["camera-workload-b"]["unresolved_count"], 0)
        self.assertEqual(summary["total_unresolved"], 2)
        self.assertIn("camera_event_summary", state)
        self.assertIn("카메라별 이벤트 요약", cameras_html)
        self.assertIn("camera-workload-a", cameras_html)
        self.assertIn('href="/api/cameras/event-summary"', developer_html)
        self.assertNotIn('href="/api/cameras/event-summary"', cameras_html)
        self.assertNotIn('"private_path"', raw)
        self.assertNotIn('"stream_url"', raw)
        self.assertNotIn('"token_hash"', raw)
        self.assertNotIn("must-not-leak", raw)
        self.assertNotIn("/home/jjy_laptop/private", raw)
        self.assertNotIn("http://127.0.0.1:9621/private-video", raw)

    def test_status_dashboard_explains_integrated_dashboard_and_qa_roles(self):
        from scripts.status_dashboard import ko_text, timeline_items, worker_cards, worker_task_text

        translated = ko_text("continuous feature coding: auth DB API camera YOLO status")
        cards = worker_cards(
            {
                "backendworker": {"state": "covered_by_manager", "task": None, "last_heartbeat": None},
                "dashboardworker": {"state": "offline", "task": None, "last_heartbeat": None},
                "qaworker": {"state": "idle", "task": None, "last_heartbeat": None},
            }
        )
        by_name = {card["name"]: card for card in cards}
        timeline = timeline_items(
            {},
            {
                "dashboardworker": {"state": "offline", "task": None, "last_heartbeat": "2030-06-22T00:00:00+00:00"},
                "qaworker": {"state": "idle", "task": None, "last_heartbeat": "2030-06-22T00:00:01+00:00"},
            },
            [],
        )
        timeline_text = json.dumps(timeline, ensure_ascii=False)

        self.assertIn("dashboardworker UI 반영", translated)
        self.assertIn("qaworker 자동 테스트", translated)
        self.assertIn("backendworker 역할은 현재 Codex 기능 개발 프로세스와 매니저 검증 루프에 통합", by_name["backendworker"]["task"])
        self.assertIn("dashboardworker는 별도 장기 프로세스", by_name["dashboardworker"]["task"])
        self.assertIn("qaworker는 별도 장기 프로세스가 아니라 py_compile·unittest·smoke", by_name["qaworker"]["task"])
        self.assertIn(
            "dashboardworker는 별도 장기 프로세스가 아니라 현재 기능 개발/매니저 관제에 통합",
            worker_task_text("dashboardworker", {"state": "running", "task": "dashboard UI integrated into backend feature iteration"}),
        )
        self.assertIn("dashboardworker는 별도 장기 프로세스가 아니라 매니저 관제에 통합", timeline_text)
        self.assertIn("qaworker는 별도 장기 프로세스가 아니라 테스트·smoke·브라우저 검증", timeline_text)

    def test_status_dashboard_uses_checklist_instead_of_progress_percent_ui(self):
        from scripts.status_dashboard import render_html

        html = render_html(
            {
                "generated_at_display": "2026/06/22 12:00:00",
                "root": "/tmp/project",
                "project": {
                    "overall_status": "working",
                    "phase": "local-mvp-camera-sender-ready",
                    "active_mode": "local_laptop_only_isolated",
                    "progress_percent": 85,
                    "last_3h_achievements": ["로그인 UI 완성"],
                    "next_actions": ["카메라 연결 확인"],
                    "blockers": ["GPU 승인 대기"],
                },
                "feature_worker": {"state": "running", "message": "iteration 18 coding"},
                "codex": {
                    "codex_5h_remaining": "98% 남음 (2% 사용)",
                    "codex_weekly_remaining": "79% 남음 (21% 사용)",
                    "primary_5h": {"resets_at_iso": "2026-06-22T09:45:58+00:00"},
                    "secondary_weekly": {"resets_at_iso": "2026-06-25T08:00:00+00:00"},
                    "latest_observed_at": "2026-06-22T05:02:49+00:00",
                    "plan_type": "pro",
                    "source_note": "Codex CLI JSONL token_count/rate_limits 이벤트에서 읽은 실제 관측값입니다.",
                    "hourly_usage": [
                        {
                            "hour": "2026-06-22 05:00 UTC",
                            "turn_count": 3,
                            "total_tokens": 123456,
                            "cached_input_tokens": 100000,
                        }
                    ],
                },
                "cost": {},
                "ports": {},
                "process_details": [
                    {
                        "name": "상태 대시보드",
                        "pid": 123,
                        "state": "running",
                        "stat": "S",
                        "started_at_display": "2026/06/22 11:50:00",
                        "elapsed_seconds": 600,
                        "elapsed_display": "10분",
                        "command": "python3 scripts/status_dashboard.py",
                    }
                ],
                "worker_cards": [
                    {
                        "name": "backendworker",
                        "state": "working",
                        "tone": "good",
                        "task": "API 구현",
                        "started_at_display": "2026/06/22 11:45:00",
                        "elapsed_seconds": 900,
                        "elapsed_display": "15분",
                        "last_heartbeat_display": "2026/06/22 12:00:00",
                        "progress_percent": 65,
                    }
                ],
                "timeline": [],
            }
        ).decode("utf-8")

        self.assertIn("작업 체크리스트", html)
        self.assertIn("진행도 % 대신 작업 체크리스트", html)
        self.assertIn("지금 실제로 하는 일", html)
        self.assertIn("작업 시간 감시", html)
        self.assertIn("냉정 평가", html)
        self.assertIn("카메라 게이트 판정", html)
        self.assertIn("성과/실사용 기준 평가", html)
        self.assertIn("완료만 체크", html)
        self.assertIn('type="checkbox" disabled checked', html)
        self.assertIn('state-working', html)
        self.assertIn('state-waiting', html)
        self.assertIn('state-blocked', html)
        self.assertIn("로그인 UI 완성", html)
        self.assertIn("카메라 연결 확인", html)
        self.assertIn("GPU 승인 대기", html)
        self.assertIn("확인 방식</dt><dd>체크리스트", html)
        self.assertIn("5시간 기준 남은 사용량", html)
        self.assertIn("98% 남음 (2% 사용)", html)
        self.assertIn("주간 기준 남은 사용량", html)
        self.assertIn("실제 관측 데이터", html)
        self.assertNotIn("시간별 사용량 그래프", html)
        self.assertNotIn("2026-06-22 05:00 UTC", html)
        self.assertNotIn("관측 기간 합계 대비", html)
        self.assertNotIn("123,456", html)
        self.assertNotIn("총 토큰", html)
        self.assertNotIn("캐시 입력 토큰", html)
        self.assertIn("화면은 페이지 새로고침 없이 자동 갱신합니다", html)
        self.assertIn('id="live-status-pill"', html)
        self.assertIn("실시간 갱신 대기", html)
        self.assertIn("async function liveUpdateDashboard()", html)
        self.assertIn("?live=1", html)
        self.assertIn("setInterval(liveUpdateDashboard,5000)", html)
        self.assertNotIn('http-equiv="refresh"', html)
        self.assertNotIn("<h2>전체 상태</h2>", html)
        self.assertNotIn("프로젝트 격리 상태", html)
        self.assertNotIn('role="progressbar"', html)
        self.assertNotIn(">85%</div>", html)

    def test_status_dashboard_shows_yolo_model_work_status_without_real_inference_claim(self):
        from scripts.status_dashboard import model_work_status, render_html

        with patch.dict(os.environ, {"ABC_DETECTOR_MODEL_PATH": "", "ABC_YOLO11_MODEL": ""}, clear=False):
            status = model_work_status()
        html = render_html(
            {
                "generated_at_display": "2026/06/24 01:10:00",
                "root": "/tmp/project",
                "project": {"overall_status": "working", "phase": "yolo-safe-fallback", "current_work_ko": "YOLO CPU/fallback 검출 파이프라인 사전작업"},
                "feature_worker": {"state": "running", "message": "YOLO safe fallback"},
                "model": status,
                "codex": {},
                "cost": {},
                "ports": {},
                "process_details": [],
                "worker_cards": [],
                "timeline": [],
            }
        ).decode("utf-8")
        raw = json.dumps(status, ensure_ascii=False)

        self.assertIn("YOLO/모델 사전작업", html)
        self.assertIn("경로 설정", html)
        self.assertIn("파일 존재", html)
        self.assertIn("fallback", html)
        self.assertIn("실제 추론", html)
        self.assertIn("다음 조치:", html)
        self.assertIn("카메라 게이트: 미통과", html)
        self.assertFalse(status["real_inference_active"])
        self.assertFalse(status["camera_gate_passed"])
        self.assertTrue(status["fallback_detector_active"])
        self.assertEqual(status["privacy"], "no_model_absolute_path_no_pixels_no_tokens")
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("ABC_DETECTOR_MODEL_PATH=", raw)

    def test_status_dashboard_prefers_real_camera_gate_and_integrated_processor_status(self):
        from scripts.status_dashboard import render_html, worker_cards

        cards = worker_cards(
            {
                "backendworker": {"state": "covered_by_active_coding", "task": "현재 Codex 기능 개발 프로세스에 통합", "last_heartbeat": "2026-06-23T15:52:00+00:00"},
                "visionworker": {"state": "integrated_verification", "task": "실제 화면 검증에 포함", "last_heartbeat": "2026-06-23T15:52:00+00:00"},
                "dashboardworker": {"state": "integrated_verification", "task": "실제 렌더 route 기준", "last_heartbeat": "2026-06-23T15:52:00+00:00"},
                "qaworker": {"state": "integrated_verification", "task": "브라우저 화면 smoke 포함", "last_heartbeat": "2026-06-23T15:52:00+00:00"},
            }
        )
        html = render_html(
            {
                "generated_at_display": "2026/06/24 00:52:00",
                "root": "/tmp/project",
                "project": {"overall_status": "working", "phase": "camera-user-view-gate-verification", "last_3h_achievements": [], "next_actions": [], "blockers": []},
                "feature_worker": {"state": "running", "message": "iteration 39 coding"},
                "camera_gate": {"ingress_fps": 24.5, "display_fps": 25.11, "duplicate_count": 0, "out_of_order_count": 0, "max_latency_ms": 31, "blocking_reasons": ["ingress_fps 24.5"]},
                "codex": {},
                "cost": {},
                "ports": {},
                "process_details": [],
                "worker_cards": cards,
                "timeline": [],
            }
        ).decode("utf-8")

        self.assertIn("실제 대시보드 화면 기준 카메라 프레임/FPS/지연 게이트 검증", html)
        self.assertIn("냉정 평가", html)
        self.assertIn("카메라 게이트 판정", html)
        self.assertIn("주의: 끊김 체감 가능, 30fps 미달", html)
        self.assertIn("작업 성과는 아직 30fps 게이트 미통과", html)
        self.assertIn("카메라 게이트 <b>6 / 10</b>", html)
        self.assertIn("수신 24.5fps", html)
        self.assertIn("표시 25.11fps", html)
        self.assertIn("순서역전 0", html)
        self.assertIn("지연최대 31ms", html)
        self.assertIn("통합 작업에 포함", html)
        self.assertIn("통합 검증", html)
        self.assertNotIn("iteration 39 coding</p><p class=\"summary-text\">iteration 39 coding", html)

    def test_status_dashboard_always_explains_integrated_dashboard_and_qa_roles(self):
        from scripts.status_dashboard import render_html

        html = render_html(
            {
                "generated_at_display": "2026/06/24 00:52:00",
                "root": "/tmp/project",
                "project": {"overall_status": "working", "phase": "status-role-wording", "last_3h_achievements": [], "next_actions": [], "blockers": []},
                "feature_worker": {"state": "running", "message": "iteration coding"},
                "camera_gate": {},
                "codex": {},
                "cost": {},
                "ports": {},
                "process_details": [],
                "worker_cards": [],
                "timeline": [],
            }
        ).decode("utf-8")

        self.assertIn("통합 역할 안내", html)
        self.assertIn("dashboardworker와 qaworker는 별도 장기 프로세스가 없더라도 오프라인 실패가 아닙니다.", html)
        self.assertIn("통합 작업에 포함", html)
        self.assertIn("자동 검증", html)

    def test_background_processor_collects_real_codex_rate_limits_and_hourly_usage(self):
        from scripts.background_processor import collect_codex_usage_status

        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / "sessions" / "2026" / "06" / "22"
            session_dir.mkdir(parents=True)
            session_file = session_dir / "rollout-test.jsonl"
            events = [
                {
                    "timestamp": "2026-06-22T05:01:00.000Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "last_token_usage": {
                                "input_tokens": 1000,
                                "cached_input_tokens": 400,
                                "output_tokens": 50,
                                "reasoning_output_tokens": 10,
                                "total_tokens": 1060,
                            }
                        },
                        "rate_limits": {
                            "primary": {"used_percent": 2.0, "window_minutes": 300, "resets_at": 1782121558},
                            "secondary": {"used_percent": 21.0, "window_minutes": 10080, "resets_at": 1782344538},
                            "plan_type": "pro",
                        },
                    },
                },
                {
                    "timestamp": "2026-06-22T05:30:00.000Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "last_token_usage": {
                                "input_tokens": 2000,
                                "cached_input_tokens": 800,
                                "output_tokens": 100,
                                "reasoning_output_tokens": 20,
                                "total_tokens": 2120,
                            }
                        },
                        "rate_limits": {
                            "primary": {"used_percent": 3.0, "window_minutes": 300, "resets_at": 1782121558},
                            "secondary": {"used_percent": 22.0, "window_minutes": 10080, "resets_at": 1782344538},
                            "plan_type": "pro",
                        },
                    },
                },
            ]
            session_file.write_text("\n".join(json.dumps(event) for event in events) + "\n", encoding="utf-8")

            status = collect_codex_usage_status(codex_home=Path(tmp), hours=24)

        self.assertEqual(status["codex_5h_remaining"], "97% 남음 (3% 사용)")
        self.assertEqual(status["codex_weekly_remaining"], "78% 남음 (22% 사용)")
        self.assertEqual(status["plan_type"], "pro")
        self.assertEqual(status["hourly_usage"][0]["hour"], "2026-06-22 05:00 UTC")
        self.assertEqual(status["hourly_usage"][0]["turn_count"], 2)
        self.assertEqual(status["hourly_usage"][0]["total_tokens"], 3180)
        self.assertEqual(status["hourly_usage"][0]["cached_input_tokens"], 1200)
        self.assertIn("Codex CLI JSONL token_count/rate_limits", status["source_note"])

    def test_detector_status_endpoint_reports_mock_fallback_without_private_paths(self):
        status = self.get_json("/api/detector/status")
        model_status = self.get_json("/api/model/status")
        raw = json.dumps(status, ensure_ascii=False)

        self.assertEqual(status["detector"]["mode"], "yolo11_optional_cpu_with_metadata_fallback")
        self.assertEqual(status["detector"]["current_mode"], "yolo11_optional_cpu_with_metadata_fallback")
        self.assertEqual(status["detector"]["backend_type"], "metadata_fallback")
        self.assertTrue(status["detector"]["fallback_detector_active"])
        self.assertEqual(status["detector"]["model_status"], "not_configured")
        self.assertFalse(status["detector"]["real_model_inference_active"])
        self.assertFalse(status["detector"]["real_model_ready"])
        self.assertEqual(status["detector"]["inference_activation"], "waiting_for_dependencies_or_model")
        self.assertFalse(status["detector"]["can_attempt_real_inference"])
        self.assertEqual(status["detector"]["readiness_warning"], "model_path_not_configured")
        self.assertEqual(status["detector"]["next_step"], "set_ABC_DETECTOR_MODEL_PATH_to_local_model_file")
        self.assertEqual(status["detector"]["contract"]["version"], "metadata-fallback-v1")
        self.assertEqual(status["detector"]["contract"]["accepted_input"], "metadata_json_only")
        self.assertIn("bbox", status["detector"]["contract"]["accepted_metadata_fields"])
        self.assertTrue(status["detector"]["contract"]["frame_bytes_allowed"])
        self.assertFalse(status["detector"]["contract"]["camera_streams_allowed"])
        self.assertIn("ultralytics_and_runtime_dependencies_available", status["detector"]["contract"]["real_model_enablement_requirements"])
        self.assertFalse(status["detector"]["model_path_configured"])
        self.assertTrue(status["detector"]["safe_to_publish"])
        self.assertTrue(status["detector"]["model_path_redacted"])
        self.assertIn(status["detector"]["yolo_status"], {"waiting_for_model_path", "model_missing", "dependency_missing", "ready"})
        self.assertEqual(model_status["detector"]["model_status"], status["detector"]["model_status"])
        self.assertEqual(model_status["detector"]["contract"], status["detector"]["contract"])
        self.assertEqual(status["detector"]["privacy"], "metadata_only_no_frame_storage")
        self.assertNotIn('"stream_url"', raw)
        self.assertNotIn("/home/jjy_laptop", raw)

    def test_model_status_endpoint_reports_missing_configured_file_without_path_leak(self):
        missing_model = str(Path(self.tmp.name) / "missing-yolo.pt")

        with patch.dict(os.environ, {"ABC_DETECTOR_MODEL_PATH": missing_model}, clear=False):
            status = self.get_json("/api/model/status")
            readiness = self.get_json("/api/readiness")
            state = self.get_json("/api/dashboard-state")
        raw = json.dumps({"status": status, "readiness": readiness, "state": state}, ensure_ascii=False)

        self.assertEqual(status["detector"]["model_status"], "missing")
        self.assertEqual(status["detector"]["yolo_status"], "model_missing")
        self.assertTrue(status["detector"]["model_path_configured"])
        self.assertFalse(status["detector"]["model_file_present"])
        self.assertFalse(status["detector"]["can_attempt_real_inference"])
        self.assertEqual(status["detector"]["readiness_warning"], "configured_model_file_missing")
        self.assertEqual(status["detector"]["next_step"], "place_model_file_at_configured_path_or_update_config")
        self.assertEqual(readiness["checks"]["detector_contract"]["readiness_warning"], "configured_model_file_missing")
        self.assertIn("configured_model_file_missing", readiness["warnings"])
        self.assertIn("real_yolo_inference_not_active", readiness["warnings"])
        self.assertEqual(state["detector"]["readiness_warning"], "configured_model_file_missing")
        self.assertNotIn(missing_model, raw)
        self.assertNotIn(str(Path(missing_model).parent), raw)
        self.assertNotIn('"stream_url"', raw)

    def test_model_status_endpoint_reports_present_file_but_loader_disabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            model_path = Path(tmp) / "tiny-placeholder.pt"
            model_path.write_bytes(b"placeholder")
            with patch.dict(os.environ, {"ABC_DETECTOR_MODEL_PATH": str(model_path)}, clear=False):
                status = self.get_json("/api/model/status")
                readiness = self.get_json("/api/readiness")
        raw = json.dumps({"status": status, "readiness": readiness}, ensure_ascii=False)

        self.assertIn(status["detector"]["model_status"], {"present", "dependency_missing"})
        self.assertTrue(status["detector"]["model_file_present"])
        self.assertEqual(status["detector"]["configured_model_name"], "tiny-placeholder.pt")
        self.assertIn(status["detector"]["can_attempt_real_inference"], {False, True})
        self.assertIn(status["detector"]["readiness_warning"], {None, "install_ultralytics_torch_opencv_numpy_for_cpu_yolo11"})
        self.assertIn(status["detector"]["next_step"], {"install_ultralytics_torch_opencv_numpy_for_cpu_yolo11", "run_background_cpu_smoke_inference_and_quality_loop"})
        self.assertIn(readiness["checks"]["detector_contract"]["next_step"], {"install_ultralytics_torch_opencv_numpy_for_cpu_yolo11", "run_background_cpu_smoke_inference_and_quality_loop"})
        if status["detector"]["readiness_warning"]:
            self.assertIn(status["detector"]["readiness_warning"], readiness["warnings"])
        self.assertNotIn(str(model_path), raw)
        self.assertNotIn(str(model_path.parent), raw)

    def test_model_page_shows_operator_readiness_table_without_private_paths_or_raw_api_links(self):
        rendered = self.html("/model")

        self.assertIn("모델/YOLO 상태", rendered)
        self.assertIn("YOLO 운영 게이트 체크리스트", rendered)
        self.assertIn("운영자 모델 판정표", rendered)
        self.assertIn("모델 운영 게이트 요약", rendered)
        self.assertIn("fallback 이벤트 파이프라인", rendered)
        self.assertIn("모델 설정 원천", rendered)
        self.assertIn("<tr><td>허용 env 키</td><td><code>ABC_DETECTOR_MODEL_PATH, ABC_YOLO11_MODEL</code></td><td>둘 중 하나에 로컬 YOLO11 모델 파일 경로를 설정</td></tr>", rendered)
        self.assertIn("<tr><td>선택된 env 키</td><td>없음</td><td>모델 경로 env 미설정</td></tr>", rendered)
        self.assertIn("<tr><td>경로값 공개</td><td>아니오</td><td>절대경로/비공개 파일 위치는 화면에 렌더링하지 않음</td></tr>", rendered)
        self.assertIn("실제 추론 완료와 카메라 게이트 통과를 분리해서 표시합니다. 하나라도 대기 상태이면 완료로 주장하지 않습니다.", rendered)
        self.assertIn("<th>게이트</th><th>현재 상태</th><th>판정</th><th>다음 조치</th>", rendered)
        self.assertIn("<td>모델 경로 설정</td><td>미설정</td><td>대기</td><td>ABC_DETECTOR_MODEL_PATH 또는 ABC_YOLO11_MODEL을 로컬 모델 파일로 설정하세요.</td>", rendered)
        self.assertIn("<td>fallback 이벤트 생성</td><td>활성</td><td>통과</td><td>metadata fallback으로 이벤트 생성 경로를 유지하세요.</td>", rendered)
        self.assertIn("<td>실제 YOLO 추론</td><td>비활성</td><td>대기</td><td>실제 추론 완료로 주장하지 말고 fallback 상태로 표시하세요.</td>", rendered)
        self.assertIn("<td>카메라 품질 게이트</td><td>미통과</td><td>대기</td><td>display FPS, frame_id 단조 증가, duplicate_count, latency 실측을 통과해야 합니다.</td>", rendered)
        self.assertIn("모델 준비 상태를 운영자가 바로 해석할 수 있게 현재 판정, 다음 조치, 금지 사항을 분리해서 표시합니다.", rendered)
        self.assertIn("<th>항목</th><th>현재 값</th><th>운영자 판단</th>", rendered)
        self.assertIn("<td>YOLO 설정 여부</td><td>미설정</td><td>필요 시 ABC_DETECTOR_MODEL_PATH를 로컬 모델 파일로 설정</td>", rendered)
        self.assertIn("<td>모델 파일 존재</td><td>없음</td><td>대형 모델 다운로드 없이 파일 준비 상태만 확인</td>", rendered)
        self.assertIn("<td>실제 추론 활성</td><td>비활성</td><td>metadata fallback으로 MVP 기능 유지</td>", rendered)
        self.assertIn("<td>이벤트 발생 준비</td><td>준비됨</td><td>fallback metadata 이벤트 생성은 사용 가능하지만, 실제 YOLO 추론과 카메라 품질 게이트는 아직 별도 통과가 필요합니다.</td>", rendered)
        self.assertIn("<td>다음 조치</td><td>set_ABC_DETECTOR_MODEL_PATH_to_local_model_file</td><td>유료 GPU 생성, 대형 모델 다운로드, 비공개 경로 노출 없이 진행</td>", rendered)
        self.assertIn("<tr><td>이벤트 생성 경로</td><td><code>/api/detect-metadata</code></td><td>camera_id와 metadata_json_only 입력</td></tr>", rendered)
        self.assertIn("<tr><td>파이프라인 활성</td><td>활성</td><td>metadata fallback 이벤트 생성 가능</td></tr>", rendered)
        self.assertIn("<td>완료 주장 기준</td><td>아직 불가</td><td>실제 YOLO 추론 활성과 카메라 display FPS/frame_id/duplicate/latency 실측을 모두 확인해야 합니다.</td>", rendered)
        self.assertIn("YOLO 안전 실행 영수증", rendered)
        self.assertIn("유료 GPU/클라우드 생성과 대형 모델 자동 다운로드 없이 로컬 설정, 파일 존재, CPU 의존성, 카메라 게이트를 분리 확인합니다.", rendered)
        self.assertIn("<tr><td>유료 GPU/클라우드 생성</td><td>미시작</td><td>별도 승인 전 생성하지 않음</td></tr>", rendered)
        self.assertIn("<tr><td>대형 모델 자동 다운로드</td><td>미시작</td><td>로컬 모델 파일만 사용</td></tr>", rendered)
        self.assertIn("<tr><td>모델 경로값 공개</td><td>아니오</td><td>절대경로/비공개 위치를 화면에 표시하지 않음</td></tr>", rendered)
        self.assertIn("<tr><td>fallback 유지</td><td>활성</td><td>실제 YOLO 전까지 metadata 이벤트 경로 유지</td></tr>", rendered)
        self.assertIn("<tr><td>fallback 이벤트 생성</td><td>활성</td><td>metadata 입력만으로 안전 이벤트 경로를 유지</td></tr>", rendered)
        self.assertIn("<tr><td>실제 YOLO 추론</td><td>비활성</td><td>비활성이면 완료 주장 금지</td></tr>", rendered)
        self.assertIn("<tr><td>카메라 품질 게이트</td><td>미통과</td><td>display FPS, frame_id, duplicate, latency 실측 필요</td></tr>", rendered)
        self.assertIn("<tr><td>최종 완료 주장</td><td>아직 불가</td><td>실제 추론과 카메라 게이트를 모두 통과해야 함</td></tr>", rendered)
        self.assertIn("카메라 품질 게이트 기준", rendered)
        self.assertIn("YOLO 상태가 준비되어도 카메라 실측 게이트는 별도입니다.", rendered)
        self.assertIn("<tr><td>display_fps</td><td>1920×1080 화면 표시 기준 30fps 근접</td><td>미통과/실측 대기</td></tr>", rendered)
        self.assertIn("<tr><td>frame_id_monotonic</td><td>프레임 ID가 이전 값으로 돌아가지 않음</td><td>미통과/실측 대기</td></tr>", rendered)
        self.assertIn("<tr><td>duplicate_count</td><td>관제 샘플 구간 중복 프레임 0</td><td>미통과/실측 대기</td></tr>", rendered)
        self.assertIn("<tr><td>max_latency_ms</td><td>최대 지연 100ms 이하</td><td>미통과/실측 대기</td></tr>", rendered)
        self.assertNotIn('href="/api/model/status"', rendered)
        self.assertNotIn('href="/api/model/event-pipeline"', rendered)
        self.assertNotIn('href="/api/model/operator-gate"', rendered)
        self.assertNotIn('href="/api/dashboard-state"', rendered)
        self.assertNotIn("/home/jjy_laptop", rendered)
        self.assertNotIn("/home/ubuntu", rendered)
        self.assertNotIn("token_hash", rendered)

    def test_camera_quality_gate_endpoint_is_developer_only_and_never_claims_browser_acceptance(self):
        quality_gate = self.get_json("/api/cameras/quality-gate")["quality_gate"]
        model_html = self.html("/model")
        cameras_html = self.html("/cameras")
        developer_html = self.html("/developer")
        raw = json.dumps(quality_gate, ensure_ascii=False)

        self.assertEqual(quality_gate["scope"], "camera_quality_gate_evidence")
        self.assertFalse(quality_gate["gate_passed"])
        self.assertFalse(quality_gate["browser_display_verified"])
        self.assertIn("display_fps", quality_gate["required_metrics"])
        self.assertIn("frame_id_monotonic", quality_gate["required_metrics"])
        self.assertIn("duplicate_count", quality_gate["required_metrics"])
        self.assertIn("max_latency_ms", quality_gate["required_metrics"])
        self.assertTrue(quality_gate["policy"]["server_metrics_alone_are_not_final_acceptance"])
        self.assertTrue(quality_gate["policy"]["requires_rendered_cctv_live_screen"])
        self.assertEqual(quality_gate["policy"]["verification_screen"], "/cctv-live")
        self.assertTrue(quality_gate["privacy"]["metadata_only"])
        self.assertFalse(quality_gate["privacy"]["contains_frame_pixels"])
        self.assertFalse(quality_gate["privacy"]["contains_private_paths"])
        self.assertFalse(quality_gate["privacy"]["contains_stream_urls"])
        self.assertIn("카메라 품질 게이트 실측 근거", model_html)
        self.assertNotIn('href="/api/cameras/quality-gate"', model_html)
        self.assertNotIn('href="/api/cameras/quality-gate"', cameras_html)
        self.assertIn('href="/api/cameras/quality-gate"', developer_html)
        self.assertNotIn("/home/jjy_laptop", raw)
        self.assertNotIn("/home/ubuntu", raw)
        self.assertNotIn('"stream_url":', raw)
        self.assertNotIn("token_hash", raw)

    def test_cctv_stream_header_sample_is_visible_on_live_screen_and_raw_link_is_developer_only(self):
        header_sample = self.get_json("/api/cctv/header-sample")["header_sample"]
        live_state = self.get_json("/api/cctv/live-state")
        dashboard_state = self.get_json("/api/dashboard-state")
        cctv_html = self.html("/cctv-live")
        developer_html = self.html("/developer")
        raw = json.dumps(
            {
                "header_sample": header_sample,
                "live_state": live_state.get("stream_header_sample"),
                "dashboard_state": dashboard_state.get("cctv_stream_header_sample"),
            },
            ensure_ascii=False,
        )

        self.assertEqual(header_sample["scope"], "cctv_stream_header_sample")
        self.assertEqual(header_sample["verification_screen"], "/cctv-live")
        self.assertEqual(header_sample["stream_endpoint"], "/api/cctv/stream.mjpg")
        self.assertFalse(header_sample["gate_passed"])
        self.assertFalse(header_sample["browser_display_verified"])
        self.assertIn("X-ABC-Frame-ID", header_sample["required_headers"])
        self.assertIn("X-ABC-Latency-MS", header_sample["required_headers"])
        self.assertIn("display_fps_proxy", header_sample["latest_sample"])
        self.assertTrue(header_sample["acceptance"]["server_metrics_alone_are_not_final_acceptance"])
        self.assertEqual(header_sample["raw_json_link_visible_only_on"], "/developer")
        self.assertTrue(header_sample["privacy"]["metadata_only"])
        self.assertFalse(header_sample["privacy"]["contains_frame_pixels"])
        self.assertFalse(header_sample["privacy"]["contains_private_paths"])
        self.assertFalse(header_sample["privacy"]["contains_stream_urls"])
        self.assertEqual(live_state["stream_header_sample"]["scope"], "cctv_stream_header_sample")
        self.assertEqual(dashboard_state["cctv_stream_header_sample"]["scope"], "cctv_stream_header_sample")
        self.assertIn("스트림 헤더 샘플", cctv_html)
        self.assertIn("cctv-live-header-frame-id", cctv_html)
        self.assertIn("cctv-live-header-verdict", cctv_html)
        self.assertNotIn('href="/api/cctv/header-sample"', cctv_html)
        self.assertIn('href="/api/cctv/header-sample"', developer_html)
        self.assertNotIn("/home/jjy_laptop", raw)
        self.assertNotIn("/home/ubuntu", raw)
        self.assertNotIn('"stream_url":', raw)
        self.assertNotIn("token_hash", raw)

    def test_model_configuration_reports_selected_env_key_without_path_value(self):
        missing_model = str(Path(self.tmp.name) / "private" / "missing-yolo11.pt")

        with patch.dict(os.environ, {"ABC_YOLO11_MODEL": missing_model, "ABC_DETECTOR_MODEL_PATH": ""}, clear=False):
            status = self.get_json("/api/model/status")["detector"]
            state = self.get_json("/api/dashboard-state")
            rendered = self.html("/model")
        raw = json.dumps({"status": status, "state": state}, ensure_ascii=False)

        self.assertEqual(status["configuration"]["selected_model_path_env_key"], "ABC_YOLO11_MODEL")
        self.assertEqual(status["configuration"]["operator_config_status_ko"], "ABC_YOLO11_MODEL 설정됨")
        self.assertFalse(status["configuration"]["model_path_value_exposed"])
        self.assertEqual(state["detector"]["configuration"]["selected_model_path_env_key"], "ABC_YOLO11_MODEL")
        self.assertIn("<tr><td>선택된 env 키</td><td>ABC_YOLO11_MODEL</td><td>ABC_YOLO11_MODEL 설정됨</td></tr>", rendered)
        self.assertNotIn(missing_model, raw)
        self.assertNotIn(str(Path(missing_model).parent), raw)
        self.assertNotIn(missing_model, rendered)
        self.assertNotIn(str(Path(missing_model).parent), rendered)

    def test_yolo_assignment_status_endpoint_is_developer_only_and_blocks_completion_claim(self):
        status = self.get_json("/api/model/yolo-assignment")["yolo_assignment"]
        developer_html = self.html("/developer")
        model_html = self.html("/model")
        raw = json.dumps(status, ensure_ascii=False)
        actions = {item["key"]: item for item in status["action_items"]}

        self.assertEqual(status["scope"], "yolo_assignment_status")
        self.assertEqual(status["normal_operator_page"], "/model")
        self.assertEqual(status["raw_json_link_visible_only_on"], "/developer")
        self.assertIn("assignment", status)
        self.assertIn(
            status["detector_public_state"],
            {"not_configured", "model_missing", "dependency_missing", "real_inference_disabled", "real_inference_active"},
        )
        self.assertTrue(status["fallback_detector_active"])
        self.assertFalse(status["camera_gate_passed"])
        self.assertFalse(status["real_inference_claim_allowed"])
        self.assertFalse(status["completion_claim_allowed"])
        self.assertTrue(actions["keep_camera_gate_honest"]["done"])
        self.assertTrue(actions["keep_fallback_pipeline"]["done"])
        self.assertTrue(actions["avoid_completion_claim"]["done"])
        background_checks = {item["key"]: item for item in status["background_processor_next_checks"]}
        self.assertEqual(
            set(background_checks),
            {"model_path_state", "model_file_state", "fallback_event_path", "camera_quality_gate"},
        )
        self.assertEqual(background_checks["fallback_event_path"]["state_ko"], "활성")
        self.assertEqual(background_checks["camera_quality_gate"]["state_ko"], "미통과")
        self.assertIn("유료 GPU/대형 다운로드 없이 fallback 이벤트 경로를 유지", status["operator_summary_ko"])
        self.assertIn('href="/api/model/yolo-assignment"', developer_html)
        self.assertNotIn('href="/api/model/yolo-assignment"', model_html)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("ABC_DETECTOR_MODEL_PATH=", raw)

    def test_yolo_assignment_consistency_blocks_stale_real_inference_claims(self):
        with tempfile.TemporaryDirectory() as tmp:
            assignment_path = Path(tmp) / "yolo_assignment.json"
            assignment_path.write_text(
                json.dumps(
                    {
                        "state": "running_with_default_yolo11n_cpu_model",
                        "action": "start_yolo_default_model_automation",
                        "default_model": {"name": "yolo11n.pt", "path": "/private/models/yolo11n.pt"},
                        "verified": {
                            "model_downloaded": True,
                            "dependencies_present_in_runtime_venv": True,
                            "cpu_smoke_inference_passed": True,
                            "live_state_real_model_inference_active": True,
                        },
                    }
                ),
                encoding="utf-8",
            )
            assignment = yolo_assignment_summary(assignment_path)

        detector = {
            "model_file_present": False,
            "real_model_inference_active": False,
            "camera_gate_passed": False,
            "dependency_status": {"all_present": False},
        }
        consistency = yolo_assignment_consistency(assignment, detector)
        raw = json.dumps({"assignment": assignment, "consistency": consistency}, ensure_ascii=False)

        self.assertEqual(assignment["verified_flags"]["live_state_real_model_inference_active"], True)
        self.assertEqual(assignment["default_model_name"], "yolo11n.pt")
        self.assertFalse(consistency["consistent_with_current_detector"])
        self.assertIn("assignment_claims_real_inference_but_detector_inactive", consistency["mismatch_reasons"])
        self.assertFalse(consistency["completion_claim_allowed"])
        self.assertIn("현재 detector 상태", consistency["operator_action_ko"])
        self.assertNotIn("/private/models", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)

    def test_yolo_assignment_next_step_is_visible_on_model_and_dashboard_state(self):
        status = self.get_json("/api/model/yolo-assignment")["yolo_assignment"]
        state = self.get_json("/api/dashboard-state")
        model_html = self.html("/model")
        raw = json.dumps({"status": status, "state": state["yolo_assignment_status"]}, ensure_ascii=False)

        self.assertIn("pending_action_count", status)
        self.assertGreaterEqual(status["pending_action_count"], 1)
        if status["assignment_detector_consistency"]["consistent_with_current_detector"]:
            self.assertEqual(status["current_blocker_ko"], "로컬 모델 경로 설정")
            self.assertIn("ABC_DETECTOR_MODEL_PATH", status["next_operator_step_ko"])
            self.assertIn("<td>현재 차단 사유</td><td>로컬 모델 경로 설정</td>", model_html)
            self.assertIn("<td>바로 다음 조치</td><td>필요 시 ABC_DETECTOR_MODEL_PATH", model_html)
        else:
            self.assertEqual(status["current_blocker_ko"], "배정/현재 detector 상태 불일치")
            self.assertIn("현재 detector 상태", status["next_operator_step_ko"])
            self.assertIn("<td>배정/현재 detector 일치</td><td>불일치/현재 상태 우선</td>", model_html)
        self.assertIn("fallback 이벤트 경로를 유지", status["background_processor_status_ko"])
        self.assertEqual(state["yolo_assignment_status"]["current_blocker_ko"], status["current_blocker_ko"])
        self.assertEqual(state["yolo_assignment_status"]["next_operator_step_ko"], status["next_operator_step_ko"])
        self.assertEqual(
            state["yolo_assignment_status"]["background_processor_next_checks"],
            status["background_processor_next_checks"],
        )
        self.assertIn("<td>배정/현재 detector 일치</td>", model_html)
        self.assertIn("배경 프로세서 역할", model_html)
        self.assertIn("배경 프로세서 다음 확인", model_html)
        self.assertIn("<td>모델 경로 상태</td><td>미설정</td>", model_html)
        self.assertIn("<td>fallback 이벤트 경로</td><td>활성</td>", model_html)
        self.assertIn("<td>카메라 품질 게이트</td><td>미통과</td>", model_html)
        self.assertNotIn('href="/api/model/yolo-assignment"', model_html)
        self.assertNotIn("/home/jjy_laptop", raw)
        self.assertNotIn("/home/ubuntu", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)

    def test_yolo_background_monitor_status_is_visible_without_raw_link_on_model(self):
        monitor = self.get_json("/api/model/background-monitor")["monitor"]
        state = self.get_json("/api/dashboard-state")
        model_html = self.html("/model")
        developer_html = self.html("/developer")
        raw = json.dumps({"monitor": monitor, "state": state["yolo_background_monitor_status"]}, ensure_ascii=False)
        checks = {item["key"]: item for item in monitor["checks"]}

        self.assertEqual(monitor["scope"], "yolo_background_monitor_status")
        self.assertEqual(monitor["normal_operator_page"], "/model")
        self.assertEqual(monitor["raw_json_link_visible_only_on"], "/developer")
        self.assertTrue(monitor["fallback_detector_active"])
        self.assertFalse(monitor["real_model_inference_active"])
        self.assertFalse(monitor["camera_gate_passed"])
        self.assertFalse(monitor["completion_claim_allowed"])
        self.assertEqual(
            set(checks),
            {"watch_model_config", "watch_model_file", "watch_fallback_events", "watch_camera_headers", "block_completion_claim"},
        )
        self.assertEqual(checks["watch_fallback_events"]["state_ko"], "활성")
        self.assertEqual(checks["block_completion_claim"]["state_ko"], "차단 중")
        self.assertIn("camera_sample", monitor)
        self.assertFalse(monitor["camera_sample"]["browser_display_verified"])
        self.assertEqual(state["yolo_background_monitor_status"]["scope"], monitor["scope"])
        self.assertEqual(state["yolo_background_monitor_status"]["next_check"], monitor["next_check"])
        self.assertIn("배경 프로세서 YOLO 모니터", model_html)
        self.assertIn("<td>fallback 이벤트 감시</td><td>활성</td>", model_html)
        self.assertIn("<td>완료 주장 차단</td><td>차단 중</td>", model_html)
        self.assertIn("브라우저 표시 검증", model_html)
        self.assertIn('href="/api/model/background-monitor"', developer_html)
        self.assertNotIn('href="/api/model/background-monitor"', model_html)
        self.assertNotIn("/home/jjy_laptop", raw)
        self.assertNotIn("/home/ubuntu", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)

    def test_yolo_background_work_packet_guides_fallback_without_raw_link_on_model(self):
        packet = self.get_json("/api/model/background-work-packet")["packet"]
        state = self.get_json("/api/dashboard-state")
        model_html = self.html("/model")
        developer_html = self.html("/developer")
        raw = json.dumps({"packet": packet, "state": state["yolo_background_work_packet"]}, ensure_ascii=False)
        steps = {item["key"]: item for item in packet["command_steps"]}

        self.assertEqual(packet["scope"], "yolo_background_work_packet")
        self.assertEqual(packet["normal_operator_page"], "/model")
        self.assertEqual(packet["raw_json_link_visible_only_on"], "/developer")
        self.assertTrue(packet["fallback_detector_active"])
        self.assertFalse(packet["real_model_inference_active"])
        self.assertFalse(packet["camera_gate_passed"])
        self.assertFalse(packet["completion_claim_allowed"])
        self.assertTrue(packet["ready_for_metadata_dry_run"])
        self.assertTrue(packet["ready_for_metadata_event_write"])
        self.assertEqual(
            set(steps),
            {"fallback_dry_run", "fallback_write_event", "operator_event_queue", "camera_gate_keep_open"},
        )
        self.assertEqual(steps["fallback_dry_run"]["route"], "/api/detect-metadata?dry_run=1")
        self.assertEqual(steps["fallback_write_event"]["route"], "/api/detect-metadata")
        self.assertEqual(steps["operator_event_queue"]["route"], "/events?unresolved_only=1")
        self.assertEqual(steps["camera_gate_keep_open"]["route"], "/cctv-live")
        self.assertEqual(packet["dry_run_payload_shape"]["metadata"]["bbox"]["y"], 0.65)
        self.assertEqual(state["yolo_background_work_packet"]["scope"], packet["scope"])
        self.assertEqual(state["yolo_background_work_packet"]["command_steps"], packet["command_steps"])
        self.assertIn("배경 프로세서 다음 실행 패킷", model_html)
        self.assertIn("<td>fallback dry-run</td><td>POST</td><td><code>/api/detect-metadata?dry_run=1</code></td>", model_html)
        self.assertIn("<td>미처리 이벤트 확인</td><td>GET</td><td><code>/events?unresolved_only=1</code></td>", model_html)
        self.assertIn('href="/api/model/background-work-packet"', developer_html)
        self.assertNotIn('href="/api/model/background-work-packet"', model_html)
        self.assertNotIn("/home/jjy_laptop", raw)
        self.assertNotIn("/home/ubuntu", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("ABC_DETECTOR_MODEL_PATH=", raw)

    def test_model_event_pipeline_endpoint_and_developer_link_are_advanced_only(self):
        pipeline = self.get_json("/api/model/event-pipeline")["pipeline"]
        model_html = self.html("/model")
        developer_html = self.html("/developer")
        raw = json.dumps(pipeline, ensure_ascii=False)

        self.assertEqual(pipeline["scope"], "model_event_pipeline")
        self.assertTrue(pipeline["pipeline_active"])
        self.assertEqual(pipeline["event_generation_endpoint"], "/api/detect-metadata")
        self.assertEqual(pipeline["input_contract"]["accepted_input"], "metadata_json_only")
        self.assertFalse(pipeline["input_contract"]["frame_pixels_required"])
        self.assertFalse(pipeline["input_contract"]["frame_paths_allowed"])
        self.assertTrue(pipeline["fallback_detector_active"])
        self.assertFalse(pipeline["real_model_inference_active"])
        self.assertTrue(pipeline["event_details_contract"]["records_detector_mode"])
        self.assertTrue(pipeline["event_details_contract"]["records_backend_type"])
        self.assertTrue(pipeline["event_details_contract"]["records_fallback_active"])
        self.assertFalse(pipeline["event_details_contract"]["model_absolute_path_exposed"])
        self.assertFalse(pipeline["camera_gate_dependency"]["gate_passed"])
        self.assertTrue(pipeline["camera_gate_dependency"]["required_before_claiming_camera_or_yolo_complete"])
        self.assertIn("display_fps", pipeline["camera_gate_dependency"]["required_metrics"])
        self.assertEqual(pipeline["event_policy"]["event_status_default"], "new")
        self.assertTrue(pipeline["event_policy"]["roi_filter_enabled_when_camera_settings_roi_exists"])
        self.assertEqual(pipeline["privacy"]["raw_json_link_visible_only_on"], "/developer")
        self.assertNotIn('href="/api/model/event-pipeline"', model_html)
        self.assertIn('href="/api/model/event-pipeline"', developer_html)
        self.assertNotIn("/home/jjy_laptop", raw)
        self.assertNotIn("/home/ubuntu", raw)
        self.assertNotIn("token_hash", raw)

    def test_model_operator_timeline_is_visible_but_raw_link_is_developer_only(self):
        timeline = self.get_json("/api/model/operator-timeline")["timeline"]
        model_html = self.html("/model")
        dashboard_html = self.html("/dashboard")
        developer_html = self.html("/developer")
        raw = json.dumps(timeline, ensure_ascii=False)
        items = {item["key"]: item for item in timeline["items"]}

        self.assertEqual(timeline["scope"], "model_operator_timeline")
        self.assertEqual(timeline["normal_operator_page"], "/model")
        self.assertEqual(timeline["raw_json_link_visible_only_on"], "/developer")
        self.assertFalse(timeline["completion_claim_allowed"])
        self.assertIn("fallback부터 모델 파일", timeline["operator_summary_ko"])
        self.assertEqual(items["keep_fallback_pipeline"]["state_ko"], "완료")
        self.assertEqual(items["configure_model_path"]["state_ko"], "현재 조치")
        self.assertEqual(items["verify_camera_quality_gate"]["state_ko"], "대기")
        self.assertFalse(timeline["privacy"]["contains_model_absolute_path"])
        self.assertFalse(timeline["privacy"]["contains_private_paths"])
        self.assertFalse(timeline["privacy"]["contains_secret_values"])
        self.assertFalse(timeline["privacy"]["contains_frame_pixels"])

        self.assertIn("YOLO 운영 타임라인", model_html)
        self.assertIn("<th>순서</th><th>단계</th><th>상태</th><th>운영자 조치</th><th>화면</th>", model_html)
        self.assertIn("<td>fallback 이벤트 경로 유지</td><td>완료</td>", model_html)
        self.assertIn("<td>YOLO 모델 경로 설정</td><td>현재 조치</td>", model_html)
        self.assertNotIn('href="/api/model/operator-timeline"', model_html)
        self.assertNotIn('href="/api/model/operator-timeline"', dashboard_html)
        self.assertIn('href="/api/model/operator-timeline"', developer_html)
        self.assertNotIn("/home/jjy_laptop", raw)
        self.assertNotIn("/home/ubuntu", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)

    def test_model_dependency_status_endpoint_and_developer_link_are_advanced_only(self):
        dependency = self.get_json("/api/model/dependency-status")["dependency_status"]
        model_html = self.html("/model")
        dashboard_html = self.html("/dashboard")
        developer_html = self.html("/developer")
        raw = json.dumps(dependency, ensure_ascii=False)

        self.assertEqual(dependency["scope"], "model_dependency_status")
        self.assertEqual(dependency["backend"], "python_optional_cpu")
        self.assertIsInstance(dependency["packages"], list)
        self.assertIn("fallback_detector_active", dependency)
        self.assertIn("real_model_inference_active", dependency)
        self.assertIn("operator_state_ko", dependency)
        self.assertIn("next_step_ko", dependency)
        self.assertEqual(dependency["raw_json_link_visible_only_on"], "/developer")
        self.assertEqual(dependency["normal_operator_page"], "/model")
        self.assertFalse(dependency["privacy"]["contains_model_absolute_path"])
        self.assertFalse(dependency["privacy"]["contains_private_paths"])
        self.assertFalse(dependency["privacy"]["contains_secret_values"])
        self.assertFalse(dependency["privacy"]["contains_frame_pixels"])
        self.assertNotIn('href="/api/model/dependency-status"', model_html)
        self.assertNotIn('href="/api/model/dependency-status"', dashboard_html)
        self.assertIn('href="/api/model/dependency-status"', developer_html)
        self.assertNotIn("/home/jjy_laptop", raw)
        self.assertNotIn("/home/ubuntu", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)

    def test_model_readiness_matrix_endpoint_summarizes_yolo_gates_for_developer_only(self):
        matrix = self.get_json("/api/model/readiness-matrix")["matrix"]
        model_html = self.html("/model")
        dashboard_html = self.html("/dashboard")
        developer_html = self.html("/developer")
        raw = json.dumps(matrix, ensure_ascii=False)
        rows = {row["key"]: row for row in matrix["rows"]}

        self.assertEqual(matrix["scope"], "model_readiness_matrix")
        self.assertEqual(matrix["normal_operator_page"], "/model")
        self.assertEqual(matrix["raw_json_link_visible_only_on"], "/developer")
        self.assertFalse(matrix["completion_claim_allowed"])
        self.assertIn("완료로 주장하지 않습니다", matrix["operator_summary_ko"])
        self.assertEqual(set(rows), {"model_path", "model_file", "dependency", "fallback_event_pipeline", "real_inference", "camera_quality_gate"})
        self.assertEqual(rows["model_path"]["state_ko"], "미설정")
        self.assertEqual(rows["fallback_event_pipeline"]["state_ko"], "활성")
        self.assertEqual(rows["real_inference"]["state_ko"], "비활성")
        self.assertEqual(rows["camera_quality_gate"]["state_ko"], "미통과")
        self.assertFalse(matrix["privacy"]["contains_model_absolute_path"])
        self.assertFalse(matrix["privacy"]["contains_private_paths"])
        self.assertFalse(matrix["privacy"]["contains_secret_values"])
        self.assertFalse(matrix["privacy"]["contains_frame_pixels"])
        self.assertNotIn('href="/api/model/readiness-matrix"', model_html)
        self.assertNotIn('href="/api/model/readiness-matrix"', dashboard_html)
        self.assertIn('href="/api/model/readiness-matrix"', developer_html)
        self.assertNotIn("/home/jjy_laptop", raw)
        self.assertNotIn("/home/ubuntu", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)

    def test_model_fallback_smoke_is_dry_run_and_developer_only_raw_link(self):
        before = self.get_json("/api/summary")["event_count"]
        smoke = self.get_json("/api/model/fallback-smoke")["smoke"]
        after = self.get_json("/api/summary")["event_count"]
        state = self.get_json("/api/dashboard-state")
        model_html = self.html("/model")
        developer_html = self.html("/developer")
        dashboard_html = self.html("/dashboard")
        raw = json.dumps(smoke, ensure_ascii=False)

        self.assertEqual(smoke["scope"], "model_fallback_smoke")
        self.assertEqual(smoke["mode"], "dry_run_no_db_write")
        self.assertFalse(smoke["event_created"])
        self.assertTrue(smoke["would_create_event"])
        self.assertEqual(before, after)
        self.assertEqual(smoke["event_generation_endpoint"], "/api/detect-metadata")
        self.assertEqual(smoke["detection"]["label"], "road_obstacle")
        self.assertEqual(smoke["policy"]["status"], "emit")
        self.assertTrue(smoke["detector"]["fallback_detector_active"])
        self.assertFalse(smoke["detector"]["real_model_inference_active"])
        self.assertEqual(smoke["operator_verdict"]["label_ko"], "fallback 이벤트 경로")
        self.assertEqual(smoke["operator_verdict"]["state_ko"], "동작 가능")
        self.assertFalse(smoke["operator_verdict"]["db_write"])
        self.assertEqual(smoke["sample_contract"]["endpoint"], "/api/detect-metadata")
        self.assertEqual(smoke["sample_contract"]["method"], "POST")
        self.assertEqual(smoke["sample_contract"]["required_fields"], ["camera_id", "metadata"])
        self.assertEqual(smoke["sample_contract"]["normal_operator_page"], "/model")
        self.assertEqual(smoke["sample_contract"]["raw_json_link_visible_only_on"], "/developer")
        self.assertTrue(smoke["sample_contract"]["privacy"]["metadata_only"])
        sample_fields = {field["field"]: field for field in smoke["sample_contract"]["sample_metadata_fields"]}
        self.assertIn("metadata.motion_score", sample_fields)
        self.assertIn("metadata.obstruction_score", sample_fields)
        self.assertIn("metadata.camera_available", sample_fields)
        self.assertIn("metadata.bbox", sample_fields)
        self.assertEqual(state["model_fallback_smoke"]["operator_verdict"], smoke["operator_verdict"])
        self.assertEqual(smoke["raw_json_link_visible_only_on"], "/developer")
        self.assertEqual(smoke["normal_operator_page"], "/model")
        self.assertEqual(smoke["operator_status_ko"], "fallback dry-run 통과")
        self.assertIn("fallback dry-run smoke", model_html)
        self.assertIn("fallback metadata 입력 예시", model_html)
        self.assertIn("<code>metadata.motion_score</code>", model_html)
        self.assertIn("<code>metadata.obstruction_score</code>", model_html)
        self.assertIn("ROI 안쪽 도로 영역인지 판단하는 정규화 좌표입니다.", model_html)
        self.assertIn("운영자 dry-run 판정", model_html)
        self.assertIn("sample metadata가 detector와 ROI/중복 정책을 통과했습니다.", model_html)
        self.assertIn("DB 행을 만들지 않고 metadata→policy→event 후보 경로를 점검", model_html)
        self.assertNotIn('href="/api/model/fallback-smoke"', model_html)
        self.assertNotIn('href="/api/model/fallback-smoke"', dashboard_html)
        self.assertIn('href="/api/model/fallback-smoke"', developer_html)
        self.assertNotIn("/home/jjy_laptop", raw)
        self.assertNotIn("/home/ubuntu", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)

    def test_model_operator_gate_endpoint_and_developer_link_are_advanced_only(self):
        gate = self.get_json("/api/model/operator-gate")["gate"]
        model_html = self.html("/model")
        developer_html = self.html("/developer")
        dashboard_html = self.html("/dashboard")
        raw = json.dumps(gate, ensure_ascii=False)
        checks = {check["key"]: check for check in gate["checks"]}

        self.assertEqual(gate["scope"], "model_operator_gate")
        self.assertEqual(gate["event_generation_endpoint"], "/api/detect-metadata")
        self.assertTrue(gate["event_pipeline_active"])
        self.assertTrue(gate["fallback_event_generation_active"])
        self.assertFalse(gate["real_inference_active"])
        self.assertFalse(gate["real_inference_claim_allowed"])
        self.assertFalse(gate["camera_gate_passed"])
        self.assertIn("display_fps", gate["camera_gate_required_metrics"])
        self.assertEqual(gate["completion_claim_ko"], "fallback 이벤트 생성은 가능하지만 실제 YOLO/카메라 게이트 완료로 주장하지 않습니다.")
        self.assertEqual(gate["raw_json_link_visible_only_on"], "/developer")
        self.assertEqual(gate["normal_operator_page"], "/model")
        self.assertEqual(checks["fallback_event_generation"]["state_ko"], "활성")
        self.assertEqual(checks["real_inference_active"]["state_ko"], "비활성")
        self.assertEqual(checks["camera_quality_gate"]["state_ko"], "미통과")

        self.assertIn("모델 운영 게이트 요약", model_html)
        self.assertNotIn('href="/api/model/operator-gate"', model_html)
        self.assertNotIn('href="/api/model/operator-gate"', dashboard_html)
        self.assertIn('href="/api/model/operator-gate"', developer_html)
        self.assertNotIn("/home/jjy_laptop", raw)
        self.assertNotIn("/home/ubuntu", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)

    def test_model_completion_claim_check_blocks_premature_yolo_completion_claim(self):
        claim_check = self.get_json("/api/model/completion-claim-check")["claim_check"]
        state = self.get_json("/api/dashboard-state")
        public_status = self.get_json("/api/status")
        model_html = self.html("/model")
        developer_html = self.html("/developer")
        dashboard_html = self.html("/dashboard")
        raw = json.dumps({"claim_check": claim_check, "state": state["model_completion_claim_check"]}, ensure_ascii=False)
        evidence = {item["key"]: item for item in claim_check["required_evidence"]}

        self.assertEqual(claim_check["scope"], "model_completion_claim_check")
        self.assertFalse(claim_check["claim_allowed"])
        self.assertEqual(claim_check["claim_state_ko"], "완료 주장 불가")
        self.assertTrue(claim_check["fallback_event_generation_active"])
        self.assertFalse(claim_check["real_model_inference_active"])
        self.assertFalse(claim_check["camera_gate_passed"])
        self.assertEqual(claim_check["blocking_count"], 2)
        self.assertEqual(claim_check["blocking_keys"], ["real_model_inference_active", "camera_quality_gate_passed"])
        self.assertEqual(claim_check["raw_json_link_visible_only_on"], "/developer")
        self.assertEqual(claim_check["normal_operator_page"], "/model")
        self.assertEqual(claim_check["camera_verification_page"], "/cctv-live")
        self.assertIn("실제 YOLO/카메라 게이트 완료로 보고하지 않습니다.", claim_check["operator_message_ko"])
        self.assertIn("metadata fallback 이벤트 생성 경로가 활성입니다.", claim_check["claim_boundary"]["allowed_claims_ko"])
        self.assertIn("실제 YOLO 추론 완료", claim_check["claim_boundary"]["forbidden_claims_ko"])
        self.assertIn("카메라 품질 게이트 통과", claim_check["claim_boundary"]["forbidden_claims_ko"])
        self.assertIn("fallback 진행 상태만 말합니다", claim_check["claim_boundary"]["operator_boundary_ko"])
        self.assertEqual(evidence["real_model_inference_active"]["route"], "/model")
        self.assertEqual(evidence["camera_quality_gate_passed"]["route"], "/cctv-live")
        self.assertFalse(state["model_completion_claim_check"]["claim_allowed"])
        self.assertEqual(state["model_completion_claim_check"]["blocking_keys"], claim_check["blocking_keys"])
        self.assertEqual(public_status["model_completion_claim_check"]["blocking_keys"], claim_check["blocking_keys"])

        self.assertIn("YOLO 완료 주장 판정", model_html)
        self.assertIn("<td>완료 주장</td><td>완료 주장 불가</td>", model_html)
        self.assertIn("완료 주장 차단 항목", model_html)
        self.assertIn("<code>real_model_inference_active</code>", model_html)
        self.assertIn("<code>camera_quality_gate_passed</code>", model_html)
        self.assertIn("현재 말할 수 있는 것", model_html)
        self.assertIn("아직 말하면 안 되는 것", model_html)
        self.assertIn("실제 YOLO 추론 완료", model_html)
        self.assertNotIn('href="/api/model/completion-claim-check"', model_html)
        self.assertNotIn('href="/api/model/completion-claim-check"', dashboard_html)
        self.assertIn('href="/api/model/completion-claim-check"', developer_html)
        self.assertNotIn("/home/jjy_laptop", raw)
        self.assertNotIn("/home/ubuntu", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)

    def test_model_verification_evidence_snapshot_is_visible_without_raw_operator_link(self):
        evidence = self.get_json("/api/model/verification-evidence")["evidence"]
        state = self.get_json("/api/dashboard-state")
        model_html = self.html("/model")
        developer_html = self.html("/developer")
        dashboard_html = self.html("/dashboard")
        raw = json.dumps({"evidence": evidence, "state": state["model_verification_evidence"]}, ensure_ascii=False)
        rows = {item["key"]: item for item in evidence["required_evidence"]}

        self.assertEqual(evidence["scope"], "model_verification_evidence")
        self.assertEqual(evidence["normal_operator_page"], "/model")
        self.assertEqual(evidence["camera_verification_page"], "/cctv-live")
        self.assertEqual(evidence["raw_json_link_visible_only_on"], "/developer")
        self.assertFalse(evidence["claim_allowed"])
        self.assertEqual(evidence["claim_state_ko"], "완료 주장 불가")
        self.assertGreaterEqual(evidence["blocking_count"], 1)
        self.assertEqual(set(rows), {"model_path_configured", "model_file_present", "cpu_dependencies_ready", "real_model_inference_active", "camera_quality_gate_passed"})
        self.assertEqual(rows["camera_quality_gate_passed"]["evidence_page"], "/cctv-live")
        self.assertFalse(rows["real_model_inference_active"]["ok"])
        self.assertFalse(rows["camera_quality_gate_passed"]["ok"])
        self.assertEqual(state["model_verification_evidence"]["scope"], "model_verification_evidence")

        self.assertIn("YOLO 검증 증거 스냅샷", model_html)
        self.assertIn("<th>키</th><th>증거</th><th>현재 판정</th><th>다음 조치</th><th>확인 화면</th>", model_html)
        self.assertIn("<code>real_model_inference_active</code>", model_html)
        self.assertIn("<code>camera_quality_gate_passed</code>", model_html)
        self.assertNotIn('href="/api/model/verification-evidence"', model_html)
        self.assertNotIn('href="/api/model/verification-evidence"', dashboard_html)
        self.assertIn('href="/api/model/verification-evidence"', developer_html)
        self.assertNotIn("/home/jjy_laptop", raw)
        self.assertNotIn("/home/ubuntu", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)

    def test_model_camera_gate_requirements_are_visible_without_raw_operator_link(self):
        requirements = self.get_json("/api/model/camera-gate-requirements")["requirements"]
        state = self.get_json("/api/dashboard-state")
        model_html = self.html("/model")
        developer_html = self.html("/developer")
        dashboard_html = self.html("/dashboard")
        raw = json.dumps(requirements, ensure_ascii=False)
        rows = {row["key"]: row for row in requirements["rows"]}

        self.assertEqual(requirements["scope"], "model_camera_gate_requirements")
        self.assertFalse(requirements["gate_passed"])
        self.assertFalse(requirements["browser_display_verified"])
        self.assertEqual(requirements["raw_json_link_visible_only_on"], "/developer")
        self.assertEqual(requirements["normal_operator_pages"], ["/model", "/cctv-live"])
        self.assertEqual(set(rows), {"display_fps", "frame_id_monotonic", "duplicate_count", "max_latency_ms"})
        self.assertEqual(rows["display_fps"]["verification_route"], "/cctv-live")
        self.assertIn("카메라 게이트는 /cctv-live 사용자 화면", requirements["operator_summary_ko"])
        self.assertEqual(state["model_camera_gate_requirements"]["scope"], "model_camera_gate_requirements")

        self.assertIn("카메라 게이트 요구사항", model_html)
        self.assertIn("<code>display_fps</code>", model_html)
        self.assertIn("브라우저 표시 FPS", model_html)
        self.assertIn('href="/cctv-live"', model_html)
        self.assertNotIn('href="/api/model/camera-gate-requirements"', model_html)
        self.assertNotIn('href="/api/model/camera-gate-requirements"', dashboard_html)
        self.assertIn('href="/api/model/camera-gate-requirements"', developer_html)
        self.assertNotIn("/home/jjy_laptop", raw)
        self.assertNotIn("/home/ubuntu", raw)
        self.assertNotIn("token_hash", raw)

    def test_dashboard_state_exposes_model_operator_gate_without_completion_claim(self):
        state = self.get_json("/api/dashboard-state")
        detector = state["detector"]
        raw = json.dumps(detector, ensure_ascii=False)

        self.assertTrue(detector["event_pipeline_ready"])
        self.assertTrue(detector["fallback_event_generation_active"])
        self.assertEqual(detector["event_generation_endpoint"], "/api/detect-metadata")
        self.assertFalse(detector["real_inference_claim_allowed"])
        self.assertFalse(detector["camera_gate_passed"])
        self.assertFalse(detector["model_operator_gate"]["camera_quality_gate_passed"])
        self.assertIn("duplicate_count", detector["model_operator_gate"]["camera_quality_required_metrics"])
        self.assertIn("실제 YOLO 추론", detector["model_operator_gate"]["operator_claim_ko"])
        receipt = detector["model_safety_receipt"]
        self.assertTrue(receipt["no_paid_gpu_or_cloud_started"])
        self.assertTrue(receipt["no_large_model_download_started"])
        self.assertFalse(receipt["model_path_value_exposed"])
        self.assertTrue(receipt["fallback_kept_active"])
        self.assertFalse(receipt["completion_claim_allowed"])
        self.assertEqual(receipt["normal_operator_page"], "/model")
        checklist = {item["key"]: item for item in detector["operator_gate_checklist"]}
        self.assertFalse(checklist["model_path_configured"]["ok"])
        self.assertTrue(checklist["fallback_event_generation"]["ok"])
        self.assertFalse(checklist["real_inference_active"]["ok"])
        self.assertFalse(checklist["camera_quality_gate"]["ok"])
        self.assertEqual(checklist["camera_quality_gate"]["state_ko"], "미통과")
        self.assertNotIn("/home/jjy_laptop", raw)
        self.assertNotIn("/home/ubuntu", raw)
        self.assertNotIn("token_hash", raw)

    def test_model_operator_status_badges_are_visible_and_match_dashboard_state(self):
        model_status = self.get_json("/api/model/status")["detector"]
        state_detector = self.get_json("/api/dashboard-state")["detector"]
        model_html = self.html("/model")
        badges = {badge["key"]: badge for badge in model_status["operator_status_badges"]}
        state_badges = {badge["key"]: badge for badge in state_detector["operator_status_badges"]}
        raw = json.dumps({"model": model_status, "state": state_detector}, ensure_ascii=False)

        self.assertEqual(set(badges), {"model_config", "model_file", "fallback_pipeline", "real_yolo", "camera_gate"})
        self.assertEqual(state_badges["fallback_pipeline"]["state_ko"], badges["fallback_pipeline"]["state_ko"])
        self.assertEqual(badges["fallback_pipeline"]["state_ko"], "활성")
        self.assertEqual(badges["real_yolo"]["state_ko"], "비활성")
        self.assertEqual(badges["camera_gate"]["state_ko"], "미통과")
        self.assertEqual(badges["camera_gate"]["route"], "/cctv-live")
        self.assertIn("운영자 상태 배지", model_html)
        self.assertIn("<th>항목</th><th>현재 상태</th><th>심각도</th><th>확인 화면</th>", model_html)
        self.assertIn("<td>fallback 이벤트</td><td>활성</td><td>ok</td>", model_html)
        self.assertIn("<td>실제 YOLO</td><td>비활성</td><td>neutral</td>", model_html)
        self.assertIn("<td>카메라 게이트</td><td>미통과</td><td>warning</td>", model_html)
        self.assertIn("YOLO CPU 의존성 상세", model_html)
        self.assertIn("<th>패키지</th><th>상태</th><th>backend</th>", model_html)
        self.assertIn("<code>ultralytics</code>", model_html)
        self.assertIn("유료 GPU 생성이나 대형 모델 자동 다운로드는 하지 않습니다.", model_html)
        self.assertNotIn('href="/api/dashboard-state"', model_html)
        self.assertNotIn("/home/jjy_laptop", raw)
        self.assertNotIn("/home/ubuntu", raw)
        self.assertNotIn("token_hash", raw)

    def test_model_status_endpoint_has_top_level_operator_summary_without_paths(self):
        response = self.get_json("/api/model/status")
        detector = response["detector"]
        model_status = response["model_status"]
        raw = json.dumps(response, ensure_ascii=False)

        self.assertEqual(model_status["public_state"], detector["public_state"])
        self.assertEqual(model_status["backend_type"], detector["backend_type"])
        self.assertEqual(model_status["event_generation_endpoint"], "/api/detect-metadata")
        self.assertEqual(model_status["model_safety_receipt"], detector["model_safety_receipt"])
        self.assertTrue(detector["model_safety_receipt"]["no_paid_gpu_or_cloud_started"])
        self.assertTrue(detector["model_safety_receipt"]["no_large_model_download_started"])
        self.assertFalse(detector["model_safety_receipt"]["privacy"]["contains_model_absolute_path"])
        self.assertTrue(model_status["fallback_event_generation_active"])
        self.assertFalse(model_status["real_model_inference_active"])
        self.assertFalse(model_status["camera_gate_passed"])
        self.assertEqual(model_status["normal_operator_page"], "/model")
        self.assertEqual(model_status["raw_json_link_visible_only_on"], "/developer")
        self.assertEqual(response["operator_summary"]["next_route"], detector["operator_next_route"])
        self.assertFalse(response["operator_summary"]["completion_claim_allowed"])
        self.assertTrue(response["policy"]["do_not_create_paid_gpu_or_cloud"])
        self.assertTrue(response["policy"]["do_not_download_large_weights_automatically"])
        self.assertFalse(model_status["privacy"]["contains_model_absolute_path"])
        self.assertNotIn("/home/jjy_laptop", raw)
        self.assertNotIn("/home/ubuntu", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)

    def test_model_overlay_contract_is_visible_and_developer_raw_only(self):
        contract = self.get_json("/api/model/overlay-contract")["contract"]
        state = self.get_json("/api/dashboard-state")
        public_status = self.get_json("/api/status")
        model_html = self.html("/model")
        developer_html = self.html("/developer")
        dashboard_html = self.html("/dashboard")
        raw = json.dumps(contract, ensure_ascii=False)

        self.assertEqual(contract["scope"], "model_overlay_contract")
        self.assertEqual(contract["normal_operator_page"], "/model")
        self.assertEqual(contract["raw_json_link_visible_only_on"], "/developer")
        self.assertFalse(contract["overlay_active"])
        self.assertFalse(contract["real_model_inference_active"])
        self.assertTrue(contract["fallback_detector_active"])
        self.assertIn(contract["public_state"], {"not_configured", "model_missing", "real_inference_disabled"})
        self.assertIn("bbox_xyxy", contract["allowed_overlay_fields"])
        self.assertIn("bbox_normalized", contract["allowed_overlay_fields"])
        self.assertTrue(contract["display_policy"]["never_block_video_stream"])
        self.assertTrue(contract["display_policy"]["completion_requires_camera_gate"])
        self.assertTrue(contract["privacy"]["boxes_only"])
        self.assertFalse(contract["privacy"]["contains_frame_pixels"])
        self.assertFalse(contract["privacy"]["contains_frame_file_paths"])
        self.assertEqual(state["model_overlay_contract"]["scope"], contract["scope"])
        self.assertEqual(public_status["model_overlay_contract"]["public_state"], contract["public_state"])

        self.assertIn("YOLO 오버레이 공개 계약", model_html)
        self.assertIn("<h3>공개 가능 overlay 필드</h3>", model_html)
        self.assertIn("<h3>공개 금지 필드</h3>", model_html)
        self.assertIn("<td><code>bbox_xyxy</code></td><td>공개 가능</td>", model_html)
        self.assertIn("<td><code>frame_pixels</code></td><td>공개 금지</td>", model_html)
        self.assertNotIn('href="/api/model/overlay-contract"', model_html)
        self.assertNotIn('href="/api/model/overlay-contract"', dashboard_html)
        self.assertIn('href="/api/model/overlay-contract"', developer_html)
        self.assertNotIn("/home/jjy_laptop", raw)
        self.assertNotIn("/home/ubuntu", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)

    def test_model_event_generation_summary_tracks_fallback_events_in_dashboard_state_and_html(self):
        detected = self.post_json(
            "/api/detect-metadata",
            {
                "camera_id": "model-summary-cam",
                "metadata": {
                    "motion_score": 0.92,
                    "obstruction_score": 0.89,
                    "bbox": {"x": 0.40, "y": 0.62, "w": 0.12, "h": 0.10},
                },
            },
        )
        state = self.get_json("/api/dashboard-state")
        direct_generation = self.get_json("/api/model/event-generation")
        direct_readiness = self.get_json("/api/model/event-generation-readiness")
        direct_boundary = self.get_json("/api/model/event-write-boundary")
        generation = state["model_event_generation"]
        readiness = state["model_event_generation_readiness"]
        write_boundary = state["model_event_write_boundary"]
        dashboard_html = self.html("/dashboard")
        model_html = self.html("/model")
        developer_html = self.html("/developer")
        raw = json.dumps({"generation": generation, "readiness": readiness, "write_boundary": write_boundary}, ensure_ascii=False)

        self.assertEqual(detected["event"]["label"], "road_obstacle")
        self.assertEqual(generation["scope"], "model_event_generation_summary")
        self.assertEqual(generation["event_generation_endpoint"], "/api/detect-metadata")
        self.assertEqual(generation["recent_detector_event_count"], 1)
        self.assertEqual(generation["latest_detector_camera_id"], "model-summary-cam")
        self.assertEqual(generation["per_camera_detector_event_counts"], [{"camera_id": "model-summary-cam", "count": 1}])
        self.assertEqual(generation["fallback_detector_event_count"], 1)
        self.assertEqual(generation["real_inference_event_count"], 0)
        self.assertEqual(generation["latest_detector_event"]["event"]["id"], detected["event"]["id"])
        self.assertEqual(generation["latest_detector_event"]["backend_type"], "metadata_fallback")
        self.assertTrue(generation["latest_detector_event"]["fallback_detector_active"])
        self.assertFalse(generation["latest_detector_event"]["real_model_inference_active"])
        self.assertEqual(
            generation["latest_verified_event_ko"],
            f"이벤트 #{detected['event']['id']} · model-summary-cam · new",
        )
        self.assertEqual(generation["operator_status_ko"], "최근 metadata fallback 이벤트 생성 확인됨")
        self.assertEqual(generation["raw_json_link_visible_only_on"], "/developer")
        self.assertEqual(generation["normal_operator_page"], "/model")
        self.assertTrue(generation["privacy"]["metadata_only"])
        self.assertEqual(direct_generation["generation"]["latest_detector_event"]["event"]["id"], detected["event"]["id"])
        self.assertEqual(direct_generation["generation"]["fallback_detector_event_count"], 1)
        self.assertEqual(direct_generation["generation"]["latest_verified_event_ko"], generation["latest_verified_event_ko"])
        self.assertEqual(readiness["scope"], "model_event_generation_readiness")
        self.assertTrue(readiness["ready_for_metadata_event"])
        self.assertTrue(readiness["fallback_pipeline_active"])
        self.assertTrue(readiness["fallback_smoke_passed"])
        self.assertEqual(readiness["recent_detector_event_count"], 1)
        self.assertEqual(readiness["unresolved_detector_event_count"], 1)
        self.assertEqual(readiness["operator_status_ko"], "metadata fallback 이벤트 입력 준비됨")
        self.assertEqual(readiness["event_generation_endpoint"], "/api/detect-metadata")
        self.assertEqual(readiness["normal_operator_page"], "/model")
        self.assertEqual(readiness["raw_json_link_visible_only_on"], "/developer")
        self.assertFalse(readiness["completion_claim_allowed"])
        self.assertEqual(direct_readiness["readiness"]["recent_detector_event_count"], 1)
        self.assertTrue(direct_readiness["readiness"]["ready_for_metadata_event"])
        self.assertEqual(write_boundary["scope"], "model_event_write_boundary")
        self.assertTrue(write_boundary["write_enabled"])
        self.assertEqual(write_boundary["write_mode"], "real_event_row_when_sender_requests_write_event")
        self.assertEqual(write_boundary["db_write_table"], "events")
        self.assertTrue(write_boundary["requires_write_event_flag"])
        self.assertTrue(write_boundary["requires_camera_id"])
        self.assertTrue(write_boundary["requires_metadata_json"])
        self.assertFalse(write_boundary["requires_frame_pixels"])
        self.assertFalse(write_boundary["requires_model_file"])
        self.assertEqual(write_boundary["normal_operator_page"], "/model")
        self.assertEqual(write_boundary["raw_json_link_visible_only_on"], "/developer")
        self.assertEqual(direct_boundary["boundary"]["scope"], "model_event_write_boundary")
        self.assertTrue(direct_boundary["boundary"]["write_enabled"])
        boundary_gates = {item["key"]: item for item in write_boundary["policy_gates"]}
        self.assertEqual(
            set(boundary_gates),
            {"fallback_detector", "metadata_contract", "roi_and_cooldown", "real_yolo_claim"},
        )
        self.assertTrue(boundary_gates["fallback_detector"]["ok"])
        self.assertTrue(boundary_gates["metadata_contract"]["ok"])
        self.assertTrue(boundary_gates["roi_and_cooldown"]["ok"])
        self.assertFalse(boundary_gates["real_yolo_claim"]["ok"])
        self.assertTrue(write_boundary["privacy"]["metadata_only"])
        self.assertFalse(write_boundary["privacy"]["contains_db_rows"])
        invalid_limit = self.get_json_error("/api/model/event-generation?limit=bad", expected_status=400)
        self.assertEqual(invalid_limit["error"], "invalid_limit")

        self.assertIn("최근 fallback 이벤트 생성", model_html)
        self.assertIn("<tr><td>최근 detector 이벤트</td><td>1건</td><td>최근 metadata fallback 이벤트 생성 확인됨</td></tr>", model_html)
        self.assertIn(
            f"<tr><td>최근 검증 이벤트</td><td>이벤트 #{detected['event']['id']} · model-summary-cam · new</td><td>생성된 DB 이벤트 ID, 카메라, 처리 상태를 한 줄로 확인</td></tr>",
            model_html,
        )
        self.assertIn("<tr><td>최근 detector 카메라</td><td>model-summary-cam</td><td>model-summary-cam 1건</td></tr>", model_html)
        self.assertIn("<tr><td>fallback 생성 이벤트</td><td>1건</td><td>모델 파일 없이 metadata fallback 경로가 이벤트 DB까지 연결됨</td></tr>", model_html)
        self.assertIn("<tr><td>실제 추론 이벤트</td><td>0건</td><td>0건이면 실제 YOLO 완료로 주장하지 않음</td></tr>", model_html)
        self.assertIn("<tr><td>metadata 입력 준비</td><td>metadata fallback 이벤트 입력 준비됨</td>", model_html)
        self.assertIn("<tr><td>미해결 detector 이벤트</td><td>1건</td><td>생성된 이벤트는 이벤트/처리 workflow에서 접수 또는 해결</td></tr>", model_html)
        self.assertIn("fallback DB 쓰기 경계", model_html)
        self.assertIn("<tr><td>쓰기 모드</td><td>real_event_row_when_sender_requests_write_event</td></tr>", model_html)
        self.assertIn("<tr><td>DB 대상</td><td>events</td></tr>", model_html)
        self.assertIn("<tr><td>write_event 요청 필요</td><td>예</td></tr>", model_html)
        self.assertIn("<tr><td>프레임 픽셀 필요</td><td>아니오</td></tr>", model_html)
        self.assertIn("<tr><td>모델 파일 필요</td><td>아니오</td></tr>", model_html)
        self.assertIn("fallback 쓰기와 별개, 아직 완료 주장 불가", model_html)
        self.assertIn("fallback 이벤트 수집", dashboard_html)
        self.assertIn("fallback 이벤트 수집 상태", dashboard_html)
        self.assertIn('<div class="metric" id="overview-fallback-event-count">1 / 1</div>', dashboard_html)
        self.assertIn('<tr><td>fallback event ingestion</td><td>최근 1건 / 미해결 1건</td>', dashboard_html)
        self.assertIn('<td id="overview-fallback-readiness">metadata fallback 이벤트 입력 준비됨</td>', dashboard_html)
        self.assertIn('<td id="overview-fallback-recent-count">1건</td>', dashboard_html)
        self.assertIn('<td id="overview-fallback-latest-camera">model-summary-cam</td>', dashboard_html)
        self.assertIn('<td id="overview-fallback-unresolved-count">1건</td>', dashboard_html)
        self.assertIn("실제 YOLO 추론과 카메라 품질 게이트를 모두 통과하기 전까지 완료로 주장하지 않습니다.", dashboard_html)
        self.assertNotIn('href="/api/model/event-generation"', dashboard_html)
        self.assertNotIn('href="/api/model/event-generation-readiness"', dashboard_html)
        self.assertNotIn('href="/api/model/event-write-boundary"', dashboard_html)
        self.assertNotIn('href="/api/dashboard-state"', model_html)
        self.assertNotIn('href="/api/model/event-generation"', model_html)
        self.assertNotIn('href="/api/model/event-generation-readiness"', model_html)
        self.assertNotIn('href="/api/model/event-write-boundary"', model_html)
        self.assertIn('href="/api/model/event-generation"', developer_html)
        self.assertIn('href="/api/model/event-generation-readiness"', developer_html)
        self.assertIn('href="/api/model/event-write-boundary"', developer_html)
        self.assertNotIn("/home/jjy_laptop", raw)
        self.assertNotIn("/home/ubuntu", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)

    def test_model_metadata_input_examples_are_dry_run_and_developer_raw_only(self):
        before = self.get_json("/api/summary")
        examples = self.get_json("/api/model/metadata-input-examples")["examples"]
        after = self.get_json("/api/summary")
        model_html = self.html("/model")
        developer_html = self.html("/developer")
        raw = json.dumps(examples, ensure_ascii=False)
        by_key = {item["key"]: item for item in examples["examples"]}

        self.assertEqual(examples["scope"], "model_metadata_input_examples")
        self.assertEqual(examples["mode"], "dry_run_no_db_write")
        self.assertEqual(examples["event_generation_endpoint"], "/api/detect-metadata")
        self.assertEqual(examples["example_count"], 3)
        self.assertGreaterEqual(examples["event_candidate_count"], 1)
        self.assertTrue(by_key["road_obstacle_candidate"]["would_create_event"])
        self.assertFalse(by_key["low_risk_motion"]["would_create_event"])
        self.assertEqual(by_key["camera_unavailable"]["detection"]["label"], "camera_unavailable")
        self.assertFalse(examples["privacy"]["db_write_performed"])
        self.assertEqual(before["event_count"], after["event_count"])
        self.assertEqual(examples["normal_operator_page"], "/model")
        self.assertEqual(examples["raw_json_link_visible_only_on"], "/developer")

        self.assertIn("metadata dry-run 판정 예시", model_html)
        self.assertIn("<th>예시</th><th>판정</th><th>결과</th><th>탐지 라벨</th><th>정책</th><th>운영 의미</th>", model_html)
        self.assertIn("도로 장애물 후보", model_html)
        self.assertIn("낮은 위험 움직임", model_html)
        self.assertIn("카메라 연결 불가", model_html)
        self.assertNotIn('href="/api/model/metadata-input-examples"', model_html)
        self.assertIn('href="/api/model/metadata-input-examples"', developer_html)
        self.assertNotIn("/home/jjy_laptop", raw)
        self.assertNotIn("/home/ubuntu", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)

    def test_model_event_candidate_preview_is_dry_run_and_visible_without_raw_operator_link(self):
        before = self.get_json("/api/summary")
        preview = self.get_json("/api/model/event-candidate-preview")["preview"]
        after = self.get_json("/api/summary")
        state = self.get_json("/api/dashboard-state")
        public_status = self.get_json("/api/status")
        model_html = self.html("/model")
        developer_html = self.html("/developer")
        raw = json.dumps(preview, ensure_ascii=False)
        rows_by_key = {item["key"]: item for item in preview["rows"]}

        self.assertEqual(preview["scope"], "model_event_candidate_preview")
        self.assertEqual(preview["mode"], "dry_run_no_db_write")
        self.assertEqual(preview["event_generation_endpoint"], "/api/detect-metadata")
        self.assertEqual(preview["normal_operator_page"], "/model")
        self.assertEqual(preview["raw_json_link_visible_only_on"], "/developer")
        self.assertFalse(preview["privacy"]["db_write_performed"])
        self.assertEqual(before["event_count"], after["event_count"])
        self.assertGreaterEqual(preview["candidate_count"], 1)
        self.assertIn("road_roi_obstacle", rows_by_key)
        self.assertIn("off_road_obstacle", rows_by_key)
        self.assertIn("camera_unavailable", rows_by_key)
        self.assertEqual(rows_by_key["road_roi_obstacle"]["detected_label"], "road_obstacle")
        self.assertIn(rows_by_key["road_roi_obstacle"]["policy_status"], {"emit", "deduped_cooldown", "filtered_outside_roi"})
        self.assertEqual(state["model_event_candidate_preview"]["scope"], preview["scope"])
        self.assertEqual(public_status["model_event_candidate_preview"]["candidate_count"], preview["candidate_count"])

        self.assertIn("fallback 이벤트 후보 미리보기", model_html)
        self.assertIn("<th>후보</th><th>판정</th><th>결과</th><th>정책</th><th>ROI</th><th>운영 의미</th>", model_html)
        self.assertIn("도로 ROI 안 장애물", model_html)
        self.assertIn("도로 ROI 밖 후보", model_html)
        self.assertIn("카메라 연결 불가", model_html)
        self.assertNotIn('href="/api/model/event-candidate-preview"', model_html)
        self.assertIn('href="/api/model/event-candidate-preview"', developer_html)
        self.assertNotIn("/home/jjy_laptop", raw)
        self.assertNotIn("/home/ubuntu", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)

    def test_model_camera_fallback_readiness_is_per_camera_dry_run_and_visible(self):
        before = self.get_json("/api/summary")
        readiness = self.get_json("/api/model/camera-fallback-readiness")["readiness"]
        after = self.get_json("/api/summary")
        state = self.get_json("/api/dashboard-state")
        public_status = self.get_json("/api/status")
        model_html = self.html("/model")
        developer_html = self.html("/developer")
        raw = json.dumps(readiness, ensure_ascii=False)
        rows_by_camera = {row["camera_id"]: row for row in readiness["rows"]}

        self.assertEqual(readiness["scope"], "model_camera_fallback_readiness")
        self.assertEqual(readiness["mode"], "dry_run_no_db_write")
        self.assertEqual(readiness["event_generation_endpoint"], "/api/detect-metadata")
        self.assertEqual(readiness["normal_operator_page"], "/model")
        self.assertEqual(readiness["raw_json_link_visible_only_on"], "/developer")
        self.assertFalse(readiness["privacy"]["db_write_performed"])
        self.assertTrue(readiness["privacy"]["metadata_only"])
        self.assertEqual(before["event_count"], after["event_count"])
        self.assertGreaterEqual(readiness["camera_count"], 1)
        self.assertIn("laptop-cam-1", rows_by_camera)
        self.assertIn(rows_by_camera["laptop-cam-1"]["policy_status"], {"emit", "deduped_cooldown", "filtered_outside_roi"})
        self.assertIn("blocking_reasons", rows_by_camera["laptop-cam-1"])
        self.assertEqual(state["model_camera_fallback_readiness"]["scope"], readiness["scope"])
        self.assertEqual(public_status["model_camera_fallback_readiness"]["ready_camera_count"], readiness["ready_camera_count"])

        self.assertIn("카메라별 fallback 준비 상태", model_html)
        self.assertIn("<th>카메라</th><th>상태</th><th>fallback</th><th>정책</th><th>ROI</th><th>차단 사유</th><th>다음 조치</th>", model_html)
        self.assertIn("laptop-cam-1", model_html)
        self.assertNotIn('href="/api/model/camera-fallback-readiness"', model_html)
        self.assertIn('href="/api/model/camera-fallback-readiness"', developer_html)
        self.assertNotIn("/home/jjy_laptop", raw)
        self.assertNotIn("/home/ubuntu", raw)
        self.assertNotIn('"stream_url"', raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)

    def test_model_event_action_queue_tracks_unresolved_detector_events(self):
        detected = self.post_json(
            "/api/detect-metadata",
            {
                "camera_id": "model-action-cam",
                "metadata": {
                    "motion_score": 0.93,
                    "obstruction_score": 0.91,
                    "bbox": {"x": 0.42, "y": 0.61, "w": 0.10, "h": 0.09},
                },
            },
        )
        queue = self.get_json("/api/model/event-action-queue")["queue"]
        state = self.get_json("/api/dashboard-state")
        model_html = self.html("/model")
        developer_html = self.html("/developer")
        raw = json.dumps(queue, ensure_ascii=False)

        self.assertEqual(queue["scope"], "model_event_action_queue")
        self.assertEqual(queue["queue_count"], 1)
        self.assertEqual(queue["status_counts"]["new"], 1)
        self.assertEqual(queue["items"][0]["event"]["id"], detected["event"]["id"])
        self.assertEqual(queue["items"][0]["priority"]["level"], "urgent")
        self.assertEqual(queue["items"][0]["priority"]["score"], 100)
        self.assertEqual(queue["items"][0]["priority"]["label_ko"], "즉시 확인")
        self.assertEqual(queue["items"][0]["priority"]["next_step_ko"], "운영자가 먼저 열어 현장 확인 후 접수하세요.")
        self.assertEqual(queue["items"][0]["next_action"], "acknowledge")
        self.assertEqual(queue["items"][0]["next_action_ko"], "현장 확인 후 접수")
        self.assertEqual(queue["items"][0]["action_endpoint"], "/api/events/status")
        self.assertEqual(queue["items"][0]["events_page"], "/events?status=new")
        self.assertTrue(queue["items"][0]["fallback_detector_active"])
        self.assertFalse(queue["items"][0]["real_model_inference_active"])
        self.assertEqual(queue["normal_operator_page"], "/events")
        self.assertEqual(queue["raw_json_link_visible_only_on"], "/developer")
        self.assertEqual(state["model_event_action_queue"]["queue_count"], 1)

        self.assertIn("detector 이벤트 처리 큐", model_html)
        self.assertIn("<th>이벤트</th><th>상태</th><th>우선순위</th><th>다음 조치</th><th>화면</th>", model_html)
        self.assertIn("<td>new</td>", model_html)
        self.assertIn("즉시 확인", model_html)
        self.assertIn("현장 확인 후 접수", model_html)
        self.assertIn('href="/events?status=new"', model_html)
        self.assertNotIn('href="/api/model/event-action-queue"', model_html)
        self.assertIn('href="/api/model/event-action-queue"', developer_html)

        acknowledged = self.post_json(
            "/api/events/status",
            {"event_id": detected["event"]["id"], "status": "acknowledged"},
        )
        self.assertEqual(acknowledged["event"]["status"], "acknowledged")
        queue_after_ack = self.get_json("/api/model/event-action-queue")["queue"]
        self.assertEqual(queue_after_ack["items"][0]["next_action"], "resolve")
        self.assertEqual(queue_after_ack["items"][0]["events_page"], "/events?status=acknowledged")

        resolved = self.post_json(
            "/api/events/status",
            {"event_id": detected["event"]["id"], "status": "resolved"},
        )
        self.assertEqual(resolved["event"]["status"], "resolved")
        queue_after_resolve = self.get_json("/api/model/event-action-queue")["queue"]
        self.assertEqual(queue_after_resolve["queue_count"], 0)
        invalid_limit = self.get_json_error("/api/model/event-action-queue?limit=bad", expected_status=400)
        self.assertEqual(invalid_limit["error"], "invalid_limit")
        self.assertNotIn("/home/jjy_laptop", raw)
        self.assertNotIn("/home/ubuntu", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)

    def test_dashboard_state_is_privacy_safe_for_polling(self):
        self.post_json(
            "/api/cameras",
            {
                "camera_id": "camera-laptop-002",
                "name": "테스트 카메라 2",
                "location": "Windows laptop",
                "status": "online",
                "stream_url": "http://127.0.0.1:9621/video",
            },
        )
        self.post_json(
            "/api/events",
            {
                "camera_id": "camera-laptop-002",
                "label": "road_obstacle",
                "confidence": 0.91,
                "risk": "high",
                "status": "new",
                "details": {"privacy": "metadata_only_no_frame_storage"},
            },
        )
        self.post_json(
            "/api/events",
            {
                "camera_id": "camera-laptop-002",
                "label": "camera_heartbeat",
                "confidence": 1.0,
                "risk": "none",
                "status": "acknowledged",
                "details": {"privacy": "metadata_only_no_frame_storage"},
            },
        )
        state = self.get_json("/api/dashboard-state")
        raw = json.dumps(state, ensure_ascii=False)

        self.assertEqual(state["privacy"]["metadata_only"], True)
        self.assertEqual(state["detector"]["backend_type"], "metadata_fallback")
        self.assertIn(state["detector"]["model_status"], {"not_configured", "missing", "present_not_enabled"})
        self.assertFalse(state["detector"]["real_model_inference_active"])
        self.assertTrue(state["detector"]["safe_to_publish"])
        self.assertTrue(state["detector"]["model_path_redacted"])
        self.assertEqual(state["privacy"]["contains_real_camera_pixels"], False)
        self.assertEqual(state["privacy"]["contains_stream_urls"], False)
        self.assertEqual(state["summary"]["camera_count"], 3)
        self.assertEqual(state["risk_counts"], {"high": 1, "medium": 0, "low": 0, "none": 1, "unknown": 0})
        self.assertEqual(state["status_counts"]["new"], 1)
        self.assertEqual(state["status_counts"]["acknowledged"], 1)
        self.assertTrue(state["admin_ui"]["ok"])
        self.assertEqual(state["admin_ui"]["first_screen"]["path"], "/")
        self.assertTrue(state["admin_ui"]["first_screen"]["login_signup_first"])
        self.assertEqual(state["admin_ui"]["summary"]["raw_json_links_page"], "/developer")
        self.assertEqual(state["admin_ui"]["summary"]["db_guide_route"], "/db-guide")
        self.assertEqual(state["admin_ui"]["page_contract"]["first_screen"], "로그인/회원가입")
        self.assertEqual(state["admin_ui"]["page_contract"]["post_login_route"], "/dashboard")
        self.assertIn("/cameras", state["admin_ui"]["page_contract"]["operator_pages"])
        self.assertIn("/cctv-live", state["admin_ui"]["page_contract"]["operator_pages"])
        self.assertIn("/events", state["admin_ui"]["page_contract"]["operator_pages"])
        self.assertEqual(state["admin_ui"]["page_contract"]["advanced_page"], "/developer")
        self.assertEqual(state["admin_ui"]["page_contract"]["api_raw_json_visible_only_on"], "/developer")
        self.assertEqual(state["admin_ui"]["page_contract"]["db_read_only_commands_visible_only_on"], "/db-guide")
        self.assertFalse(state["admin_ui"]["policy"]["raw_json_links_rendered"])
        self.assertTrue(state["admin_priority_zero"]["ok"])
        self.assertEqual(state["admin_priority_zero"]["scope"], "admin_priority_zero_acceptance")
        self.assertEqual(state["admin_priority_zero"]["visible_raw_link_page"], "/developer")
        self.assertFalse(state["admin_priority_zero"]["normal_operator_pages_render_this_link"])
        priority_zero_checks = {check["item"]: check for check in state["admin_priority_zero"]["checks"]}
        self.assertTrue(priority_zero_checks["첫 화면 로그인/회원가입"]["ok"])
        self.assertTrue(priority_zero_checks["관리자 기능 별도 페이지"]["ok"])
        self.assertTrue(priority_zero_checks["DB 확인 안내"]["ok"])
        self.assertEqual(state["admin_live_links"]["scope"], "admin_live_page_links")
        self.assertEqual(state["admin_live_links"]["policy"]["raw_json_links_visible_only_on"], "/developer")
        self.assertEqual(state["admin_live_links"]["policy"]["db_read_only_commands_visible_only_on"], "/db-guide")
        live_links_by_key = {page["key"]: page for page in state["admin_live_links"]["pages"]}
        self.assertEqual(live_links_by_key["login"]["local_url"], "http://127.0.0.1:9620/")
        self.assertEqual(live_links_by_key["overview"]["path"], "/dashboard")
        self.assertEqual(live_links_by_key["cctv_live"]["wifi_url"], "http://32.192.196.129:9620/cctv-live")
        self.assertEqual(live_links_by_key["auth"]["path"], "/auth")
        self.assertEqual(live_links_by_key["model"]["path"], "/model")
        self.assertEqual(live_links_by_key["settings"]["wifi_url"], "http://32.192.196.129:9620/settings")
        self.assertEqual(live_links_by_key["advanced_api"]["path"], "/developer")
        self.assertTrue(state["admin_route_health"]["ok"])
        self.assertEqual(state["admin_route_health"]["scope"], "admin_route_health_summary")
        self.assertEqual(state["admin_route_health"]["first_screen_path"], "/")
        self.assertEqual(state["admin_route_health"]["post_login_route"], "/dashboard")
        self.assertEqual(state["admin_route_health"]["raw_json_links_page"], "/developer")
        self.assertEqual(state["admin_route_health"]["db_commands_page"], "/db-guide")
        self.assertGreaterEqual(state["admin_route_health"]["group_counts"]["operator"], 6)
        self.assertEqual(state["admin_live_reflection_checklist"]["scope"], "admin_live_reflection_checklist")
        self.assertEqual(state["admin_live_reflection_checklist"]["local_api_routes"], ["/api/health", "/api/summary", "/api/dashboard-state", "/api/status"])
        self.assertEqual(state["admin_live_reflection_checklist"]["wifi_health_url"], "http://32.192.196.129:9620/api/health")
        self.assertEqual(state["admin_live_reflection_checklist"]["route_boundaries"]["first_screen"], "/")
        self.assertEqual(state["admin_live_reflection_checklist"]["route_boundaries"]["post_login_home"], "/dashboard")
        self.assertEqual(state["admin_live_reflection_checklist"]["route_boundaries"]["raw_json_links_visible_only_on"], "/developer")
        self.assertEqual(state["admin_live_reflection_checklist"]["route_boundaries"]["db_read_only_commands_visible_only_on"], "/db-guide")
        self.assertIn("curl -fsS http://127.0.0.1:9620/api/dashboard-state", state["admin_live_reflection_checklist"]["manual_commands"])
        reflection_routes = {route["path"]: route for route in state["admin_live_reflection_checklist"]["html_routes"]}
        self.assertEqual(reflection_routes["/"]["title_ko"], "로그인/회원가입 첫 화면")
        self.assertEqual(reflection_routes["/model"]["expected_ko"], "모델 경로, 파일, fallback, 게이트 상태")
        self.assertEqual(reflection_routes["/settings"]["title_ko"], "운영 설정")
        self.assertEqual(reflection_routes["/api-tools"]["title_ko"], "고급/API 별칭")
        self.assertFalse(state["admin_live_reflection_checklist"]["privacy"]["contains_auth_hashes"])
        self.assertFalse(state["admin_live_reflection_checklist"]["privacy"]["contains_private_paths"])
        self.assertNotIn("session_token", json.dumps(state["admin_live_links"], ensure_ascii=False))
        self.assertNotIn('"stream_url"', raw)
        self.assertNotIn("http://127.0.0.1:9621/video", raw)
        self.assertNotIn("/home/jjy_laptop", raw)

    def test_admin_route_health_is_developer_only_and_dashboard_state_safe(self):
        route_health = self.get_json("/api/admin-route-health")
        route_readiness = self.get_json("/api/admin-route-readiness")
        reflection = self.get_json("/api/admin-live-reflection")
        developer = self.html("/developer")
        dashboard = self.html("/dashboard")
        landing = self.html("/")
        raw = json.dumps(
            {"route_health": route_health, "route_readiness": route_readiness, "reflection": reflection},
            ensure_ascii=False,
        )

        self.assertEqual(route_health["scope"], "admin_route_health_summary")
        self.assertTrue(route_health["ok"])
        self.assertEqual(route_health["missing_required_paths"], [])
        self.assertEqual(route_health["first_screen_path"], "/")
        self.assertEqual(route_health["post_login_route"], "/dashboard")
        self.assertEqual(route_health["raw_json_links_page"], "/developer")
        self.assertEqual(route_health["db_commands_page"], "/db-guide")
        self.assertEqual(route_health["work_status_page"], "/work-status")
        self.assertTrue(route_health["operator_safe"])
        self.assertFalse(route_health["policy"]["normal_operator_pages_show_raw_json_links"])
        self.assertEqual(reflection["route_health"]["scope"], "admin_route_health_summary")
        self.assertTrue(reflection["route_health"]["ok"])
        self.assertEqual(route_readiness["scope"], "admin_route_readiness_matrix")
        self.assertTrue(route_readiness["ok"])
        self.assertEqual(route_readiness["missing_paths"], [])
        self.assertEqual(route_readiness["visible_raw_link_page"], "/developer")
        self.assertEqual(route_readiness["visible_db_command_page"], "/db-guide")
        readiness_by_path = {row["path"]: row for row in route_readiness["rows"]}
        self.assertEqual(readiness_by_path["/"]["title"], "로그인/회원가입")
        self.assertEqual(readiness_by_path["/dashboard"]["group"], "operator")
        self.assertEqual(readiness_by_path["/developer"]["group"], "developer_advanced")
        self.assertTrue(readiness_by_path["/developer"]["raw_json_links_allowed"])
        self.assertTrue(readiness_by_path["/db-guide"]["db_read_only_commands_allowed"])
        self.assertIn("필수 route readiness", developer)
        self.assertIn('href="/api/admin-route-readiness"', developer)
        self.assertIn('href="/api/admin-route-health"', developer)
        self.assertNotIn('href="/api/admin-route-readiness"', dashboard)
        self.assertNotIn('href="/api/admin-route-readiness"', landing)
        self.assertNotIn('href="/api/admin-route-health"', dashboard)
        self.assertNotIn('href="/api/admin-route-health"', landing)
        self.assertNotIn("session_token", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)

    def test_overview_polls_admin_ui_transition_status_without_raw_api_links(self):
        rendered = self.html("/dashboard")
        state = self.get_json("/api/dashboard-state")

        self.assertIn("관리자 UI 전환", rendered)
        self.assertIn('id="overview-admin-ui-status"', rendered)
        self.assertIn('id="overview-admin-ui-detail"', rendered)
        self.assertIn("const adminUi = data.admin_ui || {};", rendered)
        self.assertIn("adminUi.ok ? '통과' : '점검 필요'", rendered)
        self.assertIn("adminSummary.raw_json_links_page", rendered)
        self.assertTrue(state["admin_ui"]["ok"])
        self.assertEqual(state["admin_ui"]["operator_text"]["status"], "다중 페이지 관리자 UI 사용 가능")
        self.assertEqual(state["admin_ui"]["summary"]["route_audit_mode"], "fast_polling_contract")
        self.assertNotIn('href="/api/dashboard-state"', rendered)

    def test_developer_page_shows_admin_page_contract_without_leaking_to_operator_pages(self):
        developer = self.html("/developer")
        dashboard = self.html("/dashboard")
        state = self.get_json("/api/dashboard-state")

        self.assertIn("관리자 페이지 계약", developer)
        self.assertIn("<td>첫 화면</td><td>로그인/회원가입</td>", developer)
        self.assertIn("<td>로그인 후 기본 이동</td><td>/dashboard</td>", developer)
        self.assertIn("<td>운영 페이지</td><td>/dashboard, /cameras, /cctv-live, /events, /auth, /session, /model, /settings</td>", developer)
        self.assertIn("<td>매니저 페이지</td><td>/db-guide, /work-status</td>", developer)
        self.assertIn("<td>고급/API 전용</td><td>/developer</td>", developer)
        self.assertIn("<td>raw JSON 노출</td><td>/developer</td>", developer)
        self.assertIn("<td>DB 읽기 전용 명령</td><td>/db-guide</td>", developer)
        self.assertEqual(state["admin_ui"]["page_contract"]["manager_pages"], ["/db-guide", "/work-status"])
        self.assertNotIn("관리자 페이지 계약", dashboard)

    def test_developer_only_operator_page_boundary_check(self):
        developer = self.html("/developer")
        dashboard = self.html("/dashboard")
        boundary = self.get_json("/api/admin-operator-page-boundary")
        completion = self.get_json("/api/admin-completion-status")
        raw = json.dumps(boundary, ensure_ascii=False)

        self.assertTrue(boundary["ok"])
        self.assertEqual(boundary["scope"], "operator_page_boundary_check")
        self.assertEqual(boundary["allowed_surfaces"]["raw_json_links"], "/developer")
        self.assertEqual(boundary["allowed_surfaces"]["db_read_only_commands"], "/db-guide")
        self.assertGreaterEqual(boundary["operator_page_count"], 7)
        self.assertEqual(boundary["failed_pages"], [])
        self.assertTrue(completion["summary"]["operator_page_boundary_ok"])
        self.assertEqual(completion["summary"]["operator_page_boundary_failed_pages"], [])
        for row in boundary["rows"]:
            self.assertTrue(row["ok"], row["path"])
            self.assertFalse(row["policy"]["raw_json_links_allowed"])
            self.assertFalse(row["policy"]["db_read_only_commands_allowed"])
            self.assertTrue(row["checks"]["raw_api_links_hidden"])
            self.assertTrue(row["checks"]["db_commands_hidden"])
            self.assertTrue(row["checks"]["secret_markers_hidden"])

        self.assertIn("일반 운영 페이지 경계 점검", developer)
        self.assertIn('href="/api/admin-operator-page-boundary"', developer)
        self.assertIn("<th>raw API</th><th>DB 명령</th><th>인증 검증값</th>", developer)
        self.assertNotIn("일반 운영 페이지 경계 점검", dashboard)
        self.assertNotIn('href="/api/admin-operator-page-boundary"', dashboard)
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("session_token", raw)

    def test_admin_pages_show_access_scope_without_breaking_operator_boundaries(self):
        login = self.html("/")
        dashboard = self.html("/dashboard")
        db_guide = self.html("/db-guide")
        developer = self.html("/developer")

        for body in (login, dashboard, db_guide, developer):
            self.assertIn("페이지별 접근 범위", body)
            self.assertIn("<th>일반 운영자</th><th>매니저</th><th>고급/API</th>", body)
            self.assertIn("정상 운영 화면은 업무 처리 중심이고, DB 조회 절차와 raw API 점검은 각각 전용 페이지로 분리합니다.", body)

        self.assertIn("<strong>인증 시작</strong>", login)
        self.assertIn("<td>로그인/회원가입 후 관리자 개요로 이동</td><td>필요 시 로그인 후 DB/작업 현황 확인</td><td>raw API는 표시하지 않음</td>", login)
        self.assertIn("<strong>일반 운영</strong>", dashboard)
        self.assertIn("<td>이 페이지에서 업무 처리</td><td>DB 직접 확인은 /db-guide로 이동</td><td>raw JSON/curl은 /developer로 이동</td>", dashboard)
        self.assertIn("<strong>매니저 DB 확인</strong>", db_guide)
        self.assertIn("<td>일반 운영자는 업무 페이지 사용</td><td>SQLite 읽기 전용 명령 확인</td><td>API 원문은 고급/API에서만 확인</td>", db_guide)
        self.assertIn("<strong>개발자/매니저 고급</strong>", developer)
        self.assertIn("<td>일반 운영자는 관리자 개요로 복귀</td><td>smoke, route, API 진단 확인</td><td>raw JSON/curl 링크 확인 가능</td>", developer)

        for body in (login, dashboard):
            self.assertNotIn('href="/api/dashboard-state"', body)
            self.assertNotIn("sqlite3 -readonly local_storage/abc_road_cctv.db", body)

    def test_operator_handoff_map_is_visible_but_raw_contract_is_developer_only(self):
        dashboard = self.html("/dashboard")
        cameras = self.html("/cameras")
        developer = self.html("/developer")
        handoff = self.get_json("/api/admin-operator-handoff")
        raw = json.dumps(handoff, ensure_ascii=False)
        by_route = {row["route"]: row for row in handoff["routes"]}

        self.assertEqual(handoff["scope"], "admin_operator_handoff_map")
        self.assertTrue(handoff["visible_on_admin_pages"])
        self.assertEqual(handoff["raw_json_link_visible_only_on"], "/developer")
        self.assertEqual(handoff["db_commands_visible_only_on"], "/db-guide")
        self.assertTrue(handoff["policy"]["has_explicit_phase_order"])
        self.assertEqual(handoff["route_count"], len(handoff["routes"]))
        self.assertIn("/dashboard", handoff["ordered_routes"])
        self.assertIn("/settings", handoff["ordered_routes"])
        self.assertFalse(handoff["policy"]["normal_operator_pages_show_raw_json_links"])
        self.assertFalse(handoff["policy"]["normal_operator_pages_show_db_commands"])
        self.assertEqual(by_route["/dashboard"]["order"], 10)
        self.assertEqual(by_route["/dashboard"]["phase_ko"], "운영 개요")
        self.assertEqual(by_route["/dashboard"]["next_route"], "/cameras")
        self.assertEqual(
            by_route["/dashboard"]["primary_next_action_ko"],
            "카메라 관리에서 online, stale, offline 상태를 먼저 확인합니다.",
        )
        self.assertEqual(by_route["/cameras"]["next_route"], "/events?unresolved_only=1")
        self.assertEqual(
            by_route["/cameras"]["primary_next_action_ko"],
            "미해결 이벤트 처리 화면에서 신규 위험 알림을 확인합니다.",
        )
        self.assertEqual(by_route["/model"]["phase_ko"], "모델 점검")
        self.assertEqual(
            by_route["/model"]["primary_next_action_ko"],
            "모델 경로와 fallback 상태를 본 뒤 운영 설정 기준을 확인합니다.",
        )
        self.assertEqual(by_route["/settings"]["next_route"], "/dashboard")
        self.assertEqual(by_route["/developer"]["next_route"], "/dashboard")

        for body in (dashboard, cameras):
            self.assertIn("운영자 handoff", body)
            self.assertIn("현재 단계:", body)
            self.assertIn("즉시 다음 조치:", body)
            self.assertIn("다음 업무:", body)
            self.assertNotIn('href="/api/admin-operator-handoff"', body)
            self.assertNotIn('href="/api/dashboard-state"', body)
            self.assertNotIn("sqlite3 -readonly local_storage/abc_road_cctv.db", body)
        self.assertIn("카메라 관리에서 online, stale, offline 상태를 먼저 확인합니다.", dashboard)
        self.assertIn("미해결 이벤트 처리 화면에서 신규 위험 알림을 확인합니다.", cameras)

        self.assertIn('href="/api/admin-operator-handoff"', developer)
        self.assertNotIn("session_token", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)

    def test_role_start_map_is_visible_as_html_routes_and_raw_link_is_developer_only(self):
        landing = self.html("/")
        dashboard = self.html("/dashboard")
        developer = self.html("/developer")
        role_map = self.get_json("/api/admin-role-start-map")
        raw = json.dumps(role_map, ensure_ascii=False)
        roles_by_name = {row["role"]: row for row in role_map["roles"]}

        self.assertEqual(role_map["scope"], "admin_role_start_map")
        self.assertTrue(role_map["visible_on_landing_and_overview"])
        self.assertEqual(role_map["raw_json_link_visible_only_on"], "/developer")
        self.assertEqual(role_map["db_commands_visible_only_on"], "/db-guide")
        self.assertIn("일반 운영자", roles_by_name)
        self.assertEqual(roles_by_name["일반 운영자"]["post_login_route"], "/dashboard")
        self.assertEqual(roles_by_name["카메라 담당"]["post_login_route"], "/cameras")
        self.assertEqual(roles_by_name["실시간 관제 담당"]["post_login_route"], "/cctv-live")
        self.assertEqual(roles_by_name["이벤트 담당"]["post_login_route"], "/events?unresolved_only=1")
        self.assertEqual(roles_by_name["매니저"]["post_login_route"], "/db-guide")

        for body in (landing, dashboard):
            self.assertIn("역할별 시작 지도", body)
            self.assertIn("<th>역할</th><th>첫 화면 로그인</th><th>로그인 후 페이지</th><th>첫 업무</th><th>다음 페이지</th>", body)
            self.assertIn('href="/login?return_to=%2Fdashboard">로그인 시작</a>', body)
            self.assertIn('href="/login?return_to=%2Fevents%3Funresolved_only%3D1">로그인 시작</a>', body)
            self.assertIn('href="/cctv-live">CCTV 실시간 영상</a>', body)
            self.assertNotIn('href="/api/admin-role-start-map"', body)
            self.assertNotIn('href="/api/dashboard-state"', body)
            self.assertNotIn("sqlite3 -readonly local_storage/abc_road_cctv.db", body)

        self.assertIn('href="/api/admin-role-start-map"', developer)
        self.assertNotIn("session_token", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)

    def test_safe_return_targets_api_is_developer_only_and_blocks_api_redirects(self):
        landing = self.html("/")
        dashboard = self.html("/dashboard")
        cameras = self.html("/cameras")
        developer = self.html("/developer")
        targets = self.get_json("/api/admin-safe-return-targets")
        raw = json.dumps(targets, ensure_ascii=False)
        by_path = {row["path"]: row for row in targets["targets"]}

        self.assertEqual(targets["scope"], "admin_safe_return_targets")
        self.assertEqual(targets["landing_routes"], ["/", "/login", "/signup"])
        self.assertEqual(targets["post_login_default"], "/dashboard")
        self.assertEqual(targets["fallback_route"], "/dashboard")
        self.assertEqual(targets["raw_json_link_visible_only_on"], "/developer")
        self.assertFalse(targets["normal_operator_pages_show_link"])
        self.assertIn("/api/*", targets["blocked_return_to_patterns"])
        self.assertFalse(targets["policy"]["external_redirects_allowed"])
        self.assertFalse(targets["policy"]["api_routes_allowed"])
        self.assertTrue(targets["policy"]["html_routes_only"])
        self.assertTrue(by_path["/dashboard"]["default"])
        self.assertIn("/overview", by_path)
        self.assertEqual(by_path["/overview"]["title"], "관리자 개요 별칭")
        self.assertEqual(by_path["/overview"]["group"], "operator")
        self.assertEqual(by_path["/events?unresolved_only=1"]["title"], "미해결 이벤트")
        self.assertEqual(by_path["/db-guide"]["group"], "manager")
        self.assertIsNone(targets["requested_check"])
        examples = {row["requested_return_to"]: row for row in targets["normalization_examples"]}
        self.assertEqual(examples["/events?unresolved_only=1"]["safe_return_to"], "/events?unresolved_only=1")
        self.assertEqual(examples["/api/dashboard-state"]["safe_return_to"], "/dashboard")
        self.assertEqual(examples["https://example.invalid/dashboard"]["safe_return_to"], "/dashboard")
        self.assertEqual(examples["/unknown"]["safe_return_to"], "/dashboard")

        self.assertIn('href="/api/admin-safe-return-targets"', developer)
        for body in (landing, dashboard, cameras):
            self.assertNotIn('href="/api/admin-safe-return-targets"', body)
            self.assertNotIn('href="/api/dashboard-state"', body)
        self.assertNotIn("session_token", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("stream_url", raw)

    def test_safe_return_targets_api_normalizes_requested_destination(self):
        allowed = self.get_json("/api/admin-safe-return-targets?return_to=/events%3Funresolved_only%3D1")["requested_check"]
        api_route = self.get_json("/api/admin-safe-return-targets?return_to=/api/dashboard-state")["requested_check"]
        external = self.get_json("/api/admin-safe-return-targets?return_to=https%3A%2F%2Fexample.invalid%2Fdashboard")["requested_check"]
        unknown = self.get_json("/api/admin-safe-return-targets?return_to=/unknown")["requested_check"]
        raw = json.dumps({"allowed": allowed, "api": api_route, "external": external, "unknown": unknown}, ensure_ascii=False)

        self.assertEqual(allowed["safe_return_to"], "/events?unresolved_only=1")
        self.assertEqual(allowed["canonical_page"], "/events")
        self.assertTrue(allowed["accepted"])
        for blocked in (api_route, external, unknown):
            self.assertEqual(blocked["safe_return_to"], "/dashboard")
            self.assertEqual(blocked["canonical_page"], "/dashboard")
            self.assertFalse(blocked["accepted"])
        self.assertEqual(api_route["reason"], "api_route_blocked")
        self.assertEqual(external["reason"], "external_or_protocol_relative")
        self.assertEqual(unknown["reason"], "unknown_route")
        self.assertNotIn("session_token", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)

    def test_readiness_endpoint_summarizes_operational_state_safely(self):
        self.post_json(
            "/api/cameras",
            {
                "camera_id": "ready-cam",
                "name": "준비 상태 카메라",
                "location": "Windows laptop",
                "status": "online",
                "stream_url": "http://127.0.0.1:9621/private-video",
                "settings": {"private_path": "/home/jjy_laptop/private/frame.jpg"},
            },
        )
        self.post_json(
            "/api/auth/signup",
            {"email": "admin@example.local", "password": "local-test-password", "display_name": "관리자"},
        )
        self.post_json(
            "/api/cameras/heartbeat",
            {
                "camera_id": "ready-cam",
                "status": "online",
                "metadata": {"available": True, "privacy": "metadata_only_no_frame_storage"},
            },
        )
        created = self.post_json(
            "/api/events",
            {
                "camera_id": "ready-cam",
                "label": "road_obstacle",
                "confidence": 0.9,
                "risk": "high",
                "status": "new",
                "details": {
                    "private_path": "/home/jjy_laptop/private/frame.jpg",
                    "stream_url": "http://127.0.0.1:9621/private-video",
                    "token_hash": "must-not-leak",
                },
            },
        )

        readiness = self.get_json("/api/readiness")
        state = self.get_json("/api/dashboard-state")
        raw = json.dumps({"readiness": readiness, "state": state}, ensure_ascii=False)

        self.assertEqual(readiness["project"], "ABC_ROAD_CCTV_PROJECT")
        self.assertEqual(readiness["mode"], "server-first-always-on")
        self.assertIn(readiness["overall_status"], {"ready", "ready_with_warnings"})
        self.assertGreaterEqual(readiness["progress_percent"], 65)
        self.assertTrue(readiness["checks"]["api"]["ok"])
        self.assertTrue(readiness["checks"]["camera_registered"]["ok"])
        self.assertGreaterEqual(readiness["checks"]["camera_online"]["online"], 1)
        self.assertTrue(readiness["checks"]["auth_local_mock"]["ok"])
        self.assertTrue(readiness["checks"]["detector_contract"]["ok"])
        self.assertFalse(readiness["checks"]["detector_contract"]["real_model_inference_active"])
        self.assertFalse(readiness["checks"]["detector_contract"]["can_attempt_real_inference"])
        self.assertIn(
            readiness["checks"]["detector_contract"]["readiness_warning"],
            {"model_path_not_configured", "configured_model_file_missing", "real_model_loader_not_enabled"},
        )
        self.assertEqual(readiness["checks"]["event_workflow"]["event_count"], 1)
        self.assertEqual(readiness["checks"]["event_workflow"]["new_event_count"], 1)
        self.assertEqual(readiness["smoke_urls"]["readiness"], "/api/readiness")
        self.assertEqual(state["readiness"]["checks"]["event_workflow"]["event_count"], 1)
        self.assertEqual(state["events"][0]["id"], created["event"]["id"])
        self.assertFalse(readiness["privacy"]["contains_private_paths"])
        self.assertFalse(readiness["privacy"]["contains_stream_urls"])
        self.assertNotIn("admin@example.local", raw)
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("must-not-leak", raw)
        self.assertNotIn('"stream_url"', raw)
        self.assertNotIn("private-video", raw)
        self.assertNotIn("/home/jjy_laptop/private", raw)

    def test_privacy_self_check_verifies_public_payloads_without_echoing_values(self):
        self.post_json(
            "/api/cameras",
            {
                "camera_id": "privacy-check-cam",
                "name": "공개 점검 카메라",
                "location": "Windows laptop",
                "status": "online",
                "stream_url": "http://127.0.0.1:9621/private-video",
                "settings": {
                    "fps": 2,
                    "confidence_threshold": 0.7,
                    "private_path": "/home/jjy_laptop/private/frame.jpg",
                    "token_hash": "must-not-leak",
                },
            },
        )
        self.post_json(
            "/api/events",
            {
                "camera_id": "privacy-check-cam",
                "label": "road_obstacle",
                "confidence": 0.9,
                "risk": "high",
                "status": "new",
                "details": {
                    "private_path": "/home/jjy_laptop/private/frame.jpg",
                    "stream_url": "http://127.0.0.1:9621/private-video",
                    "token_hash": "must-not-leak",
                },
            },
        )
        self.post_json(
            "/api/cameras/heartbeat",
            {
                "camera_id": "privacy-check-cam",
                "status": "online",
                "metadata": {
                    "available": True,
                    "frame_path": "/home/jjy_laptop/private/frame.jpg",
                    "stream_url": "http://127.0.0.1:9621/private-video",
                    "token_hash": "must-not-leak",
                    "privacy": "metadata_only_no_frame_storage",
                },
            },
        )

        privacy = self.get_json("/api/privacy/self-check")
        readiness = self.get_json("/api/readiness")
        raw = json.dumps({"privacy": privacy, "readiness": readiness}, ensure_ascii=False)

        self.assertTrue(privacy["ok"])
        self.assertEqual(privacy["project"], "ABC_ROAD_CCTV_PROJECT")
        self.assertGreaterEqual(privacy["checked_count"], 8)
        self.assertEqual(privacy["failed_categories"], [])
        self.assertTrue(all(check["ok"] for check in privacy["checks"]))
        self.assertEqual(readiness["smoke_urls"]["privacy_self_check"], "/api/privacy/self-check")
        self.assertTrue(privacy["policy"]["does_not_echo_sensitive_values"])
        self.assertNotIn('"private_path"', raw)
        self.assertNotIn('"stream_url"', raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("must-not-leak", raw)
        self.assertNotIn("private-video", raw)
        self.assertNotIn("/home/jjy_laptop/private", raw)

    def test_public_camera_and_event_lists_hide_private_fields(self):
        self.post_json(
            "/api/cameras",
            {
                "camera_id": "private-list-cam",
                "name": "비공개 경로 테스트",
                "location": "Windows laptop",
                "status": "online",
                "stream_url": "http://127.0.0.1:9621/private-video",
                "settings": {
                    "fps": 2,
                    "confidence_threshold": 0.61,
                    "private_path": "/home/jjy_laptop/local/private/frame.jpg",
                },
            },
        )
        self.post_json(
            "/api/events",
            {
                "camera_id": "private-list-cam",
                "label": "road_obstacle",
                "confidence": 0.91,
                "risk": "high",
                "status": "new",
                "details": {
                    "stream_url": "http://127.0.0.1:9621/private-video",
                    "private_path": "/home/jjy_laptop/local/private/frame.jpg",
                    "token_hash": "must-not-leak",
                },
            },
        )

        cameras = self.get_json("/api/cameras")
        events = self.get_json("/api/events")
        raw = json.dumps({"cameras": cameras, "events": events}, ensure_ascii=False)
        listed_camera = next(camera for camera in cameras["cameras"] if camera["camera_id"] == "private-list-cam")
        listed_event = next(event for event in events["events"] if event["camera_id"] == "private-list-cam")

        self.assertFalse(cameras["privacy"]["contains_stream_urls"])
        self.assertFalse(events["privacy"]["contains_private_details"])
        self.assertEqual(listed_camera["settings"], {"fps": 2, "confidence_threshold": 0.61})
        self.assertEqual(listed_event["label"], "road_obstacle")
        self.assertNotIn("details", listed_event)
        self.assertNotIn('"stream_url"', raw)
        self.assertNotIn("private-video", raw)
        self.assertNotIn("/home/jjy_laptop/local/private", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("must-not-leak", raw)

    def test_public_event_list_filters_by_camera_status_and_limit_safely(self):
        self.post_json(
            "/api/events",
            {
                "camera_id": "filter-api-cam-a",
                "label": "road_obstacle",
                "confidence": 0.91,
                "risk": "high",
                "status": "new",
                "details": {
                    "private_path": "/home/jjy_laptop/private/new.jpg",
                    "stream_url": "http://127.0.0.1:9621/private",
                },
            },
        )
        expected = self.post_json(
            "/api/events",
            {
                "camera_id": "filter-api-cam-a",
                "label": "road_obstacle",
                "confidence": 0.81,
                "risk": "medium",
                "status": "acknowledged",
                "details": {
                    "private_path": "/home/jjy_laptop/private/ack.jpg",
                    "stream_url": "http://127.0.0.1:9621/private",
                },
            },
        )
        self.post_json(
            "/api/events",
            {
                "camera_id": "filter-api-cam-b",
                "label": "road_obstacle",
                "confidence": 0.75,
                "risk": "medium",
                "status": "acknowledged",
                "details": {"private_path": "/home/jjy_laptop/private/other.jpg"},
            },
        )

        filtered = self.get_json("/api/events?camera_id=filter-api-cam-a&status=acknowledged&limit=1")
        invalid_status = self.get_json_error("/api/events?status=deleted", expected_status=400)
        invalid_limit = self.get_json_error("/api/events?limit=not-a-number", expected_status=400)
        raw = json.dumps({"filtered": filtered, "invalid_status": invalid_status, "invalid_limit": invalid_limit}, ensure_ascii=False)

        self.assertEqual(filtered["filters"], {"camera_id": "filter-api-cam-a", "status": "acknowledged", "limit": 1})
        self.assertEqual(len(filtered["events"]), 1)
        self.assertEqual(filtered["events"][0]["id"], expected["event"]["id"])
        self.assertEqual(filtered["events"][0]["status"], "acknowledged")
        self.assertEqual(invalid_status["error"], "invalid_event_status")
        self.assertEqual(invalid_limit["error"], "invalid_limit")
        self.assertFalse(filtered["privacy"]["contains_private_details"])
        self.assertNotIn("details", filtered["events"][0])
        self.assertNotIn("/home/jjy_laptop/private", raw)
        self.assertNotIn('"stream_url"', raw)
        self.assertNotIn("http://127.0.0.1:9621/private", raw)

    def test_public_event_list_unresolved_filter_and_workflow_summary(self):
        created_new = self.post_json(
            "/api/events",
            {
                "camera_id": "workflow-api-cam",
                "label": "road_obstacle",
                "confidence": 0.91,
                "risk": "high",
                "status": "new",
                "details": {
                    "private_path": "/home/jjy_laptop/private/new.jpg",
                    "stream_url": "http://127.0.0.1:9621/private",
                    "token_hash": "must-not-leak",
                },
            },
        )
        created_ack = self.post_json(
            "/api/events",
            {
                "camera_id": "workflow-api-cam",
                "label": "road_obstacle",
                "confidence": 0.81,
                "risk": "medium",
                "status": "acknowledged",
                "details": {"private_path": "/home/jjy_laptop/private/ack.jpg"},
            },
        )
        self.post_json(
            "/api/events",
            {
                "camera_id": "workflow-api-cam",
                "label": "road_obstacle",
                "confidence": 0.75,
                "risk": "medium",
                "status": "resolved",
                "details": {"stream_url": "http://127.0.0.1:9621/private"},
            },
        )

        unresolved = self.get_json("/api/events?camera_id=workflow-api-cam&unresolved_only=1&limit=10")
        raw = json.dumps(unresolved, ensure_ascii=False)

        self.assertEqual(unresolved["filters"]["camera_id"], "workflow-api-cam")
        self.assertTrue(unresolved["filters"]["unresolved_only"])
        self.assertEqual([event["id"] for event in unresolved["events"]], [created_ack["event"]["id"], created_new["event"]["id"]])
        self.assertEqual({event["status"] for event in unresolved["events"]}, {"new", "acknowledged"})
        self.assertEqual(unresolved["workflow_summary"]["new"], 1)
        self.assertEqual(unresolved["workflow_summary"]["acknowledged"], 1)
        self.assertEqual(unresolved["workflow_summary"]["resolved"], 1)
        self.assertEqual(unresolved["workflow_summary"]["unresolved"], 2)
        self.assertFalse(unresolved["privacy"]["contains_private_details"])
        self.assertNotIn("/home/jjy_laptop/private", raw)
        self.assertNotIn('"stream_url"', raw)
        self.assertNotIn("http://127.0.0.1:9621/private", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("must-not-leak", raw)

    def test_event_workflow_endpoint_matches_summary_and_dashboard_state(self):
        created_new = self.post_json(
            "/api/events",
            {
                "camera_id": "workflow-summary-cam",
                "label": "road_obstacle",
                "confidence": 0.92,
                "risk": "high",
                "status": "new",
                "details": {
                    "private_path": "/home/jjy_laptop/private/new.jpg",
                    "stream_url": "http://127.0.0.1:9621/private",
                    "token_hash": "must-not-leak",
                },
            },
        )
        created_ack = self.post_json(
            "/api/events",
            {
                "camera_id": "workflow-summary-cam",
                "label": "road_obstacle",
                "confidence": 0.82,
                "risk": "medium",
                "status": "acknowledged",
                "details": {"private_path": "/home/jjy_laptop/private/ack.jpg"},
            },
        )
        created_resolved = self.post_json(
            "/api/events",
            {
                "camera_id": "workflow-summary-cam",
                "label": "road_obstacle",
                "confidence": 0.71,
                "risk": "medium",
                "status": "resolved",
                "details": {"stream_url": "http://127.0.0.1:9621/private"},
            },
        )
        old_created_at = (datetime.now(timezone.utc) - timedelta(hours=2, minutes=5)).isoformat()
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("update events set created_at=? where id=?", (old_created_at, created_new["event"]["id"]))
            conn.commit()

        workflow = self.get_json("/api/events/workflow")
        summary = self.get_json("/api/summary")
        state = self.get_json("/api/dashboard-state")
        dashboard_html = self.html("/dashboard")
        events_html = self.html("/events")
        raw = json.dumps({"workflow": workflow, "summary": summary, "state": state}, ensure_ascii=False)

        self.assertEqual(workflow["new"], 1)
        self.assertEqual(workflow["acknowledged"], 1)
        self.assertEqual(workflow["resolved"], 1)
        self.assertEqual(workflow["unresolved"], 2)
        self.assertEqual(workflow["total"], 3)
        self.assertEqual(workflow["operator_next_action"], "review_new_events")
        self.assertEqual(workflow["latest_event"]["id"], created_resolved["event"]["id"])
        self.assertEqual(workflow["oldest_unresolved_event"]["id"], created_new["event"]["id"])
        self.assertEqual(workflow["oldest_unresolved_event"]["status"], "new")
        self.assertGreaterEqual(workflow["oldest_unresolved_age_minutes"], 120)
        self.assertEqual(workflow["unresolved_sla_status"], "attention")
        self.assertEqual(summary["event_workflow"]["oldest_unresolved_event"]["id"], created_new["event"]["id"])
        self.assertEqual(state["event_workflow"]["unresolved_sla_status"], "attention")
        self.assertEqual(summary["event_workflow"]["unresolved"], workflow["unresolved"])
        self.assertEqual(state["event_workflow"]["acknowledged"], workflow["acknowledged"])
        self.assertFalse(workflow["privacy"]["contains_private_details"])
        self.assertFalse(workflow["privacy"]["contains_stream_urls"])
        self.assertEqual(created_new["event"]["status"], "new")
        self.assertEqual(created_ack["event"]["status"], "acknowledged")
        self.assertNotIn("details", workflow["latest_event"])
        self.assertNotIn("details", workflow["oldest_unresolved_event"])
        self.assertIn("가장 오래된 미해결", dashboard_html)
        self.assertIn('id="overview-oldest-unresolved"', dashboard_html)
        self.assertIn("workflow.oldest_unresolved_age_minutes", dashboard_html)
        self.assertIn("미해결 경과", events_html)
        self.assertIn("가장 오래된 미해결 이벤트 기준", events_html)
        self.assertNotIn("/home/jjy_laptop/private", raw)
        self.assertNotIn('"stream_url"', raw)
        self.assertNotIn("http://127.0.0.1:9621/private", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("must-not-leak", raw)

    def test_event_overdue_filter_is_available_in_api_and_operator_page(self):
        old_event = self.post_json(
            "/api/events",
            {
                "camera_id": "overdue-workflow-cam",
                "label": "road_obstacle",
                "confidence": 0.91,
                "risk": "high",
                "status": "new",
                "details": {"private_path": "/home/jjy_laptop/private/old.jpg", "token_hash": "must-not-leak"},
            },
        )
        recent_event = self.post_json(
            "/api/events",
            {
                "camera_id": "overdue-workflow-cam",
                "label": "road_obstacle",
                "confidence": 0.72,
                "risk": "medium",
                "status": "acknowledged",
                "details": {"stream_url": "http://127.0.0.1:9621/private"},
            },
        )
        resolved_event = self.post_json(
            "/api/events",
            {
                "camera_id": "overdue-workflow-cam",
                "label": "road_obstacle",
                "confidence": 0.62,
                "risk": "medium",
                "status": "resolved",
            },
        )
        old_created_at = (datetime.now(timezone.utc) - timedelta(hours=1, minutes=20)).isoformat()
        recent_created_at = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("update events set created_at=? where id=?", (old_created_at, old_event["event"]["id"]))
            conn.execute("update events set created_at=? where id=?", (recent_created_at, recent_event["event"]["id"]))
            conn.execute("update events set created_at=? where id=?", (old_created_at, resolved_event["event"]["id"]))
            conn.commit()

        workflow = self.get_json("/api/events/workflow")
        overdue = self.get_json("/api/events?overdue=1&limit=20")
        events_html = self.html("/events")
        overdue_html = self.html("/events?overdue=1")
        raw = json.dumps({"workflow": workflow, "overdue": overdue}, ensure_ascii=False)

        self.assertEqual(workflow["overdue_unresolved_count"], 1)
        self.assertEqual(workflow["overdue_unresolved_events"][0]["id"], old_event["event"]["id"])
        self.assertEqual(workflow["sla_attention_seconds"], 3600)
        self.assertEqual(overdue["filters"]["overdue"], True)
        self.assertEqual(overdue["filters"]["unresolved_only"], True)
        self.assertEqual([event["id"] for event in overdue["events"]], [old_event["event"]["id"]])
        self.assertEqual(overdue["workflow_summary"]["overdue_unresolved_count"], 1)
        self.assertIn("SLA 초과 미해결", events_html)
        self.assertIn('href="/events?overdue=1"', events_html)
        self.assertIn("현재 필터: SLA 초과 미해결", overdue_html)
        self.assertIn(f'<td>{old_event["event"]["id"]}</td><td>overdue-workflow-cam</td>', overdue_html)
        self.assertNotIn(f'<td>{recent_event["event"]["id"]}</td><td>overdue-workflow-cam</td>', overdue_html)
        self.assertNotIn(f'<td>{resolved_event["event"]["id"]}</td><td>overdue-workflow-cam</td>', overdue_html)
        self.assertNotIn('href="/api/events"', events_html)
        self.assertNotIn("/home/jjy_laptop/private", raw)
        self.assertNotIn('"stream_url"', raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("must-not-leak", raw)

    def test_event_action_queue_prioritizes_overdue_then_new_then_acknowledged(self):
        overdue_event = self.post_json(
            "/api/events",
            {
                "camera_id": "action-queue-cam",
                "label": "road_obstacle",
                "confidence": 0.91,
                "risk": "high",
                "status": "new",
                "details": {"private_path": "/home/jjy_laptop/private/old.jpg", "token_hash": "must-not-leak"},
            },
        )
        new_event = self.post_json(
            "/api/events",
            {
                "camera_id": "action-queue-cam",
                "label": "road_obstacle",
                "confidence": 0.82,
                "risk": "medium",
                "status": "new",
                "details": {"stream_url": "http://127.0.0.1:9621/private"},
            },
        )
        ack_event = self.post_json(
            "/api/events",
            {
                "camera_id": "action-queue-cam",
                "label": "road_obstacle",
                "confidence": 0.74,
                "risk": "medium",
                "status": "acknowledged",
            },
        )
        old_created_at = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
        recent_created_at = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("update events set created_at=? where id=?", (old_created_at, overdue_event["event"]["id"]))
            conn.execute("update events set created_at=? where id=?", (recent_created_at, new_event["event"]["id"]))
            conn.execute("update events set created_at=? where id=?", (recent_created_at, ack_event["event"]["id"]))
            conn.commit()

        queue = self.get_json("/api/events/action-queue?limit=3")
        invalid_limit = self.get_json_error("/api/events/action-queue?limit=bad", expected_status=400)
        events_html = self.html("/events")
        raw = json.dumps(queue, ensure_ascii=False)

        self.assertEqual([item["event"]["id"] for item in queue["queue"]], [overdue_event["event"]["id"], new_event["event"]["id"], ack_event["event"]["id"]])
        self.assertEqual([item["category"] for item in queue["queue"]], ["sla_overdue", "new_event", "acknowledged_event"])
        self.assertEqual(queue["queue"][0]["next_status"], "acknowledged")
        self.assertEqual(queue["queue"][2]["next_status"], "resolved")
        self.assertEqual(queue["workflow_summary"]["overdue_unresolved_count"], 1)
        self.assertEqual(invalid_limit["error"], "invalid_limit")
        self.assertIn("이벤트 우선 처리 큐", events_html)
        self.assertIn("SLA 초과, 신규, 확인됨 순서", events_html)
        self.assertIn(f'<td>{overdue_event["event"]["id"]}</td><td>action-queue-cam</td>', events_html)
        self.assertIn('href="/events?overdue=1"', events_html)
        self.assertIn('href="/events?status=new"', events_html)
        self.assertIn('href="/events?status=acknowledged"', events_html)
        self.assertNotIn('href="/api/events/action-queue"', events_html)
        self.assertNotIn("/home/jjy_laptop/private", raw)
        self.assertNotIn('"stream_url"', raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("must-not-leak", raw)

    def test_event_bulk_status_updates_selected_rows_and_operator_page_controls(self):
        first_new = self.post_json(
            "/api/events",
            {
                "camera_id": "bulk-events-cam",
                "label": "road_obstacle",
                "confidence": 0.91,
                "risk": "high",
                "status": "new",
                "details": {
                    "private_path": "/home/jjy_laptop/private/bulk-one.jpg",
                    "token_hash": "must-not-leak",
                },
            },
        )
        second_new = self.post_json(
            "/api/events",
            {
                "camera_id": "bulk-events-cam",
                "label": "road_obstacle",
                "confidence": 0.82,
                "risk": "medium",
                "status": "new",
            },
        )
        resolved = self.post_json(
            "/api/events",
            {
                "camera_id": "bulk-events-cam",
                "label": "road_obstacle",
                "confidence": 0.71,
                "risk": "medium",
                "status": "resolved",
                "details": {"stream_url": "http://127.0.0.1:9621/private"},
            },
        )

        acknowledged = self.post_json(
            "/api/events/bulk-status",
            {
                "event_ids": [first_new["event"]["id"], second_new["event"]["id"], resolved["event"]["id"], first_new["event"]["id"]],
                "status": "acknowledged",
                "note": "bulk test note",
            },
        )
        resolved_bulk = self.post_json(
            "/api/events/bulk-status",
            {
                "event_ids": [first_new["event"]["id"], second_new["event"]["id"]],
                "status": "resolved",
            },
        )
        missing_ids = self.post_json_error("/api/events/bulk-status", {"status": "acknowledged"}, expected_status=400)
        invalid_status = self.post_json_error(
            "/api/events/bulk-status",
            {"event_ids": [first_new["event"]["id"]], "status": "deleted"},
            expected_status=400,
        )
        events = self.get_json("/api/events?camera_id=bulk-events-cam&limit=10")
        history = self.get_json(f"/api/events/status-history?event_id={first_new['event']['id']}")
        events_html = self.html("/events")
        developer_html = self.html("/developer")
        raw = json.dumps({"ack": acknowledged, "resolved": resolved_bulk, "events": events, "history": history}, ensure_ascii=False)

        self.assertEqual(acknowledged["updated_count"], 2)
        self.assertEqual(acknowledged["skipped_count"], 1)
        self.assertEqual(acknowledged["skipped"][0]["reason"], "invalid_transition")
        self.assertEqual(acknowledged["skipped"][0]["from_status"], "resolved")
        self.assertEqual(acknowledged["policy"]["normal_operator_page"], "/events")
        self.assertEqual(acknowledged["policy"]["raw_json_link_visible_only_on"], "/developer")
        self.assertFalse(acknowledged["privacy"]["contains_private_details"])
        self.assertEqual(resolved_bulk["updated_count"], 2)
        by_id = {event["id"]: event for event in events["events"]}
        self.assertEqual(by_id[first_new["event"]["id"]]["status"], "resolved")
        self.assertEqual(by_id[second_new["event"]["id"]]["status"], "resolved")
        self.assertEqual(by_id[resolved["event"]["id"]]["status"], "resolved")
        self.assertEqual(missing_ids["error"], "event_ids_required")
        self.assertEqual(invalid_status["error"], "invalid_event_status")
        self.assertIn("선택 이벤트 일괄 처리", events_html)
        self.assertIn('data-event-select="1"', events_html)
        self.assertIn('data-bulk-next-status="acknowledged"', events_html)
        self.assertIn('data-bulk-next-status="resolved"', events_html)
        self.assertIn("/api/events/bulk-status", events_html)
        self.assertNotIn('href="/api/events/bulk-status"', events_html)
        self.assertNotIn('href="/api/events/bulk-status"', developer_html)
        self.assertEqual(history["records"][0]["to_status"], "resolved")
        self.assertNotIn("/home/jjy_laptop/private", raw)
        self.assertNotIn('"stream_url"', raw)
        self.assertNotIn("http://127.0.0.1:9621/private", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("must-not-leak", raw)

    def test_event_create_api_sanitizes_details_and_rejects_invalid_status(self):
        created = self.post_json(
            "/api/events",
            {
                "camera_id": "sanitize-create-cam",
                "label": "road_obstacle",
                "confidence": 0.93,
                "risk": "high",
                "status": "new",
                "details": {
                    "privacy": "metadata_only_no_frame_storage",
                    "private_path": "/home/jjy_laptop/private/frame.jpg",
                    "stream_url": "http://127.0.0.1:9621/private",
                    "token_hash": "must-not-leak",
                    "password_hash": "must-not-leak-password",
                },
            },
        )
        rejected = self.post_json_error(
            "/api/events",
            {
                "camera_id": "sanitize-create-cam",
                "label": "road_obstacle",
                "confidence": 0.7,
                "risk": "medium",
                "status": "deleted",
            },
            expected_status=400,
        )
        events = self.get_json("/api/events?camera_id=sanitize-create-cam")
        raw = json.dumps({"created": created, "rejected": rejected, "events": events}, ensure_ascii=False)

        self.assertEqual(created["event"]["details"], {"privacy": "metadata_only_no_frame_storage"})
        self.assertTrue(created["policy"]["details_sanitized"])
        self.assertEqual(rejected["error"], "invalid_event_status")
        self.assertEqual(len(events["events"]), 1)
        self.assertNotIn("/home/jjy_laptop/private", raw)
        self.assertNotIn('"stream_url"', raw)
        self.assertNotIn("http://127.0.0.1:9621/private", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("must-not-leak", raw)

    def test_summary_endpoint_sanitizes_latest_event_details(self):
        self.post_json(
            "/api/events",
            {
                "camera_id": "summary-safe-cam",
                "label": "road_obstacle",
                "confidence": 0.91,
                "risk": "high",
                "status": "new",
                "details": {
                    "privacy": "metadata_only_no_frame_storage",
                    "private_path": "/home/jjy_laptop/private/frame.jpg",
                    "stream_url": "http://127.0.0.1:9621/private",
                    "token_hash": "must-not-leak",
                },
            },
        )

        summary = self.get_json("/api/summary")
        raw = json.dumps(summary, ensure_ascii=False)

        self.assertEqual(summary["latest_event"]["camera_id"], "summary-safe-cam")
        self.assertNotIn("details", summary["latest_event"])
        self.assertNotIn('"private_path"', raw)
        self.assertNotIn('"stream_url"', raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("must-not-leak", raw)
        self.assertNotIn("/home/jjy_laptop/private", raw)

    def test_detect_metadata_rejects_invalid_event_status_before_persisting(self):
        rejected = self.post_json_error(
            "/api/detect-metadata",
            {
                "camera_id": "metadata-invalid-status-cam",
                "metadata": {"motion_score": 0.9, "obstruction_score": 0.9, "camera_available": True},
                "status": "deleted",
            },
            expected_status=400,
        )
        summary = self.get_json("/api/summary")

        self.assertEqual(rejected["error"], "invalid_event_status")
        self.assertEqual(summary["event_count"], 0)

    def test_public_status_marks_stale_camera_and_hides_private_fields(self):
        self.post_json(
            "/api/cameras",
            {
                "camera_id": "stale-cam",
                "name": "오래된 카메라",
                "location": "Windows laptop",
                "status": "online",
                "stream_url": "http://127.0.0.1:9621/private-video",
                "settings": {"fps": 2, "private_path": "/home/jjy_laptop/private/frame.jpg"},
                "heartbeat_interval_seconds": 10,
            },
        )
        old_seen = (datetime.now(timezone.utc) - timedelta(seconds=35)).isoformat()
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("update cameras set last_seen_at=? where camera_id='stale-cam'", (old_seen,))
            conn.commit()
        self.post_json(
            "/api/events",
            {
                "camera_id": "stale-cam",
                "label": "road_obstacle",
                "confidence": 0.9,
                "risk": "high",
                "details": {
                    "stream_url": "http://127.0.0.1:9621/private-video",
                    "private_path": "/home/jjy_laptop/private/frame.jpg",
                },
            },
        )

        status = self.get_json("/api/public-status")
        camera_health = self.get_json("/api/cameras/health")
        state = self.get_json("/api/dashboard-state")
        raw = json.dumps({"status": status, "camera_health": camera_health, "state": state}, ensure_ascii=False)
        stale_camera = next(camera for camera in status["cameras"] if camera["camera_id"] == "stale-cam")
        stale_health_camera = next(camera for camera in camera_health["cameras"] if camera["camera_id"] == "stale-cam")

        self.assertEqual(status["mode"], "server-first-always-on")
        self.assertEqual(state["mode"], "server-first-always-on")
        self.assertEqual(camera_health["mode"], "server-first-always-on")
        self.assertEqual(stale_camera["health"]["health_status"], "stale")
        self.assertEqual(stale_health_camera["health"]["health_status"], "stale")
        self.assertTrue(stale_camera["health"]["is_stale"])
        self.assertGreaterEqual(stale_camera["health"]["seconds_since_seen"], 20)
        self.assertEqual(status["camera_health_counts"]["stale"], 1)
        self.assertEqual(camera_health["camera_health_counts"]["stale"], 1)
        self.assertFalse(camera_health["privacy"]["contains_stream_urls"])
        self.assertFalse(camera_health["privacy"]["contains_private_paths"])
        self.assertNotIn("settings", stale_health_camera)
        self.assertNotIn('"stream_url"', raw)
        self.assertNotIn("private-video", raw)
        self.assertNotIn("/home/jjy_laptop/private", raw)
        self.assertNotIn('"private_path"', raw)

    def test_camera_attention_queue_lists_stale_or_offline_without_private_fields(self):
        self.post_json(
            "/api/cameras",
            {
                "camera_id": "queue-stale-cam",
                "name": "지연 카메라",
                "location": "local",
                "status": "online",
                "stream_url": "http://127.0.0.1:9621/private-video",
                "settings": {"private_path": "/home/jjy_laptop/private/frame.jpg"},
                "heartbeat_interval_seconds": 5,
            },
        )
        self.post_json(
            "/api/cameras",
            {
                "camera_id": "queue-offline-cam",
                "name": "오프라인 카메라",
                "location": "local",
                "status": "offline",
                "stream_url": "rtsp://private.local/camera",
            },
        )
        old_seen = (datetime.now(timezone.utc) - timedelta(seconds=20)).isoformat()
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("update cameras set last_seen_at=? where camera_id='queue-stale-cam'", (old_seen,))
            conn.commit()

        queue = self.get_json("/api/cameras/attention-queue")
        invalid_limit = self.get_json_error("/api/cameras/attention-queue?limit=bad", expected_status=400)
        cameras_html = self.html("/cameras")
        developer_html = self.html("/developer")
        raw = json.dumps({"queue": queue, "invalid": invalid_limit}, ensure_ascii=False)
        by_id = {camera["camera_id"]: camera for camera in queue["cameras"]}

        self.assertEqual(queue["operator_page"], "/cameras")
        self.assertEqual(queue["developer_raw_json_page"], "/developer")
        self.assertIn("queue-stale-cam", by_id)
        self.assertIn("queue-offline-cam", by_id)
        self.assertEqual(by_id["queue-stale-cam"]["health_status"], "stale")
        self.assertEqual(by_id["queue-offline-cam"]["health_status"], "offline")
        self.assertIn("recommended_action", by_id["queue-stale-cam"])
        self.assertEqual(invalid_limit["error"], "invalid_limit")
        self.assertIn("조치 필요 카메라", cameras_html)
        self.assertIn('href="/cameras?health=stale"', cameras_html)
        self.assertNotIn('href="/api/cameras/attention-queue"', cameras_html)
        self.assertIn('href="/api/cameras/attention-queue"', developer_html)
        self.assertNotIn('"stream_url"', raw)
        self.assertNotIn("private-video", raw)
        self.assertNotIn("rtsp://private.local", raw)
        self.assertNotIn("/home/jjy_laptop/private", raw)
        self.assertNotIn('"private_path"', raw)

    def test_recent_capture_manifest_api_is_local_metadata_only(self):
        from app import server
        from scripts.camera_sender import write_capture_manifest

        capture_dir = Path(self.tmp.name) / "local_storage" / "camera_frames"
        capture_dir.mkdir(parents=True, exist_ok=True)
        frame_path = capture_dir / "laptop-cam-1_20260622T010000Z.jpg"
        frame_path.write_bytes(b"fake-local-frame")
        write_capture_manifest(
            capture_dir=capture_dir,
            camera_id="laptop-cam-1",
            frame_path=frame_path,
            captured_at=datetime(2026, 6, 22, 1, 0, 0, tzinfo=timezone.utc),
        )

        with patch.object(server, "CAPTURE_DIR", capture_dir):
            recent = self.get_json("/api/captures/recent")
            state = self.get_json("/api/dashboard-state")
            public = self.get_json("/api/public-status")
        raw_recent = json.dumps(recent, ensure_ascii=False)
        raw_state = json.dumps(state, ensure_ascii=False)
        raw_public = json.dumps(public, ensure_ascii=False)

        self.assertEqual(recent["record_count"], 1)
        self.assertEqual(recent["records"][0]["camera_id"], "laptop-cam-1")
        self.assertEqual(recent["records"][0]["file_name"], frame_path.name)
        self.assertEqual(recent["records"][0]["privacy"], "local_private_frame_storage_manifest_only")
        self.assertFalse(recent["privacy"]["contains_private_paths"])
        self.assertEqual(state["captures"]["record_count"], 1)
        self.assertIn(frame_path.name, raw_recent)
        self.assertIn(frame_path.name, raw_state)
        self.assertNotIn(str(capture_dir), raw_recent)
        self.assertNotIn(str(capture_dir), raw_state)
        self.assertNotIn("fake-local-frame", raw_recent)
        self.assertNotIn(frame_path.name, raw_public)

    def test_recent_capture_manifest_reads_large_manifest_tail_only(self):
        from app import server

        capture_dir = Path(self.tmp.name) / "local_storage" / "camera_frames"
        capture_dir.mkdir(parents=True, exist_ok=True)
        manifest = capture_dir / "capture_manifest.jsonl"
        old_line = {
            "camera_id": "old-cam",
            "captured_at": "2026-06-22T00:00:00+00:00",
            "file_name": "/tmp/old-cam.jpg",
            "size_bytes": 10,
            "content_type": "image/jpeg",
        }
        recent_lines = [
            {
                "camera_id": f"recent-cam-{index}",
                "captured_at": f"2026-06-22T00:00:{index:02d}+00:00",
                "file_name": f"/private/recent-cam-{index}.jpg",
                "size_bytes": 20 + index,
                "content_type": "image/jpeg",
            }
            for index in range(4)
        ]
        with manifest.open("w", encoding="utf-8") as handle:
            handle.write(json.dumps(old_line) + "\n")
            handle.write((" " * 200 + "\n") * 6000)
            for line in recent_lines:
                handle.write(json.dumps(line) + "\n")

        recent = server.list_local_capture_records(capture_dir, limit=3)
        raw = json.dumps(recent, ensure_ascii=False)

        self.assertEqual(recent["record_count"], 3)
        self.assertEqual([record["camera_id"] for record in recent["records"]], ["recent-cam-3", "recent-cam-2", "recent-cam-1"])
        self.assertNotIn("old-cam", raw)
        self.assertNotIn("/private/", raw)
        self.assertFalse(recent["privacy"]["contains_private_paths"])

    def test_camera_registration_and_event_post_api(self):
        camera = self.post_json(
            "/api/cameras",
            {
                "camera_id": "camera-laptop-002",
                "name": "테스트 카메라 2",
                "location": "Windows laptop",
                "status": "online",
                "stream_url": "http://127.0.0.1:9621/video",
                "settings": {"fps": 2, "roi": "lower_half", "confidence_threshold": 0.55},
                "heartbeat_interval_seconds": 15,
            },
        )
        updated_settings = self.post_json(
            "/api/cameras/settings",
            {
                "camera_id": "camera-laptop-002",
                "settings": {
                    "fps": 3,
                    "confidence_threshold": 0.66,
                    "roi": {"x1": 0.0, "y1": 0.45, "x2": 1.0, "y2": 1.0},
                    "event_cooldown_seconds": 45,
                },
                "heartbeat_interval_seconds": 20,
            },
        )
        heartbeat = self.post_json(
            "/api/cameras/heartbeat",
            {
                "camera_id": "camera-laptop-002",
                "status": "online",
                "metadata": {"available": True, "privacy": "metadata_only_no_frame_storage"},
            },
        )
        event = self.post_json(
            "/api/events",
            {
                "camera_id": "camera-laptop-002",
                "label": "camera_heartbeat",
                "confidence": 1.0,
                "risk": "none",
                "details": {"privacy": "metadata_only_no_frame_storage"},
            },
        )
        summary = self.get_json("/api/summary")
        state = self.get_json("/api/dashboard-state")
        raw_state = json.dumps(state, ensure_ascii=False)

        self.assertEqual(camera["camera"]["camera_id"], "camera-laptop-002")
        self.assertEqual(camera["camera"]["stream_url"], "http://127.0.0.1:9621/video")
        self.assertEqual(camera["camera"]["settings"]["roi"], "lower_half")
        self.assertEqual(camera["camera"]["heartbeat_interval_seconds"], 15)
        self.assertEqual(updated_settings["camera"]["settings"]["fps"], 3)
        self.assertEqual(updated_settings["camera"]["settings"]["confidence_threshold"], 0.66)
        self.assertEqual(updated_settings["camera"]["settings"]["event_cooldown_seconds"], 45)
        self.assertEqual(updated_settings["camera"]["heartbeat_interval_seconds"], 20)
        self.assertEqual(updated_settings["camera"]["stream_url"], "http://127.0.0.1:9621/video")
        self.assertEqual(heartbeat["camera"]["status"], "online")
        self.assertEqual(heartbeat["heartbeat"]["camera_id"], "camera-laptop-002")
        self.assertTrue(heartbeat["heartbeat"]["available"])
        self.assertIsNotNone(heartbeat["camera"]["last_seen_at"])
        self.assertIsNone(heartbeat["event"])
        self.assertEqual(heartbeat["policy"]["status"], "heartbeat_camera_state_only")
        self.assertEqual(event["event"]["label"], "camera_heartbeat")
        self.assertEqual(event["event"]["details"]["privacy"], "metadata_only_no_frame_storage")
        self.assertEqual(summary["camera_count"], 3)
        self.assertEqual(summary["event_count"], 1)
        self.assertIn('"last_seen_at"', raw_state)
        self.assertIn('"heartbeat_interval_seconds"', raw_state)
        self.assertEqual(state["camera_heartbeats"]["record_count"], 1)
        self.assertNotIn("http://127.0.0.1:9621/video", raw_state)

    def test_camera_heartbeat_history_api_is_metadata_only(self):
        healthy = self.post_json(
            "/api/cameras/heartbeat",
            {
                "camera_id": "heartbeat-history-cam",
                "status": "online",
                "metadata": {
                    "source": "unit-test-heartbeat",
                    "available": True,
                    "probe": {
                        "available": True,
                        "backend": "opencv",
                        "frame_path": "/home/jjy_laptop/private/probe.jpg",
                    },
                    "sender_settings": {"fps": 3, "confidence_threshold": 0.7},
                    "stream_url": "http://127.0.0.1:9621/private",
                    "token_hash": "must-not-leak",
                    "privacy": "metadata_only_no_frame_storage",
                },
            },
        )
        unavailable = self.post_json(
            "/api/cameras/heartbeat",
            {
                "camera_id": "heartbeat-history-cam",
                "status": "offline",
                "metadata": {
                    "source": "unit-test-heartbeat",
                    "available": False,
                    "reason": "camera_not_opened",
                    "capture": {
                        "captured": False,
                        "capture_dir": "/home/jjy_laptop/private",
                    },
                },
            },
        )

        history = self.get_json("/api/cameras/heartbeats?camera_id=heartbeat-history-cam&limit=5")
        retention = self.get_json("/api/cameras/heartbeat-retention")
        summary = self.get_json("/api/summary")
        health = self.get_json("/api/cameras/health")
        state = self.get_json("/api/dashboard-state")
        cameras_html = self.html("/cameras")
        developer_html = self.html("/developer")
        invalid_limit = self.get_json_error("/api/cameras/heartbeats?limit=bad", expected_status=400)
        raw = json.dumps(
            {
                "healthy": healthy,
                "unavailable": unavailable,
                "history": history,
                "retention": retention,
                "summary": summary,
                "health": health,
                "state": state,
                "invalid_limit": invalid_limit,
            },
            ensure_ascii=False,
        )

        self.assertTrue(healthy["heartbeat"]["available"])
        self.assertFalse(unavailable["heartbeat"]["available"])
        self.assertEqual(unavailable["event"]["label"], "camera_unavailable")
        self.assertEqual(history["record_count"], 2)
        self.assertEqual(history["records"][0]["status"], "offline")
        self.assertEqual(history["records"][1]["metadata"]["probe"]["backend"], "opencv")
        self.assertEqual(retention["scope"], "camera_heartbeat_retention")
        self.assertEqual(retention["stored_record_count"], 2)
        self.assertEqual(retention["unavailable_record_count"], 1)
        self.assertEqual(retention["camera_count_with_heartbeat"], 1)
        self.assertEqual(retention["raw_json_link_visible_only_on"], "/developer")
        self.assertEqual(retention["db_commands_visible_only_on"], "/db-guide")
        self.assertFalse(retention["privacy"]["contains_auth_hashes"])
        self.assertEqual(summary["camera_heartbeat_summary"]["total"], 2)
        self.assertEqual(summary["camera_heartbeat_summary"]["unavailable"], 1)
        self.assertEqual(health["heartbeat_summary"]["total"], 2)
        self.assertEqual(state["camera_heartbeats"]["record_count"], 2)
        self.assertEqual(invalid_limit["error"], "invalid_limit")
        self.assertIn("heartbeat 보관/점검", cameras_html)
        self.assertIn("<td>저장된 heartbeat</td><td>2건</td>", cameras_html)
        self.assertIn("raw JSON은 <code>/developer</code> 전용", cameras_html)
        self.assertNotIn('href="/api/cameras/heartbeat-retention"', cameras_html)
        self.assertIn('href="/api/cameras/heartbeat-retention"', developer_html)
        self.assertFalse(history["privacy"]["contains_private_paths"])
        self.assertNotIn("frame_path", raw)
        self.assertNotIn("capture_dir", raw)
        self.assertNotIn('"stream_url"', raw)
        self.assertNotIn("http://127.0.0.1:9621/private", raw)
        self.assertNotIn("/home/jjy_laptop/private", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("must-not-leak", raw)

    def test_camera_external_settings_are_allow_listed_and_range_checked(self):
        registered = self.post_json(
            "/api/cameras",
            {
                "camera_id": "settings-guard-cam",
                "name": "설정 검증 카메라",
                "location": "local",
                "status": "online",
                "stream_url": "http://127.0.0.1:9621/private",
                "settings": {
                    "fps": 2,
                    "confidence_threshold": 0.6,
                    "private_path": "/home/jjy_laptop/private/frame.jpg",
                    "token_hash": "must-not-leak",
                },
            },
        )
        rejected_secret = self.post_json_error(
            "/api/cameras/settings",
            {
                "camera_id": "settings-guard-cam",
                "settings": {
                    "fps": 3,
                    "private_path": "/home/jjy_laptop/private/frame.jpg",
                },
            },
            expected_status=400,
        )
        rejected_threshold = self.post_json_error(
            "/api/cameras/settings",
            {"camera_id": "settings-guard-cam", "settings": {"confidence_threshold": 1.5}},
            expected_status=400,
        )
        rejected_heartbeat = self.post_json_error(
            "/api/cameras/settings",
            {"camera_id": "settings-guard-cam", "heartbeat_interval_seconds": 0},
            expected_status=400,
        )
        updated = self.post_json(
            "/api/cameras/settings",
            {
                "camera_id": "settings-guard-cam",
                "settings": {
                    "fps": 4,
                    "confidence_threshold": 0.7,
                    "event_cooldown_seconds": 10,
                    "roi": {
                        "polygon": [
                            {"x": 0.2, "y": 0.5},
                            {"x": 0.8, "y": 0.5},
                            {"x": 1.0, "y": 1.0},
                            {"x": 0.0, "y": 1.0},
                        ]
                    },
                },
                "heartbeat_interval_seconds": 5,
            },
        )
        config = self.get_json("/api/cameras/config?camera_id=settings-guard-cam")
        public = self.get_json("/api/public-status")
        raw = json.dumps(
            {
                "registered": registered,
                "rejected_secret": rejected_secret,
                "rejected_threshold": rejected_threshold,
                "rejected_heartbeat": rejected_heartbeat,
                "updated": updated,
                "config": config,
                "public": public,
            },
            ensure_ascii=False,
        )

        self.assertEqual(registered["camera"]["settings"], {"fps": 2.0, "confidence_threshold": 0.6})
        self.assertTrue(rejected_secret["error"].startswith("unsupported_camera_settings"))
        self.assertEqual(rejected_threshold["error"], "invalid_confidence_threshold")
        self.assertEqual(rejected_heartbeat["error"], "invalid_heartbeat_interval_seconds")
        self.assertEqual(updated["camera"]["heartbeat_interval_seconds"], 5)
        self.assertEqual(updated["camera"]["settings"]["fps"], 4.0)
        self.assertEqual(updated["camera"]["settings"]["event_cooldown_seconds"], 10)
        self.assertEqual(config["camera_config"]["settings"]["roi"]["polygon"][0], {"x": 0.2, "y": 0.5})
        self.assertNotIn('"private_path"', raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("must-not-leak", raw)
        self.assertNotIn("/home/jjy_laptop/private", raw)
        self.assertNotIn('"stream_url"', json.dumps(public, ensure_ascii=False))

    def test_camera_status_inputs_are_allow_listed(self):
        invalid_register = self.post_json_error(
            "/api/cameras",
            {"camera_id": "bad-status-cam", "status": "compromised"},
            expected_status=400,
        )
        invalid_heartbeat = self.post_json_error(
            "/api/cameras/heartbeat",
            {"camera_id": "bad-status-cam", "status": "compromised"},
            expected_status=400,
        )
        invalid_probe = self.post_json_error(
            "/api/cameras/probe-report",
            {"camera_id": "bad-status-cam", "status": "compromised"},
            expected_status=400,
        )
        summary = self.get_json("/api/summary")

        self.assertEqual(invalid_register["error"], "invalid_camera_status")
        self.assertEqual(invalid_heartbeat["error"], "invalid_camera_status")
        self.assertEqual(invalid_probe["error"], "invalid_camera_status")
        self.assertGreaterEqual(summary["camera_count"], 1)

    def test_camera_config_endpoint_returns_sender_settings_without_private_fields(self):
        self.post_json(
            "/api/cameras",
            {
                "camera_id": "sync-cam",
                "name": "설정 동기화 카메라",
                "location": "local",
                "status": "online",
                "stream_url": "http://127.0.0.1:9621/private-stream",
                "heartbeat_interval_seconds": 12,
                "settings": {
                    "fps": 5,
                    "confidence_threshold": 0.7,
                    "event_cooldown_seconds": 33,
                    "roi": {"x1": 0.0, "y1": 0.5, "x2": 1.0, "y2": 1.0},
                    "private_path": "/home/jjy_laptop/private/frame.jpg",
                    "token_hash": "must-not-leak",
                },
            },
        )

        config = self.get_json("/api/cameras/config?camera_id=sync-cam")
        missing = self.get_json_error("/api/cameras/config?camera_id=missing-cam", expected_status=404)
        raw = json.dumps({"config": config, "missing": missing}, ensure_ascii=False)

        self.assertEqual(config["camera_config"]["camera_id"], "sync-cam")
        self.assertEqual(config["camera_config"]["heartbeat_interval_seconds"], 12)
        self.assertEqual(config["camera_config"]["settings"]["fps"], 5)
        self.assertEqual(config["camera_config"]["settings"]["confidence_threshold"], 0.7)
        self.assertEqual(config["camera_config"]["settings"]["event_cooldown_seconds"], 33)
        self.assertTrue(config["camera_config"]["policy"]["sender_may_apply"])
        self.assertFalse(config["camera_config"]["policy"]["contains_stream_url"])
        self.assertEqual(missing["error"], "camera_not_found")
        self.assertNotIn('"stream_url"', raw)
        self.assertNotIn("private-stream", raw)
        self.assertNotIn("/home/jjy_laptop/private", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("must-not-leak", raw)

    def test_primary_camera_contract_is_one_camera_metadata_only(self):
        contract = self.get_json("/api/cameras/primary")
        cameras_html = self.html("/cameras")
        developer_html = self.html("/developer")
        raw = json.dumps(contract, ensure_ascii=False)

        self.assertEqual(contract["scope"], "primary_camera_contract")
        self.assertEqual(contract["camera"]["camera_id"], "c920-laptop-usb")
        self.assertEqual(contract["target"]["camera_count_now"], 1)
        self.assertEqual(contract["target"]["width"], 1920)
        self.assertEqual(contract["target"]["height"], 1080)
        self.assertEqual(contract["target"]["fps"], 30.0)
        self.assertTrue(contract["target"]["multi_camera_future_ready"])
        self.assertEqual(contract["operator_policy"]["current_user_approval"], "one_connected_notebook_camera")
        self.assertFalse(contract["operator_policy"]["real_video_or_frame_files_public_ui"])
        self.assertFalse(contract["operator_policy"]["contains_stream_url"])
        self.assertFalse(contract["operator_policy"]["contains_private_paths"])
        self.assertFalse(contract["operator_policy"]["contains_auth_secrets"])
        self.assertTrue(contract["sender_config"]["policy"]["sender_may_apply"])
        self.assertIn("--camera-id c920-laptop-usb --dev-camera-check", contract["sender_hint"]["local_command"])

        self.assertIn("주 카메라 계약", cameras_html)
        self.assertIn("현재 승인된 운영 범위는 연결된 노트북 카메라 1대입니다.", cameras_html)
        self.assertIn("<td>카메라 ID</td><td><code>c920-laptop-usb</code></td>", cameras_html)
        self.assertIn("<td>목표 해상도/FPS</td><td>1920×1080 / 30.0fps</td>", cameras_html)
        self.assertNotIn('href="/api/cameras/primary"', cameras_html)
        self.assertIn('href="/api/cameras/primary"', developer_html)
        self.assertNotIn('"stream_url"', raw)
        self.assertNotIn('"private_path"', raw)
        self.assertNotIn("/home/", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("session_token", raw)

    def test_camera_heartbeat_unavailable_creates_health_event(self):
        heartbeat = self.post_json(
            "/api/cameras/heartbeat",
            {
                "camera_id": "unavailable-cam",
                "status": "offline",
                "metadata": {"available": False, "reason": "camera_not_opened", "privacy": "metadata_only_no_frame_storage"},
            },
        )
        summary = self.get_json("/api/summary")
        state = self.get_json("/api/dashboard-state")
        raw = json.dumps({"heartbeat": heartbeat, "state": state}, ensure_ascii=False)

        self.assertEqual(heartbeat["camera"]["status"], "offline")
        self.assertEqual(heartbeat["event"]["label"], "camera_unavailable")
        self.assertEqual(heartbeat["event"]["risk"], "medium")
        self.assertEqual(heartbeat["policy"]["status"], "camera_health_event_created")
        self.assertEqual(summary["event_count"], 1)
        self.assertIn("camera_unavailable", raw)
        self.assertNotIn('"stream_url"', raw)
        self.assertNotIn("/home/jjy_laptop", raw)

    def test_camera_probe_report_api_updates_public_connection_status_without_paths(self):
        report = self.post_json(
            "/api/cameras/probe-report",
            {
                "camera_id": "probe-cam",
                "name": "프로브 카메라",
                "location": "Windows laptop",
                "status": "online",
                "probe": {
                    "available": True,
                    "backend": "ffmpeg_directshow",
                    "device_count": 1,
                    "frame_path": "/home/jjy_laptop/private/probe.jpg",
                    "stream_url": "http://127.0.0.1:9621/private",
                },
                "capture": {
                    "captured": True,
                    "frame_saved": True,
                    "file_name": "probe-cam_20260622T010000Z.jpg",
                    "size_bytes": 1234,
                    "frame_path": "/home/jjy_laptop/private/frame.jpg",
                    "capture_dir": "/home/jjy_laptop/private",
                },
            },
        )
        state = self.get_json("/api/dashboard-state")
        listed = next(camera for camera in state["cameras"] if camera["camera_id"] == "probe-cam")
        raw = json.dumps({"report": report, "state": state}, ensure_ascii=False)

        self.assertEqual(report["probe_report"]["probe"]["backend"], "ffmpeg_directshow")
        self.assertEqual(report["probe_report"]["capture"]["file_name"], "probe-cam_20260622T010000Z.jpg")
        self.assertEqual(listed["settings"]["last_probe"]["capture"]["size_bytes"], 1234)
        self.assertEqual(listed["connection"]["status"], "capture_ready")
        self.assertTrue(listed["connection"]["probe_available"])
        self.assertTrue(listed["connection"]["capture_ready"])
        self.assertEqual(listed["connection"]["backend"], "ffmpeg_directshow")
        self.assertEqual(listed["connection"]["last_capture_file"], "probe-cam_20260622T010000Z.jpg")
        self.assertFalse(report["policy"]["contains_private_paths"])
        self.assertNotIn("frame_path", raw)
        self.assertNotIn("capture_dir", raw)
        self.assertNotIn('"stream_url"', raw)
        self.assertNotIn("/home/jjy_laptop/private", raw)
        self.assertNotIn("http://127.0.0.1:9621/private", raw)

    def test_camera_probe_report_unavailable_marks_connection_without_paths(self):
        report = self.post_json(
            "/api/cameras/probe-report",
            {
                "camera_id": "probe-unavailable-cam",
                "name": "프로브 실패 카메라",
                "location": "Windows laptop",
                "status": "offline",
                "probe": {
                    "available": False,
                    "backend": "ffmpeg_directshow",
                    "reason": "requested_windows_camera_not_found",
                    "frame_path": "/home/jjy_laptop/private/probe.jpg",
                },
                "capture": {
                    "captured": False,
                    "reason": "windows_directshow_device_required",
                    "capture_dir": "/home/jjy_laptop/private",
                },
            },
        )
        public_status = self.get_json("/api/public-status")
        listed = next(camera for camera in public_status["cameras"] if camera["camera_id"] == "probe-unavailable-cam")
        raw = json.dumps({"report": report, "public_status": public_status}, ensure_ascii=False)

        self.assertEqual(listed["connection"]["status"], "unavailable")
        self.assertFalse(listed["connection"]["probe_available"])
        self.assertFalse(listed["connection"]["capture_ready"])
        self.assertEqual(listed["connection"]["reason"], "requested_windows_camera_not_found")
        self.assertEqual(listed["health"]["health_status"], "offline")
        self.assertNotIn("frame_path", raw)
        self.assertNotIn("capture_dir", raw)
        self.assertNotIn("/home/jjy_laptop/private", raw)

    def test_metadata_detector_endpoint_emits_only_when_threshold_is_met(self):
        low = self.post_json(
            "/api/detect-metadata",
            {
                "camera_id": "laptop-cam-1",
                "metadata": {"motion_score": 0.2, "obstruction_score": 0.1, "camera_available": True},
            },
        )
        high = self.post_json(
            "/api/detect-metadata",
            {
                "camera_id": "laptop-cam-1",
                "metadata": {"motion_score": 0.6, "obstruction_score": 0.86, "camera_available": True},
            },
        )
        summary = self.get_json("/api/summary")

        self.assertIsNone(low["event"])
        self.assertFalse(low["detection"]["should_emit"])
        self.assertEqual(high["event"]["label"], "road_obstacle")
        self.assertEqual(high["event"]["risk"], "high")
        self.assertEqual(high["event"]["details"]["privacy"], "metadata_only_no_frame_storage")
        self.assertEqual(high["event"]["details"]["detector_pipeline"]["backend_type"], "metadata_fallback")
        self.assertTrue(high["event"]["details"]["detector_pipeline"]["fallback_detector_active"])
        self.assertFalse(high["event"]["details"]["detector_pipeline"]["real_model_inference_active"])
        self.assertFalse(high["event"]["details"]["detector_pipeline"]["model_file_present"])
        self.assertEqual(high["event"]["details"]["detector_pipeline"]["privacy"], "no_model_absolute_path_no_frame_pixels")
        self.assertEqual(high["fallback_event_audit"]["scope"], "metadata_fallback_event_audit")
        self.assertEqual(high["fallback_event_audit"]["verdict"], "event_created")
        self.assertEqual(high["fallback_event_audit"]["policy_status"], "emit")
        self.assertTrue(high["fallback_event_audit"]["detector_passed"])
        self.assertTrue(high["fallback_event_audit"]["policy_passed"])
        self.assertTrue(high["fallback_event_audit"]["db_write_allowed"])
        self.assertFalse(high["fallback_event_audit"]["privacy"]["contains_frame_pixels"])
        self.assertEqual(high["event"]["details"]["fallback_event_audit"]["contract_version"], "metadata-fallback-audit-v1")
        self.assertEqual(high["event"]["details"]["fallback_event_audit"]["operator_verdict_ko"], "metadata fallback 이벤트가 DB에 생성됨")
        self.assertTrue(high["event_created"])
        self.assertEqual(high["detector_pipeline"]["backend_type"], "metadata_fallback")
        self.assertEqual(high["operator_status_ko"], "metadata fallback 이벤트 생성됨")
        self.assertTrue(high["privacy"]["metadata_only"])
        self.assertEqual(summary["event_count"], 1)

    def test_metadata_detector_evaluation_dry_run_matches_api_pipeline_contract(self):
        metadata = {"motion_score": 0.94, "obstruction_score": 0.91, "camera_available": True}
        dry_run = evaluate_metadata_detector_event(
            self.db_path,
            camera_id="contract-cam",
            metadata=metadata,
            write_event=False,
        )
        created = self.post_json(
            "/api/detect-metadata",
            {
                "camera_id": "contract-cam",
                "metadata": metadata,
            },
        )
        summary = self.get_json("/api/model/event-generation")
        board = self.get_json("/api/model/fallback-event-board")["board"]
        packet = self.get_json("/api/model/fallback-operator-packet")["packet"]
        dashboard_state = self.get_json("/api/dashboard-state")
        model_html = self.html("/model")
        developer_html = self.html("/developer")
        raw = json.dumps({"dry_run": dry_run, "created": created, "summary": summary}, ensure_ascii=False)

        self.assertTrue(dry_run["would_create_event"])
        self.assertFalse(dry_run["event_created"])
        self.assertTrue(created["event_created"])
        self.assertEqual(dry_run["detector_pipeline"], created["detector_pipeline"])
        self.assertEqual(created["event"]["details"]["detector_pipeline"], created["detector_pipeline"])
        self.assertEqual(summary["generation"]["recent_detector_event_count"], 1)
        self.assertEqual(summary["generation"]["latest_detector_event"]["detector_mode"], created["detector_pipeline"]["mode"])
        self.assertEqual(summary["generation"]["latest_detector_event"]["backend_type"], "metadata_fallback")
        self.assertEqual(dry_run["fallback_event_audit"]["verdict"], "dry_run_would_create")
        self.assertEqual(created["fallback_event_audit"]["verdict"], "event_created")
        self.assertEqual(created["event"]["details"]["fallback_event_audit"]["verdict"], "event_created")
        self.assertEqual(summary["generation"]["latest_detector_event"]["fallback_event_audit"]["verdict"], "event_created")
        self.assertEqual(summary["generation"]["latest_detector_event"]["fallback_event_audit"]["policy_status"], "emit")
        self.assertEqual(
            summary["generation"]["latest_detector_event"]["fallback_event_audit"]["operator_verdict_ko"],
            "metadata fallback 이벤트가 DB에 생성됨",
        )
        self.assertEqual(packet["scope"], "model_fallback_operator_packet")
        self.assertEqual(packet["normal_operator_page"], "/model")
        self.assertEqual(packet["raw_json_link_visible_only_on"], "/developer")
        self.assertTrue(packet["ready_for_metadata_event"])
        self.assertEqual(packet["recent_detector_event_count"], 1)
        self.assertEqual(packet["unresolved_detector_event_count"], 1)
        self.assertEqual(packet["next_operator_route"], "/events?unresolved_only=1")
        self.assertFalse(packet["real_model_inference_active"])
        self.assertFalse(packet["completion_claim_allowed"])
        self.assertEqual(board["scope"], "model_fallback_event_board")
        self.assertEqual(board["normal_operator_page"], "/model")
        self.assertEqual(board["raw_json_link_visible_only_on"], "/developer")
        self.assertTrue(board["ready_for_metadata_event"])
        self.assertEqual(board["recent_detector_event_count"], 1)
        self.assertEqual(board["unresolved_detector_event_count"], 1)
        self.assertEqual(board["next_operator_route"], "/events?unresolved_only=1")
        self.assertIn("fallback 이벤트", board["operator_status_ko"])
        self.assertFalse(board["privacy"]["contains_frame_pixels"])
        self.assertFalse(board["privacy"]["contains_model_absolute_path"])
        self.assertEqual(dashboard_state["model_fallback_event_board"]["recent_detector_event_count"], 1)
        self.assertEqual(dashboard_state["model_fallback_event_board"]["unresolved_detector_event_count"], 1)
        self.assertIn("fallback 운영 패킷", model_html)
        self.assertIn("metadata fallback 경로를 입력 준비, dry-run, 최근 생성, 미해결 처리 큐", model_html)
        self.assertIn("fallback 이벤트 운영 보드", model_html)
        self.assertIn("최근 이벤트 감사 판정", model_html)
        self.assertIn("detector, ROI/중복 정책, DB 쓰기 경계를 metadata-only로 기록", model_html)
        self.assertIn("<td>미해결 detector 이벤트</td><td>1건</td>", model_html)
        self.assertIn("실제 YOLO 추론 또는 카메라 품질 게이트 완료 증거가 아닙니다", model_html)
        self.assertNotIn('href="/api/model/fallback-operator-packet"', model_html)
        self.assertNotIn('href="/api/model/fallback-event-board"', model_html)
        self.assertIn('href="/api/model/fallback-operator-packet"', developer_html)
        self.assertIn('href="/api/model/fallback-event-board"', developer_html)
        self.assertEqual(dashboard_state["model_fallback_operator_packet"]["recent_detector_event_count"], 1)
        self.assertNotIn("ABC_DETECTOR_MODEL_PATH", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)
        self.assertFalse(dry_run["privacy"]["contains_frame_pixels"])
        self.assertFalse(created["privacy"]["contains_frame_pixels"])
        self.assertFalse(created["fallback_event_audit"]["privacy"]["contains_model_absolute_path"])
        self.assertNotIn("frame_bytes", raw)
        self.assertNotIn("base64", raw)

    def test_detect_metadata_dry_run_does_not_write_event_row(self):
        metadata = {"motion_score": 0.93, "obstruction_score": 0.89, "camera_available": True}
        dry_run = self.post_json(
            "/api/detect-metadata?dry_run=1",
            {
                "camera_id": "dry-run-cam",
                "metadata": metadata,
            },
        )
        after_dry_run = self.get_json("/api/summary")
        created = self.post_json(
            "/api/detect-metadata",
            {
                "camera_id": "dry-run-cam",
                "metadata": metadata,
            },
        )
        after_create = self.get_json("/api/summary")

        self.assertTrue(dry_run["dry_run"])
        self.assertTrue(dry_run["would_create_event"])
        self.assertFalse(dry_run["event_created"])
        self.assertFalse(dry_run["write_event_requested"])
        self.assertIsNone(dry_run["event"])
        self.assertEqual(after_dry_run["event_count"], 0)
        self.assertFalse(created["dry_run"])
        self.assertTrue(created["event_created"])
        self.assertTrue(created["write_event_requested"])
        self.assertEqual(created["event"]["label"], "road_obstacle")
        self.assertEqual(after_create["event_count"], 1)

    def test_detect_metadata_applies_roi_and_cooldown_policy(self):
        self.post_json(
            "/api/cameras",
            {
                "camera_id": "roi-cam",
                "name": "ROI 테스트",
                "location": "local",
                "settings": {
                    "roi": {"x1": 0.0, "y1": 0.5, "x2": 1.0, "y2": 1.0},
                    "event_cooldown_seconds": 60,
                },
            },
        )
        outside = self.post_json(
            "/api/detect-metadata",
            {
                "camera_id": "roi-cam",
                "metadata": {
                    "motion_score": 0.9,
                    "obstruction_score": 0.9,
                    "bbox": {"x": 0.25, "y": 0.10, "w": 0.2, "h": 0.2},
                },
            },
        )
        first_inside = self.post_json(
            "/api/detect-metadata",
            {
                "camera_id": "roi-cam",
                "metadata": {
                    "motion_score": 0.9,
                    "obstruction_score": 0.9,
                    "bbox": {"x": 0.25, "y": 0.70, "w": 0.2, "h": 0.2},
                },
            },
        )
        duplicate = self.post_json(
            "/api/detect-metadata",
            {
                "camera_id": "roi-cam",
                "metadata": {
                    "motion_score": 0.88,
                    "obstruction_score": 0.88,
                    "bbox": {"x": 0.30, "y": 0.72, "w": 0.2, "h": 0.2},
                },
            },
        )
        summary = self.get_json("/api/summary")

        self.assertIsNone(outside["event"])
        self.assertEqual(outside["policy"]["status"], "filtered_outside_roi")
        self.assertEqual(first_inside["policy"]["status"], "emit")
        self.assertEqual(first_inside["event"]["details"]["event_policy"]["roi"]["matched"], True)
        self.assertIsNone(duplicate["event"])
        self.assertEqual(duplicate["policy"]["status"], "deduped_cooldown")
        self.assertEqual(summary["event_count"], 1)

    def test_model_roi_policy_status_is_visible_without_raw_link_on_operator_page(self):
        self.post_json(
            "/api/cameras",
            {
                "camera_id": "model-roi-cam",
                "name": "모델 ROI 카메라",
                "location": "local",
                "settings": {
                    "roi": {"x1": 0.0, "y1": 0.45, "x2": 1.0, "y2": 1.0},
                    "event_cooldown_seconds": 45,
                },
            },
        )
        roi_policy = self.get_json("/api/model/roi-policy")["roi_policy"]
        dashboard_state = self.get_json("/api/dashboard-state")
        model_html = self.html("/model")
        developer_html = self.html("/developer")
        raw = json.dumps({"roi_policy": roi_policy, "dashboard_state": dashboard_state["model_roi_policy"]}, ensure_ascii=False)

        self.assertEqual(roi_policy["scope"], "model_roi_policy_status")
        self.assertEqual(roi_policy["normal_operator_page"], "/model")
        self.assertEqual(roi_policy["raw_json_link_visible_only_on"], "/developer")
        self.assertEqual(roi_policy["configured_camera_count"], 1)
        self.assertEqual(roi_policy["configured_cameras"][0]["camera_id"], "model-roi-cam")
        self.assertEqual(roi_policy["configured_cameras"][0]["roi_type"], "rectangle")
        self.assertEqual(roi_policy["configured_cameras"][0]["cooldown_seconds"], 45)
        self.assertTrue(roi_policy["supports"]["polygon_roi"])
        self.assertTrue(roi_policy["supports"]["yolo_normalized_xyxy"])
        self.assertEqual(dashboard_state["model_roi_policy"]["configured_camera_count"], 1)
        self.assertIn("도로 ROI 필터 상태", model_html)
        self.assertIn("<td>model-roi-cam</td><td>rectangle</td><td>45초</td>", model_html)
        self.assertIn("metadata xywh, YOLO normalized xyxy, rectangle, polygon", model_html)
        self.assertNotIn('href="/api/model/roi-policy"', model_html)
        self.assertIn('href="/api/model/roi-policy"', developer_html)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("ABC_DETECTOR_MODEL_PATH", raw)

    def test_detect_metadata_applies_polygon_roi_policy(self):
        self.post_json(
            "/api/cameras",
            {
                "camera_id": "polygon-road-cam",
                "name": "도로 다각형 ROI 테스트",
                "location": "local",
                "settings": {
                    "roi": {
                        "polygon": [
                            {"x": 0.20, "y": 0.55},
                            {"x": 0.80, "y": 0.55},
                            {"x": 1.00, "y": 1.00},
                            {"x": 0.00, "y": 1.00},
                        ]
                    }
                },
            },
        )
        outside = self.post_json(
            "/api/detect-metadata",
            {
                "camera_id": "polygon-road-cam",
                "metadata": {
                    "motion_score": 0.9,
                    "obstruction_score": 0.9,
                    "bbox": {"x": 0.42, "y": 0.20, "w": 0.10, "h": 0.10},
                },
            },
        )
        inside = self.post_json(
            "/api/detect-metadata",
            {
                "camera_id": "polygon-road-cam",
                "metadata": {
                    "motion_score": 0.9,
                    "obstruction_score": 0.9,
                    "bbox": {"x": 0.42, "y": 0.72, "w": 0.10, "h": 0.10},
                },
            },
        )
        summary = self.get_json("/api/summary")

        self.assertIsNone(outside["event"])
        self.assertEqual(outside["policy"]["status"], "filtered_outside_roi")
        self.assertEqual(outside["policy"]["roi"]["type"], "polygon")
        self.assertFalse(outside["policy"]["roi"]["matched"])
        self.assertEqual(inside["event"]["label"], "road_obstacle")
        self.assertEqual(inside["event"]["details"]["event_policy"]["roi"]["type"], "polygon")
        self.assertTrue(inside["event"]["details"]["event_policy"]["roi"]["matched"])
        self.assertEqual(summary["event_count"], 1)

    def test_detect_metadata_accepts_yolo_normalized_xyxy_for_roi_policy(self):
        self.post_json(
            "/api/cameras",
            {
                "camera_id": "yolo-roi-cam",
                "name": "YOLO ROI 테스트",
                "location": "local",
                "settings": {"roi": {"x1": 0.0, "y1": 0.5, "x2": 1.0, "y2": 1.0}},
            },
        )
        outside = self.post_json(
            "/api/detect-metadata",
            {
                "camera_id": "yolo-roi-cam",
                "metadata": {
                    "motion_score": 0.9,
                    "obstruction_score": 0.9,
                    "bbox_normalized": [0.30, 0.10, 0.50, 0.30],
                },
            },
        )
        inside = self.post_json(
            "/api/detect-metadata",
            {
                "camera_id": "yolo-roi-cam",
                "metadata": {
                    "motion_score": 0.9,
                    "obstruction_score": 0.9,
                    "bbox_normalized": {"x1": 0.30, "y1": 0.70, "x2": 0.50, "y2": 0.90},
                },
            },
        )

        self.assertIsNone(outside["event"])
        self.assertEqual(outside["policy"]["status"], "filtered_outside_roi")
        self.assertEqual(outside["policy"]["roi"]["center"], {"x": 0.4, "y": 0.2})
        self.assertEqual(inside["policy"]["status"], "emit")
        self.assertEqual(inside["event"]["label"], "road_obstacle")
        self.assertEqual(inside["event"]["details"]["event_policy"]["roi"]["center"], {"x": 0.4, "y": 0.8})

    def test_model_fallback_write_receipt_tracks_latest_safe_db_event(self):
        before = self.get_json("/api/model/fallback-write-receipt")["receipt"]
        created = self.post_json(
            "/api/detect-metadata",
            {
                "camera_id": "receipt-cam",
                "metadata": {
                    "motion_score": 0.91,
                    "obstruction_score": 0.93,
                    "camera_available": True,
                    "bbox": {"x": 0.45, "y": 0.70, "w": 0.10, "h": 0.08},
                },
            },
        )
        receipt = self.get_json("/api/model/fallback-write-receipt")["receipt"]
        dashboard_state = self.get_json("/api/dashboard-state")
        public_status = self.get_json("/api/status")
        model_html = self.html("/model")
        developer_html = self.html("/developer")
        raw = json.dumps(
            {
                "before": before,
                "created": created,
                "receipt": receipt,
                "dashboard_state_receipt": dashboard_state["model_fallback_write_receipt"],
                "public_status_receipt": public_status["model_fallback_write_receipt"],
            },
            ensure_ascii=False,
        )

        self.assertTrue(created["event_created"])
        self.assertIsNotNone(created["event"])
        self.assertTrue(receipt["receipt_available"])
        self.assertEqual(receipt["scope"], "model_fallback_write_receipt")
        self.assertEqual(receipt["normal_operator_page"], "/model")
        self.assertEqual(receipt["raw_json_link_visible_only_on"], "/developer")
        self.assertEqual(receipt["receipt"]["event_id"], created["event"]["id"])
        self.assertEqual(receipt["receipt"]["camera_id"], "receipt-cam")
        self.assertEqual(receipt["receipt"]["label"], "road_obstacle")
        self.assertEqual(receipt["receipt"]["backend_type"], "metadata_fallback")
        self.assertTrue(receipt["receipt"]["fallback_detector_active"])
        self.assertFalse(receipt["receipt"]["real_model_inference_active"])
        self.assertFalse(receipt["completion_claim_allowed"])
        self.assertFalse(receipt["privacy"]["contains_frame_pixels"])
        self.assertFalse(receipt["privacy"]["contains_model_absolute_path"])
        self.assertIn("최근 fallback DB 쓰기 영수증", model_html)
        self.assertIn("<td>카메라</td><td>receipt-cam</td>", model_html)
        self.assertIn("<td>완료 주장</td><td>아직 불가</td>", model_html)
        self.assertIn('href="/events?unresolved_only=1">이벤트/처리 workflow 열기</a>', model_html)
        self.assertIn('href="/api/model/fallback-write-receipt"', developer_html)
        self.assertNotIn('href="/api/model/fallback-write-receipt"', model_html)
        self.assertEqual(dashboard_state["model_fallback_write_receipt"]["receipt"]["event_id"], created["event"]["id"])
        self.assertEqual(public_status["model_fallback_write_receipt"]["receipt"]["event_id"], created["event"]["id"])
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("ABC_DETECTOR_MODEL_PATH", raw)
        self.assertNotIn("/home/ubuntu", raw)

    def test_signup_login_and_session_me_are_local_mock_only(self):
        signup = self.post_json(
            "/api/auth/signup",
            {"email": "admin@example.local", "password": "local-test-password", "display_name": "관리자"},
        )
        login = self.post_json(
            "/api/auth/login",
            {"email": "admin@example.local", "password": "local-test-password"},
        )
        me = self.post_json("/api/auth/me", {"session_token": login["session"]["session_token"]})
        raw = json.dumps({"signup": signup, "login": login, "me": me}, ensure_ascii=False)

        self.assertEqual(signup["user"]["email"], "admin@example.local")
        self.assertEqual(login["user"]["email"], "admin@example.local")
        self.assertEqual(me["user"]["email"], "admin@example.local")
        self.assertEqual(me["summary"], {"total": 1, "active": 1, "revoked": 0, "expired": 0})
        self.assertEqual(me["policy"]["auth_source"], "json_body_session_token")
        self.assertEqual(me["policy"]["auth_sources_accepted"], ["authorization_bearer", "json_body_session_token"])
        self.assertFalse(me["policy"]["exposes_session_tokens"])
        self.assertIn("session_token", login["session"])
        self.assertNotIn("local-test-password", raw)
        self.assertNotIn("password_hash", raw)
        self.assertEqual(signup["policy"]["local_mock_only"], True)

    def test_auth_rejects_duplicate_short_password_and_bad_login(self):
        self.post_json(
            "/api/auth/signup",
            {"email": "admin@example.local", "password": "local-test-password", "display_name": "관리자"},
        )
        duplicate = self.post_json_error(
            "/api/auth/signup",
            {"email": "admin@example.local", "password": "another-local-password"},
            expected_status=400,
        )
        short_password = self.post_json_error(
            "/api/auth/signup",
            {"email": "short@example.local", "password": "short"},
            expected_status=400,
        )
        bad_login = self.post_json_error(
            "/api/auth/login",
            {"email": "admin@example.local", "password": "wrong-password"},
            expected_status=401,
        )

        self.assertEqual(duplicate["error"], "email_already_registered")
        self.assertEqual(short_password["error"], "password_too_short")
        self.assertEqual(bad_login["error"], "invalid_credentials")

    def test_auth_bearer_me_sessions_and_logout_invalidates_token(self):
        self.post_json(
            "/api/auth/signup",
            {"email": "admin@example.local", "password": "local-test-password", "display_name": "관리자"},
        )
        login = self.post_json(
            "/api/auth/login",
            {"email": "admin@example.local", "password": "local-test-password"},
        )
        token = login["session"]["session_token"]
        bearer_headers = {"Authorization": f"Bearer {token}"}

        me = self.post_json("/api/auth/me", {}, headers=bearer_headers)
        sessions = self.post_json("/api/auth/sessions", {}, headers=bearer_headers)
        logout = self.post_json("/api/auth/logout", {}, headers=bearer_headers)
        invalid_me = self.post_json_error("/api/auth/me", {}, expected_status=401, headers=bearer_headers)
        raw = json.dumps({"me": me, "sessions": sessions, "logout": logout, "invalid_me": invalid_me}, ensure_ascii=False)

        self.assertEqual(me["user"]["email"], "admin@example.local")
        self.assertEqual(me["summary"]["active"], 1)
        self.assertEqual(me["summary"]["total"], 1)
        self.assertEqual(me["policy"]["auth_source"], "authorization_bearer")
        self.assertEqual(me["policy"]["auth_sources_accepted"], ["authorization_bearer", "json_body_session_token"])
        self.assertEqual(sessions["summary"]["active"], 1)
        self.assertEqual(sessions["summary"]["total"], 1)
        self.assertEqual(len(sessions["sessions"]), 1)
        self.assertTrue(sessions["sessions"][0]["is_current_session"])
        self.assertFalse(sessions["policy"]["exposes_session_tokens"])
        self.assertTrue(logout["revoked"])
        self.assertEqual(invalid_me["error"], "invalid_session")
        self.assertNotIn("token_hash", raw)
        self.assertNotIn(token, raw)

    def test_auth_logout_policy_is_developer_only_and_privacy_safe(self):
        policy = self.get_json("/api/auth/logout-policy")
        developer = self.html("/developer")
        session_page = self.html("/session")
        auth_page = self.html("/auth")
        dashboard = self.html("/dashboard")
        raw = json.dumps(policy, ensure_ascii=False)
        by_path = {endpoint["path"]: endpoint for endpoint in policy["endpoints"]}

        self.assertEqual(policy["scope"], "auth_logout_policy")
        self.assertEqual(policy["operator_page"], "/session")
        self.assertEqual(policy["browser_clear_page"], "/logout")
        self.assertEqual(policy["raw_json_link_visible_only_on"], "/developer")
        self.assertEqual(by_path["/api/auth/logout"]["methods"], ["POST", "DELETE"])
        self.assertEqual(by_path["/api/auth/logout-all"]["methods"], ["POST", "DELETE"])
        self.assertEqual(by_path["/api/auth/sessions/revoke"]["methods"], ["POST", "DELETE"])
        self.assertIn("authorization_bearer", by_path["/api/auth/logout"]["accepted_auth_sources"])
        self.assertIn("json_body", by_path["/api/auth/logout"]["accepted_auth_sources"])
        self.assertFalse(policy["ui_policy"]["normal_operator_pages_show_raw_json_links"])
        self.assertTrue(policy["ui_policy"]["session_page_uses_buttons"])
        self.assertTrue(policy["ui_policy"]["logout_page_clears_browser_storage"])
        self.assertFalse(policy["privacy"]["contains_session_values"])
        self.assertFalse(policy["privacy"]["contains_auth_hashes"])

        self.assertIn('href="/api/auth/logout-policy"', developer)
        self.assertNotIn('href="/api/auth/logout-policy"', session_page)
        self.assertNotIn('href="/api/auth/logout-policy"', auth_page)
        self.assertNotIn('href="/api/auth/logout-policy"', dashboard)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("session_token", raw)

    def test_auth_session_check_is_safe_for_missing_valid_and_revoked_sessions(self):
        missing = self.get_json("/api/auth/session-check")
        self.post_json(
            "/api/auth/signup",
            {"email": "admin@example.local", "password": "local-test-password", "display_name": "관리자"},
        )
        login = self.post_json(
            "/api/auth/login",
            {"email": "admin@example.local", "password": "local-test-password"},
        )
        token = login["session"]["session_token"]
        headers = {"Authorization": f"Bearer {token}"}

        valid = self.get_json("/api/auth/session-check", headers=headers)
        valid_post = self.post_json("/api/auth/session-check", {}, headers=headers)
        self.delete_json("/api/auth/logout", headers=headers)
        revoked = self.get_json("/api/auth/session-check", headers=headers)
        raw = json.dumps({"missing": missing, "valid": valid, "valid_post": valid_post, "revoked": revoked}, ensure_ascii=False)

        self.assertFalse(missing["authenticated"])
        self.assertFalse(missing["token_present"])
        self.assertEqual(missing["reason"], "missing_session_token")
        self.assertEqual(missing["reason_label"], "브라우저 세션 없음")
        self.assertEqual(missing["next_route"], "/login")
        self.assertEqual(missing["operator_message"], "로그인 필요")
        self.assertTrue(valid["authenticated"])
        self.assertTrue(valid["token_present"])
        self.assertEqual(valid["reason"], "valid_session")
        self.assertEqual(valid["reason_label"], "세션 유효")
        self.assertEqual(valid["user"]["email"], "admin@example.local")
        self.assertEqual(valid["summary"]["active"], 1)
        self.assertEqual(valid_post["authenticated"], True)
        self.assertFalse(revoked["authenticated"])
        self.assertTrue(revoked["token_present"])
        self.assertEqual(revoked["reason"], "invalid_or_expired_session")
        self.assertEqual(revoked["reason_label"], "세션 만료 또는 폐기됨")
        self.assertFalse(valid["policy"]["session_values_public"])
        self.assertFalse(valid["privacy"]["contains_session_values"])
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)
        self.assertNotIn(token, raw)

    def test_auth_logout_all_invalidates_every_active_session(self):
        self.post_json(
            "/api/auth/signup",
            {"email": "admin@example.local", "password": "local-test-password", "display_name": "관리자"},
        )
        first_login = self.post_json(
            "/api/auth/login",
            {"email": "admin@example.local", "password": "local-test-password"},
        )
        second_login = self.post_json(
            "/api/auth/login",
            {"email": "admin@example.local", "password": "local-test-password"},
        )
        first_token = first_login["session"]["session_token"]
        second_token = second_login["session"]["session_token"]

        logout_all = self.post_json("/api/auth/logout-all", {}, headers={"Authorization": f"Bearer {first_token}"})
        first_invalid = self.post_json_error("/api/auth/me", {}, expected_status=401, headers={"Authorization": f"Bearer {first_token}"})
        second_invalid = self.post_json_error("/api/auth/me", {}, expected_status=401, headers={"Authorization": f"Bearer {second_token}"})
        raw = json.dumps({"logout_all": logout_all, "first_invalid": first_invalid, "second_invalid": second_invalid}, ensure_ascii=False)

        self.assertTrue(logout_all["revoked"])
        self.assertEqual(logout_all["revoked_count"], 2)
        self.assertEqual(logout_all["summary"]["active"], 0)
        self.assertEqual(logout_all["summary"]["revoked"], 2)
        self.assertEqual(first_invalid["error"], "invalid_session")
        self.assertEqual(second_invalid["error"], "invalid_session")
        self.assertNotIn("token_hash", raw)
        self.assertNotIn(first_token, raw)
        self.assertNotIn(second_token, raw)

    def test_auth_revoke_specific_session_by_id_requires_owner_and_hides_tokens(self):
        self.post_json(
            "/api/auth/signup",
            {"email": "admin@example.local", "password": "local-test-password", "display_name": "관리자"},
        )
        self.post_json(
            "/api/auth/signup",
            {"email": "other@example.local", "password": "local-test-password", "display_name": "다른 사용자"},
        )
        first_login = self.post_json(
            "/api/auth/login",
            {"email": "admin@example.local", "password": "local-test-password"},
        )
        second_login = self.post_json(
            "/api/auth/login",
            {"email": "admin@example.local", "password": "local-test-password"},
        )
        other_login = self.post_json(
            "/api/auth/login",
            {"email": "other@example.local", "password": "local-test-password"},
        )
        first_token = first_login["session"]["session_token"]
        second_token = second_login["session"]["session_token"]
        other_token = other_login["session"]["session_token"]
        headers = {"Authorization": f"Bearer {first_token}"}

        revoked_second = self.post_json(
            "/api/auth/sessions/revoke",
            {"session_id": second_login["session"]["id"]},
            headers=headers,
        )
        other_rejected = self.post_json_error(
            "/api/auth/sessions/revoke",
            {"session_id": other_login["session"]["id"]},
            expected_status=404,
            headers=headers,
        )
        second_invalid = self.post_json_error("/api/auth/me", {}, expected_status=401, headers={"Authorization": f"Bearer {second_token}"})
        first_still_valid = self.post_json("/api/auth/me", {}, headers=headers)
        other_still_valid = self.post_json("/api/auth/me", {}, headers={"Authorization": f"Bearer {other_token}"})
        revoked_current = self.post_json(
            "/api/auth/sessions/revoke",
            {"session_id": first_login["session"]["id"]},
            headers=headers,
        )
        first_invalid = self.post_json_error("/api/auth/me", {}, expected_status=401, headers=headers)
        raw = json.dumps(
            {
                "revoked_second": revoked_second,
                "other_rejected": other_rejected,
                "second_invalid": second_invalid,
                "first_still_valid": first_still_valid,
                "other_still_valid": other_still_valid,
                "revoked_current": revoked_current,
                "first_invalid": first_invalid,
            },
            ensure_ascii=False,
        )

        self.assertTrue(revoked_second["revoked"])
        self.assertEqual(revoked_second["session_id"], second_login["session"]["id"])
        self.assertEqual(revoked_second["revoked_session_id"], second_login["session"]["id"])
        self.assertEqual(revoked_second["summary"]["active"], 1)
        self.assertEqual(revoked_second["summary"]["revoked"], 1)
        self.assertEqual(other_rejected["error"], "session_not_found_or_inactive")
        self.assertEqual(second_invalid["error"], "invalid_session")
        self.assertEqual(first_still_valid["user"]["email"], "admin@example.local")
        self.assertEqual(first_still_valid["summary"]["active"], 1)
        self.assertEqual(other_still_valid["user"]["email"], "other@example.local")
        self.assertTrue(revoked_current["revoked"])
        self.assertEqual(revoked_current["revoked_session_id"], first_login["session"]["id"])
        self.assertEqual(revoked_current["summary"]["active"], 0)
        self.assertEqual(first_invalid["error"], "invalid_session")
        self.assertNotIn("token_hash", raw)
        self.assertNotIn(first_token, raw)
        self.assertNotIn(second_token, raw)
        self.assertNotIn(other_token, raw)

    def test_auth_delete_logout_and_session_revoke_use_bearer_without_token_leak(self):
        self.post_json(
            "/api/auth/signup",
            {"email": "admin@example.local", "password": "local-test-password", "display_name": "관리자"},
        )
        self.post_json(
            "/api/auth/signup",
            {"email": "other@example.local", "password": "local-test-password", "display_name": "다른 사용자"},
        )
        first_login = self.post_json(
            "/api/auth/login",
            {"email": "admin@example.local", "password": "local-test-password"},
        )
        second_login = self.post_json(
            "/api/auth/login",
            {"email": "admin@example.local", "password": "local-test-password"},
        )
        other_login = self.post_json(
            "/api/auth/login",
            {"email": "other@example.local", "password": "local-test-password"},
        )
        first_token = first_login["session"]["session_token"]
        second_token = second_login["session"]["session_token"]
        other_token = other_login["session"]["session_token"]
        first_headers = {"Authorization": f"Bearer {first_token}"}

        missing_bearer = self.delete_json_error("/api/auth/logout", expected_status=401)
        revoked_second = self.delete_json(
            f"/api/auth/sessions/revoke?session_id={second_login['session']['id']}",
            headers=first_headers,
        )
        other_rejected = self.delete_json_error(
            f"/api/auth/sessions/revoke?session_id={other_login['session']['id']}",
            expected_status=404,
            headers=first_headers,
        )
        second_invalid = self.get_json_error("/api/auth/me", expected_status=401, headers={"Authorization": f"Bearer {second_token}"})
        current_revoked = self.delete_json("/api/auth/logout", headers=first_headers)
        first_invalid = self.get_json_error("/api/auth/me", expected_status=401, headers=first_headers)
        other_still_valid = self.get_json("/api/auth/me", headers={"Authorization": f"Bearer {other_token}"})
        raw = json.dumps(
            {
                "missing_bearer": missing_bearer,
                "revoked_second": revoked_second,
                "other_rejected": other_rejected,
                "second_invalid": second_invalid,
                "current_revoked": current_revoked,
                "first_invalid": first_invalid,
                "other_still_valid": other_still_valid,
            },
            ensure_ascii=False,
        )

        self.assertEqual(missing_bearer["error"], "invalid_session")
        self.assertTrue(revoked_second["revoked"])
        self.assertEqual(revoked_second["session_id"], second_login["session"]["id"])
        self.assertEqual(revoked_second["revoked_session_id"], second_login["session"]["id"])
        self.assertEqual(revoked_second["summary"]["active"], 1)
        self.assertEqual(revoked_second["summary"]["revoked"], 1)
        self.assertEqual(revoked_second["policy"]["auth_source"], "authorization_bearer")
        self.assertEqual(other_rejected["error"], "session_not_found_or_inactive")
        self.assertEqual(second_invalid["error"], "invalid_session")
        self.assertTrue(current_revoked["revoked"])
        self.assertEqual(current_revoked["policy"]["auth_source"], "authorization_bearer")
        self.assertEqual(first_invalid["error"], "invalid_session")
        self.assertEqual(other_still_valid["user"]["email"], "other@example.local")
        self.assertEqual(other_still_valid["summary"]["active"], 1)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn(first_token, raw)
        self.assertNotIn(second_token, raw)
        self.assertNotIn(other_token, raw)

    def test_auth_delete_logout_all_revokes_only_authenticated_users_sessions(self):
        self.post_json(
            "/api/auth/signup",
            {"email": "admin@example.local", "password": "local-test-password", "display_name": "관리자"},
        )
        self.post_json(
            "/api/auth/signup",
            {"email": "other@example.local", "password": "local-test-password", "display_name": "다른 사용자"},
        )
        first_login = self.post_json(
            "/api/auth/login",
            {"email": "admin@example.local", "password": "local-test-password"},
        )
        second_login = self.post_json(
            "/api/auth/login",
            {"email": "admin@example.local", "password": "local-test-password"},
        )
        other_login = self.post_json(
            "/api/auth/login",
            {"email": "other@example.local", "password": "local-test-password"},
        )
        first_token = first_login["session"]["session_token"]
        second_token = second_login["session"]["session_token"]
        other_token = other_login["session"]["session_token"]

        missing_bearer = self.delete_json_error("/api/auth/logout-all", expected_status=401)
        logout_all = self.delete_json("/api/auth/logout-all", headers={"Authorization": f"Bearer {first_token}"})
        first_invalid = self.get_json_error("/api/auth/me", expected_status=401, headers={"Authorization": f"Bearer {first_token}"})
        second_invalid = self.get_json_error("/api/auth/me", expected_status=401, headers={"Authorization": f"Bearer {second_token}"})
        other_still_valid = self.get_json("/api/auth/me", headers={"Authorization": f"Bearer {other_token}"})
        raw = json.dumps(
            {
                "missing_bearer": missing_bearer,
                "logout_all": logout_all,
                "first_invalid": first_invalid,
                "second_invalid": second_invalid,
                "other_still_valid": other_still_valid,
            },
            ensure_ascii=False,
        )

        self.assertEqual(missing_bearer["error"], "invalid_session")
        self.assertTrue(logout_all["revoked"])
        self.assertEqual(logout_all["revoked_count"], 2)
        self.assertEqual(logout_all["summary"]["active"], 0)
        self.assertEqual(logout_all["summary"]["revoked"], 2)
        self.assertEqual(logout_all["policy"]["auth_source"], "authorization_bearer")
        self.assertFalse(logout_all["policy"]["exposes_session_tokens"])
        self.assertEqual(first_invalid["error"], "invalid_session")
        self.assertEqual(second_invalid["error"], "invalid_session")
        self.assertEqual(other_still_valid["user"]["email"], "other@example.local")
        self.assertNotIn("token_hash", raw)
        self.assertNotIn(first_token, raw)
        self.assertNotIn(second_token, raw)
        self.assertNotIn(other_token, raw)

    def test_auth_get_me_and_sessions_accept_bearer_without_token_leak(self):
        self.post_json(
            "/api/auth/signup",
            {"email": "admin@example.local", "password": "local-test-password", "display_name": "관리자"},
        )
        login = self.post_json(
            "/api/auth/login",
            {"email": "admin@example.local", "password": "local-test-password"},
        )
        expired_login = self.post_json(
            "/api/auth/login",
            {"email": "admin@example.local", "password": "local-test-password"},
        )
        expired_at = (datetime.now(timezone.utc) - timedelta(seconds=60)).isoformat()
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("update sessions set expires_at=? where id=?", (expired_at, expired_login["session"]["id"]))
            conn.commit()
        token = login["session"]["session_token"]
        headers = {"Authorization": f"Bearer {token}"}

        me = self.get_json("/api/auth/me", headers=headers)
        sessions = self.get_json("/api/auth/sessions", headers=headers)
        missing = self.get_json_error("/api/auth/me", expected_status=401)
        expired_rejected = self.post_json_error(
            "/api/auth/me",
            {},
            expected_status=401,
            headers={"Authorization": f"Bearer {expired_login['session']['session_token']}"},
        )
        raw = json.dumps({"me": me, "sessions": sessions, "missing": missing}, ensure_ascii=False)
        session_statuses = {session["id"]: session["status"] for session in sessions["sessions"]}
        current_markers = {session["id"]: session["is_current_session"] for session in sessions["sessions"]}

        self.assertEqual(me["user"]["email"], "admin@example.local")
        self.assertEqual(me["summary"], {"total": 2, "active": 1, "revoked": 0, "expired": 1})
        self.assertEqual(sessions["summary"], {"total": 2, "active": 1, "revoked": 0, "expired": 1})
        self.assertEqual(sessions["sessions"][0]["user_id"], me["user"]["id"])
        self.assertEqual(session_statuses[login["session"]["id"]], "active")
        self.assertEqual(session_statuses[expired_login["session"]["id"]], "expired")
        self.assertTrue(current_markers[login["session"]["id"]])
        self.assertFalse(current_markers[expired_login["session"]["id"]])
        self.assertFalse(sessions["policy"]["exposes_session_tokens"])
        self.assertEqual(missing["error"], "invalid_session")
        self.assertEqual(expired_rejected["error"], "invalid_session")
        self.assertNotIn("token_hash", raw)
        self.assertNotIn(token, raw)
        self.assertNotIn(expired_login["session"]["session_token"], raw)

    def test_auth_status_endpoint_and_dashboard_state_are_aggregate_only(self):
        self.post_json(
            "/api/auth/signup",
            {"email": "admin@example.local", "password": "local-test-password", "display_name": "관리자"},
        )
        first_login = self.post_json(
            "/api/auth/login",
            {"email": "admin@example.local", "password": "local-test-password"},
        )
        second_login = self.post_json(
            "/api/auth/login",
            {"email": "admin@example.local", "password": "local-test-password"},
        )
        self.post_json("/api/auth/logout", {}, headers={"Authorization": f"Bearer {second_login['session']['session_token']}"})

        status = self.get_json("/api/auth/status")
        state = self.get_json("/api/dashboard-state")
        raw = json.dumps({"status": status, "state": state}, ensure_ascii=False)

        self.assertEqual(status["auth"]["user_count"], 1)
        self.assertEqual(status["auth"]["session_count"], 2)
        self.assertEqual(status["auth"]["active_session_count"], 1)
        self.assertEqual(status["auth"]["revoked_session_count"], 1)
        self.assertEqual(state["auth"], status["auth"])
        self.assertFalse(status["policy"]["contains_user_identities"])
        self.assertNotIn("admin@example.local", raw)
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn(first_login["session"]["session_token"], raw)
        self.assertNotIn(second_login["session"]["session_token"], raw)

    def test_event_status_update_api_changes_dashboard_counts(self):
        created = self.post_json(
            "/api/events",
            {
                "camera_id": "laptop-cam-1",
                "label": "road_obstacle",
                "confidence": 0.9,
                "risk": "high",
                "status": "new",
                "details": {"privacy": "metadata_only_no_frame_storage"},
            },
        )
        acknowledged = self.post_json(
            "/api/events/status",
            {"event_id": created["event"]["id"], "status": "acknowledged", "note": "운영자 확인"},
        )
        history = self.get_json(f"/api/events/status-history?event_id={created['event']['id']}")
        state = self.get_json("/api/dashboard-state")
        raw = json.dumps({"acknowledged": acknowledged, "history": history, "state": state}, ensure_ascii=False)

        self.assertEqual(acknowledged["event"]["status"], "acknowledged")
        self.assertIsNotNone(acknowledged["event"]["status_updated_at"])
        self.assertIsNone(acknowledged["event"]["status_updated_by_user_id"])
        self.assertEqual(acknowledged["status_history"]["record_count"], 1)
        self.assertEqual(acknowledged["status_history"]["records"][0]["from_status"], "new")
        self.assertEqual(acknowledged["status_history"]["records"][0]["to_status"], "acknowledged")
        self.assertEqual(acknowledged["status_history"]["records"][0]["note"], "운영자 확인")
        self.assertEqual(history["records"][0]["event_id"], created["event"]["id"])
        self.assertEqual(state["event_status_history"]["record_count"], 1)
        self.assertEqual(state["summary"]["new_event_count"], 0)
        self.assertEqual(state["summary"]["event_status_counts"]["new"], 0)
        self.assertEqual(state["summary"]["event_status_counts"]["acknowledged"], 1)
        self.assertEqual(state["summary"]["event_status_counts"]["resolved"], 0)
        self.assertEqual(state["status_counts"]["acknowledged"], 1)
        self.assertNotIn("password_hash", raw)
        self.assertNotIn('"stream_url"', raw)

    def test_event_status_api_rejects_invalid_transition_and_dashboard_hides_resolved_actions(self):
        created = self.post_json(
            "/api/events",
            {
                "camera_id": "laptop-cam-1",
                "label": "road_obstacle",
                "confidence": 0.9,
                "risk": "high",
                "status": "new",
                "details": {"privacy": "metadata_only_no_frame_storage"},
            },
        )
        body = json.dumps({"event_id": created["event"]["id"], "status": "resolved"}).encode("utf-8")
        req = request.Request(
            f"http://127.0.0.1:{self.port}/api/events/status",
            data=body,
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        with self.assertRaises(HTTPError) as raised:
            request.urlopen(req, timeout=5)
        self.assertEqual(raised.exception.code, 409)

        acknowledged = self.post_json(
            "/api/events/status",
            {"event_id": created["event"]["id"], "status": "acknowledged"},
        )
        resolved = self.post_json(
            "/api/events/status",
            {"event_id": created["event"]["id"], "status": "resolved"},
        )
        with request.urlopen(f"http://127.0.0.1:{self.port}/events", timeout=5) as resp:
            html = resp.read().decode("utf-8")

        self.assertEqual(acknowledged["policy"]["transition"], "new->acknowledged")
        self.assertEqual(resolved["policy"]["transition"], "acknowledged->resolved")
        self.assertEqual(self.get_json("/api/summary")["event_status_counts"]["resolved"], 1)
        self.assertIn("이벤트/처리 workflow", html)
        self.assertIn("처리 완료", html)

    def test_event_status_update_with_bearer_records_safe_actor_audit(self):
        self.post_json(
            "/api/auth/signup",
            {"email": "admin@example.local", "password": "local-test-password", "display_name": "관리자"},
        )
        login = self.post_json(
            "/api/auth/login",
            {"email": "admin@example.local", "password": "local-test-password"},
        )
        created = self.post_json(
            "/api/events",
            {
                "camera_id": "laptop-cam-1",
                "label": "road_obstacle",
                "confidence": 0.9,
                "risk": "high",
                "status": "new",
                "details": {
                    "privacy": "metadata_only_no_frame_storage",
                    "private_path": "/home/jjy_laptop/private/frame.jpg",
                },
            },
        )
        token = login["session"]["session_token"]
        headers = {"Authorization": f"Bearer {token}"}

        acknowledged = self.post_json(
            "/api/events/status",
            {"event_id": created["event"]["id"], "status": "acknowledged"},
            headers=headers,
        )
        history = self.get_json(f"/api/events/status-history?event_id={created['event']['id']}&limit=5")
        missing_history = self.get_json_error("/api/events/status-history?event_id=999999", expected_status=404)
        state = self.get_json("/api/dashboard-state")
        listed = next(event for event in state["events"] if event["id"] == created["event"]["id"])
        raw = json.dumps({"acknowledged": acknowledged, "history": history, "missing": missing_history, "state": state}, ensure_ascii=False)

        self.assertEqual(acknowledged["event"]["status"], "acknowledged")
        self.assertEqual(acknowledged["event"]["status_updated_by_user_id"], login["user"]["id"])
        self.assertIsNotNone(acknowledged["event"]["status_updated_at"])
        self.assertTrue(acknowledged["policy"]["actor_authenticated"])
        self.assertEqual(acknowledged["policy"]["actor_user_id"], login["user"]["id"])
        self.assertEqual(history["records"][0]["actor_user_id"], login["user"]["id"])
        self.assertEqual(history["records"][0]["from_status"], "new")
        self.assertEqual(history["records"][0]["to_status"], "acknowledged")
        self.assertFalse(history["privacy"]["contains_user_emails"])
        self.assertFalse(history["privacy"]["contains_session_tokens"])
        self.assertEqual(missing_history["error"], "event_not_found")
        self.assertEqual(listed["status_updated_by_user_id"], login["user"]["id"])
        self.assertIsNotNone(listed["status_updated_at"])
        self.assertNotIn("admin@example.local", raw)
        self.assertNotIn(token, raw)
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("/home/jjy_laptop/private", raw)

    def test_event_status_update_rejects_invalid_bearer_token(self):
        created = self.post_json(
            "/api/events",
            {
                "camera_id": "laptop-cam-1",
                "label": "road_obstacle",
                "confidence": 0.9,
                "risk": "high",
                "status": "new",
                "details": {"privacy": "metadata_only_no_frame_storage"},
            },
        )

        rejected = self.post_json_error(
            "/api/events/status",
            {"event_id": created["event"]["id"], "status": "acknowledged"},
            expected_status=401,
            headers={"Authorization": "Bearer invalid-token"},
        )
        summary = self.get_json("/api/summary")

        self.assertEqual(rejected["error"], "invalid_session")
        self.assertEqual(summary["event_status_counts"]["new"], 1)


class CameraSenderTests(unittest.TestCase):
    def test_camera_sender_defaults_match_server_primary_camera(self):
        from scripts import camera_sender

        args = camera_sender.build_parser().parse_args(["--dry-run"])
        config = camera_sender.build_config(args)
        actions = camera_sender.selected_actions(args)

        self.assertEqual(config.camera_id, "laptop-cam-1")
        self.assertEqual(config.name, "노트북 카메라")
        self.assertEqual(config.server_url, "http://127.0.0.1:9620")
        self.assertTrue(actions["register"])

    def test_camera_sender_explicit_actions_are_metadata_only(self):
        from scripts.camera_sender import build_parser, metadata_payload, selected_actions

        parser = build_parser()
        args = parser.parse_args([
            "--register",
            "--heartbeat",
            "--detect-metadata",
            "--motion-score",
            "0.62",
            "--obstruction-score",
            "0.87",
            "--dry-run",
        ])
        actions = selected_actions(args)
        metadata = metadata_payload(args, {"available": "not_probed"})
        raw = json.dumps({"actions": actions, "metadata": metadata}, ensure_ascii=False)

        self.assertTrue(actions["register"])
        self.assertTrue(actions["heartbeat"])
        self.assertTrue(actions["detect_metadata"])
        self.assertFalse(actions["capture_frame"])
        self.assertEqual(metadata["privacy"], "metadata_only_no_frame_storage")
        self.assertEqual(metadata["source"], "camera_sender_cli_metadata_only")
        self.assertNotIn("frame_saved", raw.lower())
        self.assertNotIn("clip", raw.lower())

    def test_camera_sender_dev_camera_check_runs_one_camera_capture_report_flow(self):
        from scripts import camera_sender

        args = camera_sender.build_parser().parse_args([
            "--server-url",
            "http://127.0.0.1:9620",
            "--camera-id",
            "laptop-cam-1",
            "--dev-camera-check",
        ])
        calls = []

        def fake_probe_camera(device_index):
            return {"available": True, "width": 640, "height": 480, "fps": 30.0, "frame_saved": False}

        def fake_capture_camera_frame(*, device_index, camera_id, capture_dir):
            return {
                "available": True,
                "captured": True,
                "frame_saved": True,
                "frame_path": "/home/jjy_laptop/hrd/ABC_ROAD_CCTV_PROJECT/local_storage/camera_frames/private.jpg",
                "capture_dir": "/home/jjy_laptop/hrd/ABC_ROAD_CCTV_PROJECT/local_storage/camera_frames",
                "manifest": {"file_name": "private.jpg", "size_bytes": 123},
            }

        def fake_post_json(server_url, path, payload, timeout=5.0):
            calls.append((server_url, path, payload, timeout))
            return {"ok": True, "path": path}

        def fake_get_json(server_url, path, timeout=5.0):
            self.assertEqual(path, "/api/cameras/config?camera_id=laptop-cam-1")
            return {
                "camera_config": {
                    "camera_id": "laptop-cam-1",
                    "heartbeat_interval_seconds": 11,
                    "settings": {
                        "fps": 5,
                        "confidence_threshold": 0.68,
                        "event_cooldown_seconds": 21,
                        "roi": {"x1": 0.0, "y1": 0.45, "x2": 1.0, "y2": 1.0},
                        "stream_url": "http://127.0.0.1/private",
                    },
                }
            }

        stdout = io.StringIO()
        with redirect_stdout(stdout):
            with patch("scripts.camera_sender.probe_camera", side_effect=fake_probe_camera):
                with patch("scripts.camera_sender.capture_camera_frame", side_effect=fake_capture_camera_frame):
                    with patch("scripts.camera_sender.get_json", side_effect=fake_get_json):
                        with patch("scripts.camera_sender.post_json", side_effect=fake_post_json):
                            exit_code = camera_sender.run(args)

        actions = camera_sender.selected_actions(args)
        paths = [call[1] for call in calls]
        raw_calls = json.dumps(calls, ensure_ascii=False)
        raw_runtime_calls = json.dumps(calls[1:], ensure_ascii=False)
        raw_stdout = stdout.getvalue()

        self.assertEqual(exit_code, 0)
        self.assertTrue(actions["dev_camera_check"])
        self.assertTrue(actions["register"])
        self.assertTrue(actions["probe_camera"])
        self.assertTrue(actions["capture_frame"])
        self.assertTrue(actions["probe_report"])
        self.assertTrue(actions["heartbeat"])
        self.assertTrue(actions["sync_settings"])
        self.assertEqual(paths, ["/api/cameras", "/api/cameras/heartbeat", "/api/cameras/probe-report"])
        self.assertEqual(calls[0][2]["camera_id"], "laptop-cam-1")
        self.assertEqual(calls[1][2]["metadata"]["capture"]["file_name"], "private.jpg")
        self.assertEqual(calls[1][2]["metadata"]["sender_settings"]["fps"], 5.0)
        self.assertEqual(calls[1][2]["metadata"]["sender_settings"]["confidence_threshold"], 0.68)
        self.assertEqual(calls[1][2]["metadata"]["sender_settings"]["event_cooldown_seconds"], 21.0)
        self.assertEqual(calls[1][2]["metadata"]["sender_settings"]["roi"]["y1"], 0.45)
        self.assertEqual(calls[2][2]["capture"]["file_name"], "private.jpg")
        self.assertNotIn("frame_path", raw_calls)
        self.assertNotIn("capture_dir", raw_calls)
        self.assertNotIn("stream_url", raw_runtime_calls)
        self.assertIn('"file_name": "private.jpg"', raw_stdout)
        self.assertIn('"synced": true', raw_stdout)
        self.assertNotIn("frame_path", raw_stdout)
        self.assertNotIn("capture_dir", raw_stdout)
        self.assertNotIn("stream_url", raw_stdout)
        self.assertNotIn("/home/jjy_laptop", raw_stdout)

    def test_camera_sender_dev_camera_check_continues_when_sync_settings_unavailable(self):
        from urllib.error import URLError
        from scripts import camera_sender

        args = camera_sender.build_parser().parse_args([
            "--server-url",
            "http://127.0.0.1:9620",
            "--camera-id",
            "new-local-cam",
            "--dev-camera-check",
        ])
        calls = []

        def fake_post_json(server_url, path, payload, timeout=5.0):
            calls.append((server_url, path, payload, timeout))
            return {"ok": True, "path": path}

        with redirect_stdout(io.StringIO()) as stdout:
            with patch("scripts.camera_sender.get_json", side_effect=URLError("camera config not ready")):
                with patch("scripts.camera_sender.probe_camera", return_value={"available": True, "frame_saved": False}):
                    with patch(
                        "scripts.camera_sender.capture_camera_frame",
                        return_value={"available": False, "captured": False, "frame_saved": False, "reason": "opencv_unavailable"},
                    ):
                        with patch("scripts.camera_sender.post_json", side_effect=fake_post_json):
                            exit_code = camera_sender.run(args)

        raw_calls = json.dumps(calls, ensure_ascii=False)
        raw_runtime_calls = json.dumps(calls[1:], ensure_ascii=False)
        raw_stdout = stdout.getvalue()

        self.assertEqual(exit_code, 0)
        self.assertEqual([call[1] for call in calls], ["/api/cameras", "/api/cameras/heartbeat", "/api/cameras/probe-report"])
        self.assertEqual(calls[1][2]["metadata"]["sender_settings"], {})
        self.assertIn('"synced": false', raw_stdout)
        self.assertNotIn("stream_url", raw_runtime_calls)
        self.assertNotIn("token_hash", raw_calls)

    def test_camera_sender_upload_frame_posts_pixels_only_to_frame_upload_endpoint(self):
        from scripts import camera_sender

        with tempfile.TemporaryDirectory() as tmpdir:
            frame_path = Path(tmpdir) / "private-live.jpg"
            frame_bytes = b"\xff\xd8sender-live-frame\xff\xd9"
            frame_path.write_bytes(frame_bytes)
            args = camera_sender.build_parser().parse_args([
                "--server-url",
                "http://127.0.0.1:9620",
                "--camera-id",
                "c920-laptop-usb",
                "--capture-frame",
                "--upload-frame",
            ])
            calls = []

            def fake_capture_camera_frame(*, device_index, camera_id, capture_dir):
                return {
                    "available": True,
                    "captured": True,
                    "frame_saved": True,
                    "frame_path": str(frame_path),
                    "manifest": {"file_name": "private-live.jpg", "size_bytes": len(frame_bytes), "captured_at": "2026-06-23T00:41:00+00:00"},
                }

            def fake_post_json(server_url, path, payload, timeout=5.0):
                calls.append((server_url, path, payload, timeout))
                return {"ok": True, "path": path}

            with redirect_stdout(io.StringIO()) as stdout:
                with patch("scripts.camera_sender.capture_camera_frame", side_effect=fake_capture_camera_frame):
                    with patch("scripts.camera_sender.post_json", side_effect=fake_post_json):
                        exit_code = camera_sender.run(args)

        self.assertEqual(exit_code, 0)
        self.assertTrue(camera_sender.selected_actions(args)["upload_frame"])
        self.assertEqual([call[1] for call in calls], ["/api/cctv/frame-upload"])
        upload_payload = calls[0][2]
        self.assertEqual(upload_payload["camera_id"], "c920-laptop-usb")
        self.assertEqual(upload_payload["file_name"], "private-live.jpg")
        self.assertEqual(base64.b64decode(upload_payload["image_base64"]), frame_bytes)
        raw_stdout = stdout.getvalue()
        self.assertNotIn("image_base64", raw_stdout)
        self.assertNotIn(str(frame_path), raw_stdout)

    def test_camera_sender_can_run_detect_metadata_without_forced_register(self):
        from scripts.camera_sender import build_parser, run

        args = build_parser().parse_args([
            "--server-url",
            "http://127.0.0.1:9620",
            "--camera-id",
            "sender-cam",
            "--detect-metadata",
            "--motion-score",
            "0.7",
            "--obstruction-score",
            "0.9",
        ])
        calls = []

        def fake_post_json(server_url, path, payload, timeout=5.0):
            calls.append((server_url, path, payload, timeout))
            return {"ok": True, "path": path}

        with patch("scripts.camera_sender.post_json", side_effect=fake_post_json):
            exit_code = run(args)

        self.assertEqual(exit_code, 0)
        self.assertEqual([call[1] for call in calls], ["/api/detect-metadata"])
        self.assertEqual(calls[0][2]["camera_id"], "sender-cam")
        self.assertEqual(calls[0][2]["metadata"]["privacy"], "metadata_only_no_frame_storage")

    def test_camera_sender_sync_settings_fetches_safe_config_and_applies_metadata(self):
        from scripts import camera_sender

        args = camera_sender.build_parser().parse_args([
            "--server-url",
            "http://127.0.0.1:9620",
            "--camera-id",
            "sender-sync-cam",
            "--sync-settings",
            "--detect-metadata",
            "--motion-score",
            "0.8",
        ])
        calls = []

        def fake_get_json(server_url, path, timeout=5.0):
            self.assertEqual(server_url, "http://127.0.0.1:9620")
            self.assertEqual(path, "/api/cameras/config?camera_id=sender-sync-cam")
            return {
                "camera_config": {
                    "camera_id": "sender-sync-cam",
                    "heartbeat_interval_seconds": 14,
                    "settings": {
                        "fps": 4,
                        "confidence_threshold": 0.64,
                        "event_cooldown_seconds": 22,
                        "roi": {"x1": 0.0, "y1": 0.5, "x2": 1.0, "y2": 1.0},
                    },
                }
            }

        def fake_post_json(server_url, path, payload, timeout=5.0):
            calls.append((server_url, path, payload, timeout))
            return {"ok": True}

        with patch("scripts.camera_sender.get_json", side_effect=fake_get_json):
            with patch("scripts.camera_sender.post_json", side_effect=fake_post_json):
                exit_code = camera_sender.run(args)

        metadata = calls[0][2]["metadata"]
        raw = json.dumps(metadata, ensure_ascii=False)

        self.assertEqual(exit_code, 0)
        self.assertEqual(calls[0][1], "/api/detect-metadata")
        self.assertEqual(metadata["sender_settings"]["fps"], 4.0)
        self.assertEqual(metadata["sender_settings"]["confidence_threshold"], 0.64)
        self.assertEqual(metadata["sender_settings"]["event_cooldown_seconds"], 22.0)
        self.assertEqual(metadata["sender_settings"]["roi"]["y1"], 0.5)
        self.assertNotIn("stream_url", raw)
        self.assertNotIn("/home/jjy_laptop", raw)
        self.assertNotIn("token_hash", raw)

    def test_camera_sender_sync_settings_applies_to_heartbeat_metadata(self):
        from scripts import camera_sender

        args = camera_sender.build_parser().parse_args([
            "--server-url",
            "http://127.0.0.1:9620",
            "--camera-id",
            "heartbeat-sync-cam",
            "--sync-settings",
            "--heartbeat",
        ])
        calls = []

        def fake_get_json(server_url, path, timeout=5.0):
            return {
                "camera_config": {
                    "camera_id": "heartbeat-sync-cam",
                    "heartbeat_interval_seconds": 9,
                    "settings": {
                        "fps": 6,
                        "confidence_threshold": 0.72,
                        "event_cooldown_seconds": 18,
                        "roi": {"polygon": [{"x": 0.2, "y": 0.5}, {"x": 0.8, "y": 0.5}, {"x": 0.5, "y": 1.0}]},
                        "stream_url": "http://127.0.0.1/private",
                        "private_path": "/home/jjy_laptop/private/frame.jpg",
                        "token_hash": "must-not-leak",
                    },
                }
            }

        def fake_post_json(server_url, path, payload, timeout=5.0):
            calls.append((server_url, path, payload, timeout))
            return {"ok": True}

        with patch("scripts.camera_sender.get_json", side_effect=fake_get_json):
            with patch("scripts.camera_sender.post_json", side_effect=fake_post_json):
                exit_code = camera_sender.run(args)

        payload = calls[0][2]
        raw = json.dumps(payload, ensure_ascii=False)

        self.assertEqual(exit_code, 0)
        self.assertEqual(calls[0][1], "/api/cameras/heartbeat")
        self.assertEqual(payload["metadata"]["sender_settings"]["fps"], 6.0)
        self.assertEqual(payload["metadata"]["sender_settings"]["confidence_threshold"], 0.72)
        self.assertEqual(payload["metadata"]["sender_settings"]["event_cooldown_seconds"], 18.0)
        self.assertEqual(payload["metadata"]["sender_settings"]["roi"]["polygon"][0]["x"], 0.2)
        self.assertNotIn("stream_url", raw)
        self.assertNotIn("/home/jjy_laptop/private", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("must-not-leak", raw)

    def test_camera_sender_capture_frame_requires_safe_private_storage(self):
        from scripts.camera_sender import _safe_capture_dir, build_parser, selected_actions

        with tempfile.TemporaryDirectory() as tmp:
            args = build_parser().parse_args([
                "--capture-frame",
                "--capture-dir",
                "local_storage/camera_frames",
                "--dry-run",
            ])
            actions = selected_actions(args)
            safe_dir = _safe_capture_dir(args.capture_dir)

            self.assertTrue(actions["capture_frame"])
            self.assertIn("local_storage", str(safe_dir))
            with self.assertRaises(ValueError):
                _safe_capture_dir(Path(tmp) / "outside-project")

    def test_camera_sender_capture_frame_reports_opencv_skip_without_saving_when_missing(self):
        from scripts import camera_sender

        with tempfile.TemporaryDirectory() as tmp:
            private_dir = Path(tmp)
            with patch.object(camera_sender, "ALLOWED_CAPTURE_ROOTS", (private_dir,)):
                with patch.dict("sys.modules", {"cv2": None}):
                    result = camera_sender.capture_camera_frame(
                        device_index=0,
                        camera_id="test/camera:1",
                        capture_dir=private_dir / "camera_frames",
                    )

        self.assertFalse(result["captured"])
        self.assertFalse(result["frame_saved"])
        self.assertIn("opencv_unavailable", result["reason"])
        self.assertEqual(result["privacy"], "local_private_frame_storage")

    def test_camera_sender_capture_manifest_hides_parent_path(self):
        from scripts import camera_sender

        with tempfile.TemporaryDirectory() as tmp:
            private_dir = Path(tmp)
            capture_dir = private_dir / "camera_frames"
            capture_dir.mkdir()
            frame_path = capture_dir / "camera_20260622T010000Z.jpg"
            frame_path.write_bytes(b"fake-local-frame")
            with patch.object(camera_sender, "ALLOWED_CAPTURE_ROOTS", (private_dir,)):
                record = camera_sender.write_capture_manifest(
                    capture_dir=capture_dir,
                    camera_id="camera/one",
                    frame_path=frame_path,
                    captured_at=datetime(2026, 6, 22, 1, 0, 0, tzinfo=timezone.utc),
                )

            raw = json.dumps(record, ensure_ascii=False)

        self.assertEqual(record["file_name"], frame_path.name)
        self.assertEqual(record["size_bytes"], len(b"fake-local-frame"))
        self.assertEqual(record["privacy"], "local_private_frame_storage_manifest_only")
        self.assertNotIn(str(private_dir), raw)

    def test_camera_sender_heartbeat_sends_capture_filename_without_private_paths(self):
        from scripts import camera_sender

        config = camera_sender.CameraConfig(
            camera_id="camera-private-capture",
            name="노트북 카메라",
            location="local",
            server_url="http://127.0.0.1:9620",
        )
        capture = {
            "available": True,
            "captured": True,
            "frame_saved": True,
            "frame_path": "/home/jjy_laptop/hrd/ABC_ROAD_CCTV_PROJECT/local_storage/camera_frames/private.jpg",
            "capture_dir": "/home/jjy_laptop/hrd/ABC_ROAD_CCTV_PROJECT/local_storage/camera_frames",
            "manifest": {
                "camera_id": "camera-private-capture",
                "captured_at": "2026-06-22T01:02:03+00:00",
                "file_name": "private.jpg",
                "size_bytes": 1234,
                "privacy": "local_private_frame_storage_manifest_only",
            },
            "privacy": "local_private_frame_storage",
        }
        calls = []

        def fake_post_json(server_url, path, payload, timeout=5.0):
            calls.append((server_url, path, payload, timeout))
            return {"ok": True}

        with patch("scripts.camera_sender.post_json", side_effect=fake_post_json):
            result = camera_sender.send_heartbeat_event(config, {"available": True}, capture)

        payload = calls[0][2]
        raw_payload = json.dumps(payload, ensure_ascii=False)

        self.assertEqual(result["ok"], True)
        self.assertEqual(calls[0][1], "/api/cameras/heartbeat")
        self.assertEqual(payload["metadata"]["capture"]["file_name"], "private.jpg")
        self.assertEqual(payload["metadata"]["capture"]["size_bytes"], 1234)
        self.assertEqual(payload["metadata"]["capture"]["privacy"], "metadata_only_no_private_capture_path")
        self.assertNotIn("frame_path", raw_payload)
        self.assertNotIn("capture_dir", raw_payload)
        self.assertNotIn("/home/jjy_laptop", raw_payload)

    def test_camera_sender_probe_report_sends_only_public_probe_and_capture_metadata(self):
        from scripts import camera_sender

        config = camera_sender.CameraConfig(
            camera_id="camera-probe-report",
            name="노트북 카메라",
            location="local",
            server_url="http://127.0.0.1:9620",
        )
        probe = {
            "available": True,
            "backend": "ffmpeg_directshow",
            "device_name": "Integrated Camera",
            "frame_path": "/home/jjy_laptop/private/probe.jpg",
            "width": 1280,
            "height": 720,
        }
        capture = {
            "available": True,
            "captured": True,
            "frame_saved": True,
            "frame_path": "/home/jjy_laptop/private/frame.jpg",
            "capture_dir": "/home/jjy_laptop/private",
            "manifest": {"file_name": "probe.jpg", "size_bytes": 321},
        }
        calls = []

        def fake_post_json(server_url, path, payload, timeout=5.0):
            calls.append((server_url, path, payload, timeout))
            return {"ok": True}

        with patch("scripts.camera_sender.post_json", side_effect=fake_post_json):
            result = camera_sender.send_probe_report(config, probe, capture)

        payload = calls[0][2]
        raw_payload = json.dumps(payload, ensure_ascii=False)

        self.assertEqual(result["ok"], True)
        self.assertEqual(calls[0][1], "/api/cameras/probe-report")
        self.assertEqual(payload["probe"]["backend"], "ffmpeg_directshow")
        self.assertEqual(payload["probe"]["width"], 1280)
        self.assertEqual(payload["capture"]["file_name"], "probe.jpg")
        self.assertEqual(payload["capture"]["size_bytes"], 321)
        self.assertNotIn("device_name", raw_payload)
        self.assertNotIn("frame_path", raw_payload)
        self.assertNotIn("capture_dir", raw_payload)
        self.assertNotIn("/home/jjy_laptop/private", raw_payload)

    def test_public_probe_metadata_strips_private_fields(self):
        from scripts.camera_sender import public_probe_metadata

        public = public_probe_metadata(
            {
                "available": True,
                "backend": "ffmpeg_directshow",
                "device_name": "Integrated Camera",
                "frame_path": "/tmp/private/probe.jpg",
                "stream_url": "http://127.0.0.1:9621/private",
                "fps": 30.0,
            }
        )
        raw = json.dumps(public, ensure_ascii=False)

        self.assertEqual(public["backend"], "ffmpeg_directshow")
        self.assertEqual(public["fps"], 30.0)
        self.assertEqual(public["privacy"], "metadata_only_no_private_path")
        self.assertNotIn("device_name", raw)
        self.assertNotIn("frame_path", raw)
        self.assertNotIn("stream_url", raw)
        self.assertNotIn("/tmp/private", raw)

    def test_public_capture_metadata_strips_private_capture_paths(self):
        from scripts.camera_sender import public_capture_metadata

        public = public_capture_metadata(
            {
                "available": True,
                "captured": True,
                "frame_saved": True,
                "frame_path": "/tmp/private/frame.jpg",
                "capture_dir": "/tmp/private",
                "backend": "ffmpeg_directshow",
                "manifest": {"file_name": "frame.jpg", "size_bytes": 17},
            }
        )
        raw = json.dumps(public, ensure_ascii=False)

        self.assertEqual(public["file_name"], "frame.jpg")
        self.assertEqual(public["backend"], "ffmpeg_directshow")
        self.assertEqual(public["privacy"], "metadata_only_no_private_capture_path")
        self.assertNotIn("frame_path", raw)
        self.assertNotIn("capture_dir", raw)
        self.assertNotIn("/tmp/private", raw)

    def test_windows_directshow_device_listing_is_metadata_only(self):
        import subprocess
        from scripts import camera_sender

        ffmpeg_stderr = """
[dshow @ 000001] DirectShow video devices (some may be both video and audio devices)
[dshow @ 000001]  "Integrated Camera" (video)
[dshow @ 000001]     Alternative name "@device_pnp_\\\\?\\usb#vid_1234"
[dshow @ 000001]  "Microphone Array" (audio)
"""

        def fake_runner(cmd, capture_output=True, text=True, timeout=10.0, check=False):
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr=ffmpeg_stderr)

        listing = camera_sender.list_windows_directshow_devices(runner=fake_runner)
        probe = camera_sender.probe_windows_directshow_camera(device_name="Integrated Camera", runner=fake_runner)
        raw = json.dumps({"listing": listing, "probe": probe}, ensure_ascii=False)

        self.assertTrue(listing["available"])
        self.assertEqual(listing["device_count"], 1)
        self.assertEqual(listing["devices"][0]["name"], "Integrated Camera")
        self.assertEqual(probe["backend"], "ffmpeg_directshow")
        self.assertEqual(probe["device_name"], "Integrated Camera")
        self.assertFalse(probe["frame_saved"])
        self.assertNotIn("frame_path", raw)
        self.assertNotIn("/home/jjy_laptop", raw)

    def test_windows_directshow_capture_writes_only_private_frame_and_manifest(self):
        import subprocess
        from scripts import camera_sender

        with tempfile.TemporaryDirectory() as tmp:
            private_dir = Path(tmp)
            capture_dir = private_dir / "camera_frames"

            def fake_runner(cmd, capture_output=True, text=True, timeout=20, check=False):
                Path(cmd[-1]).write_bytes(b"fake-ffmpeg-jpeg")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with patch.object(camera_sender, "ALLOWED_CAPTURE_ROOTS", (private_dir,)):
                result = camera_sender.capture_windows_directshow_frame(
                    device_name="Integrated Camera",
                    camera_id="camera/windows:1",
                    capture_dir=capture_dir,
                    timestamp=datetime(2026, 6, 22, 1, 2, 3, tzinfo=timezone.utc),
                    runner=fake_runner,
                )
                manifest_path = capture_dir / "capture_manifest.jsonl"

            raw_manifest = manifest_path.read_text(encoding="utf-8")

        self.assertTrue(result["captured"])
        self.assertTrue(result["frame_saved"])
        self.assertEqual(result["backend"], "ffmpeg_directshow")
        self.assertEqual(result["manifest"]["file_name"], "camera_windows_1_20260622T010203Z.jpg")
        self.assertIn('"file_name": "camera_windows_1_20260622T010203Z.jpg"', raw_manifest)
        self.assertNotIn(str(private_dir), json.dumps(result["manifest"], ensure_ascii=False))

    def test_camera_sender_windows_directshow_dry_run_exposes_actions(self):
        from scripts.camera_sender import build_parser, metadata_payload, selected_actions

        args = build_parser().parse_args([
            "--windows-dshow",
            "--windows-device-name",
            "Integrated Camera",
            "--probe-camera",
            "--capture-frame",
            "--capture-dir",
            "local_storage/camera_frames",
            "--detect-metadata",
            "--dry-run",
        ])
        actions = selected_actions(args)
        metadata = metadata_payload(args, {"available": True, "backend": "ffmpeg_directshow"})

        self.assertTrue(actions["windows_dshow"])
        self.assertTrue(actions["probe_camera"])
        self.assertTrue(actions["capture_frame"])
        self.assertTrue(actions["detect_metadata"])
        self.assertFalse(actions["probe_report"])
        self.assertEqual(args.windows_device_name, "Integrated Camera")
        self.assertTrue(metadata["camera_available"])
        self.assertEqual(metadata["privacy"], "metadata_only_no_frame_storage")

    def test_windows_camera_sender_wrapper_exposes_sync_settings_option(self):
        script = (Path(__file__).resolve().parents[1] / "scripts" / "start_camera_sender_windows.ps1").read_text(encoding="utf-8")

        self.assertIn("[switch]$SyncSettings", script)
        self.assertIn('if ($SyncSettings) { $ArgsList += "--sync-settings" }', script)


class EventPolicyTests(unittest.TestCase):
    def test_apply_event_policy_filters_roi_and_dedups_recent_events(self):
        outside = apply_event_policy(
            camera_settings={"roi": {"x1": 0.0, "y1": 0.5, "x2": 1.0, "y2": 1.0}},
            metadata={"bbox": {"x": 0.1, "y": 0.1, "w": 0.1, "h": 0.1}},
            label="road_obstacle",
            risk="high",
            recent_events=[],
        )
        inside = apply_event_policy(
            camera_settings={"roi": {"x1": 0.0, "y1": 0.5, "x2": 1.0, "y2": 1.0}},
            metadata={"bbox": {"x": 0.1, "y": 0.7, "w": 0.1, "h": 0.1}},
            label="road_obstacle",
            risk="high",
            recent_events=[{"camera_id": "other", "label": "road_obstacle", "risk": "high", "created_at": "2099-01-01T00:00:00+00:00"}],
        )
        duplicate = apply_event_policy(
            camera_settings={"event_cooldown_seconds": 60},
            metadata={},
            label="road_obstacle",
            risk="high",
            recent_events=[{"camera_id": "roi-cam", "label": "road_obstacle", "risk": "high", "created_at": "2099-01-01T00:00:00+00:00"}],
            camera_id="roi-cam",
        )

        self.assertFalse(outside.should_emit)
        self.assertEqual(outside.status, "filtered_outside_roi")
        self.assertTrue(inside.should_emit)
        self.assertEqual(inside.status, "emit")
        self.assertFalse(duplicate.should_emit)
        self.assertEqual(duplicate.status, "deduped_cooldown")

    def test_apply_event_policy_supports_polygon_road_roi(self):
        road_polygon = {
            "polygon": [
                [0.25, 0.55],
                [0.75, 0.55],
                [1.0, 1.0],
                [0.0, 1.0],
            ]
        }

        outside = apply_event_policy(
            camera_settings={"roi": road_polygon},
            metadata={"bbox": {"x": 0.45, "y": 0.20, "w": 0.10, "h": 0.10}},
            label="road_obstacle",
            risk="high",
            recent_events=[],
        )
        inside = apply_event_policy(
            camera_settings={"roi": road_polygon},
            metadata={"bbox": {"x": 0.45, "y": 0.75, "w": 0.10, "h": 0.10}},
            label="road_obstacle",
            risk="high",
            recent_events=[],
        )

        self.assertFalse(outside.should_emit)
        self.assertEqual(outside.status, "filtered_outside_roi")
        self.assertEqual(outside.details["roi"]["type"], "polygon")
        self.assertFalse(outside.details["roi"]["matched"])
        self.assertTrue(inside.should_emit)
        self.assertEqual(inside.details["roi"]["type"], "polygon")
        self.assertTrue(inside.details["roi"]["matched"])


class PlaceholderDetectorTests(unittest.TestCase):
    def test_detector_flags_camera_unavailable_without_frame_storage(self):
        detection = detect_from_metadata({"camera_available": False})

        self.assertTrue(detection.should_emit)
        self.assertEqual(detection.label, "camera_unavailable")
        self.assertEqual(detection.risk, "medium")
        self.assertEqual(detection.details["privacy"], "metadata_only_no_frame_storage")

    def test_detector_config_uses_env_and_skips_missing_yolo_model(self):
        from app.detector import DetectorConfig, build_detector_from_env

        with tempfile.TemporaryDirectory() as tmp:
            missing_model = str(Path(tmp) / "missing-yolo.pt")
            env = {
                "ABC_DETECTOR_MODEL_PATH": missing_model,
                "ABC_DETECTOR_CONFIDENCE_THRESHOLD": "0.73",
                "ABC_DETECTOR_FPS": "4",
            }
            detector = build_detector_from_env(env)

        self.assertEqual(detector.config.model_path, missing_model)
        self.assertEqual(detector.config.confidence_threshold, 0.73)
        self.assertEqual(detector.config.target_fps, 4.0)
        self.assertEqual(detector.status()["mode"], "yolo11_optional_cpu_with_metadata_fallback")
        self.assertEqual(detector.status()["yolo_status"], "model_missing")
        self.assertEqual(detector.status()["inference_activation"], "waiting_for_dependencies_or_model")
        self.assertFalse(detector.status()["can_attempt_real_inference"])
        self.assertEqual(detector.status()["readiness_warning"], "configured_model_file_missing")
        self.assertEqual(detector.status()["next_step"], "place_model_file_at_configured_path_or_update_config")
        self.assertEqual(detector.status()["public_state"], "model_missing")
        self.assertEqual(detector.status()["operator_status_ko"], "설정된 모델 파일 없음")
        self.assertIn("dependency_status", detector.status())
        self.assertIn("ultralytics", detector.status()["dependency_status"]["packages"])
        self.assertIn("torch", detector.status()["dependency_status"]["packages"])
        self.assertIn("opencv_cv2", detector.status()["dependency_status"]["packages"])
        self.assertIn("numpy", detector.status()["dependency_status"]["packages"])
        self.assertIn("PIL", detector.status()["dependency_status"]["packages"])
        self.assertEqual(detector.status()["dependency_status"]["required_imports"]["opencv_cv2"], "cv2")
        self.assertIn("operator_state_ko", detector.status()["dependency_status"])
        self.assertFalse(detector.status()["camera_gate_passed"])
        self.assertFalse(detector.status()["model_operator_gate"]["all_clear"])
        self.assertEqual(detector.status()["operator_gate_checklist"][-1]["key"], "camera_gate")
        self.assertTrue(detector.status()["safe_to_publish"])
        self.assertNotIn("stream_url", json.dumps(detector.status()))
        self.assertNotIn(missing_model, json.dumps(detector.status()))
        self.assertTrue(detector.detect_metadata({"obstruction_score": 0.9}).should_emit)

    def test_detector_status_reports_present_model_without_enabling_real_inference(self):
        from app.detector import build_detector_from_env

        with tempfile.TemporaryDirectory() as tmp:
            model_path = Path(tmp) / "tiny-placeholder.pt"
            model_path.write_bytes(b"placeholder")
            detector = build_detector_from_env({"ABC_DETECTOR_MODEL_PATH": str(model_path)})
            status = detector.status()
            raw = json.dumps(status, ensure_ascii=False)

        self.assertIn(status["model_status"], {"present", "dependency_missing"})
        self.assertIn(status["contract"]["model_status"], {"present", "dependency_missing"})
        self.assertEqual(status["configured_model_name"], "tiny-placeholder.pt")
        self.assertTrue(status["model_path_configured"])
        self.assertTrue(status["yolo_model_file_exists"])
        self.assertIn(status["inference_activation"], {"waiting_for_dependencies_or_model", "background_cpu_throttled_non_blocking"})
        self.assertIn(status["can_attempt_real_inference"], {False, True})
        self.assertIn(status["next_step"], {"install_ultralytics_torch_opencv_numpy_for_cpu_yolo11", "run_background_cpu_smoke_inference_and_quality_loop"})
        self.assertEqual(status["config_source"], "env")
        self.assertTrue(status["safe_to_publish"])
        self.assertTrue(status["model_path_redacted"])
        self.assertIn(status["backend_type"], {"metadata_fallback", "yolo11_cpu_optional"})
        self.assertIn(status["public_state"], {"real_inference_disabled", "real_inference_active"})
        self.assertIn(status["operator_status_ko"], {"실제 추론 비활성, metadata fallback 사용", "실제 YOLO 추론 활성"})
        self.assertFalse(status["camera_gate_passed"])
        self.assertEqual(status["operator_gate_checklist"][-1]["state_ko"], "미통과/별도 확인")
        self.assertFalse(status["contract"]["frame_paths_allowed"])
        self.assertFalse(status["contract"]["camera_streams_allowed"])
        self.assertNotIn(str(model_path.parent), raw)
        self.assertNotIn(str(model_path), raw)

    def test_detector_contract_is_metadata_only_and_privacy_safe(self):
        from app.detector import build_detector_from_env

        with tempfile.TemporaryDirectory() as tmp:
            private_model = str(Path(tmp) / "secret-model.pt")
            detector = build_detector_from_env({"ABC_DETECTOR_MODEL_PATH": private_model})
            contract = detector.status()["contract"]
            raw = json.dumps(contract, ensure_ascii=False)

        self.assertEqual(contract["version"], "yolo11-overlay-v1")
        self.assertEqual(contract["accepted_input"], "latest_jpeg_frame_bytes_background_only")
        self.assertIn("motion_score", contract["accepted_metadata_fields"])
        self.assertIn("road_obstacle", contract["emitted_labels"])
        self.assertTrue(contract["fallback_detector_active"])
        self.assertFalse(contract["real_model_ready"])
        self.assertTrue(contract["frame_bytes_allowed"])
        self.assertFalse(contract["frame_paths_allowed"])
        self.assertFalse(contract["camera_streams_allowed"])
        self.assertEqual(contract["privacy"], "api_returns_boxes_only_no_pixels_no_paths")
        self.assertNotIn(private_model, raw)
        self.assertNotIn(str(Path(private_model).parent), raw)
        self.assertNotIn("stream_url", raw)
        self.assertNotIn("token_hash", raw)

    def test_yolo_overlay_detection_filters_non_road_objects(self):
        self.assertTrue(yolo_overlay_detection_allowed("car"))
        self.assertTrue(yolo_overlay_detection_allowed("person"))
        self.assertTrue(yolo_overlay_detection_allowed("bicycle"))
        self.assertFalse(yolo_overlay_detection_allowed("laptop"))
        self.assertFalse(yolo_overlay_detection_allowed("tv"))
        self.assertFalse(yolo_overlay_detection_allowed("keyboard"))

    def test_model_readiness_summary_returns_operator_next_steps(self):
        from app.detector import model_readiness_summary

        not_configured = model_readiness_summary(
            model_path_configured=False,
            model_file_present=False,
            real_model_loader_enabled=False,
        )
        missing = model_readiness_summary(
            model_path_configured=True,
            model_file_present=False,
            real_model_loader_enabled=False,
        )
        present_disabled = model_readiness_summary(
            model_path_configured=True,
            model_file_present=True,
            real_model_loader_enabled=False,
        )
        ready = model_readiness_summary(
            model_path_configured=True,
            model_file_present=True,
            real_model_loader_enabled=True,
        )

        self.assertEqual(not_configured["readiness_warning"], "model_path_not_configured")
        self.assertEqual(not_configured["public_state"], "not_configured")
        self.assertEqual(not_configured["operator_status_ko"], "모델 경로 미설정")
        self.assertEqual(missing["readiness_warning"], "configured_model_file_missing")
        self.assertEqual(missing["public_state"], "model_missing")
        self.assertEqual(present_disabled["readiness_warning"], "real_model_loader_not_enabled")
        self.assertEqual(present_disabled["public_state"], "real_inference_disabled")
        self.assertFalse(present_disabled["can_attempt_real_inference"])
        self.assertTrue(ready["can_attempt_real_inference"])
        self.assertEqual(ready["public_state"], "real_inference_active")
        self.assertIsNone(ready["readiness_warning"])

    def test_detector_config_sanitizes_invalid_threshold_and_fps(self):
        from app.detector import DetectorConfig

        config = DetectorConfig.from_env({
            "ABC_DETECTOR_CONFIDENCE_THRESHOLD": "not-a-number",
            "ABC_DETECTOR_FPS": "0",
        })

        self.assertEqual(config.confidence_threshold, 0.55)
        self.assertEqual(config.target_fps, 1.0)


class StatusDashboardModelTests(unittest.TestCase):
    def test_9520_model_work_status_is_structured_and_privacy_safe(self):
        import scripts.status_dashboard as status_dashboard

        with tempfile.TemporaryDirectory() as tmp:
            missing_model = str(Path(tmp) / "missing-yolo11.pt")
            with patch.dict(os.environ, {"ABC_DETECTOR_MODEL_PATH": missing_model}, clear=False):
                model = status_dashboard.model_work_status()
                rendered = status_dashboard.model_card_html(model)
            raw = json.dumps(model, ensure_ascii=False)

        self.assertEqual(model["scope"], "yolo_model_safe_cpu_fallback")
        self.assertEqual(model["public_state"], "model_missing")
        self.assertEqual(model["model_status"], "missing")
        self.assertTrue(model["model_path_configured"])
        self.assertFalse(model["model_file_present"])
        self.assertIn(model["backend_type"], {"metadata_fallback", "yolo11_cpu_optional"})
        self.assertIsInstance(model["dependency_status"], dict)
        self.assertIn("all_present", model["dependency_status"])
        self.assertIn("operator_state_ko", model["dependency_status"])
        self.assertTrue(model["fallback_detector_active"])
        self.assertFalse(model["real_inference_active"])
        self.assertFalse(model["camera_gate_passed"])
        self.assertFalse(model["real_inference_claim_allowed"])
        self.assertFalse(model["completion_claim_allowed"])
        self.assertIn("완료로 주장하지 않음", model["completion_claim_ko"])
        self.assertEqual(model["next_operator_route"], "/model")
        self.assertEqual(model["next_operator_route_label_ko"], "모델 파일 확인")
        self.assertIn("raw JSON 대신 운영자가 다음에 열어야 할 9620 화면 route", model["next_operator_route_policy_ko"])
        self.assertIn(model["assignment_state_ko"], {"배정됨", "배정 기록 없음"})
        self.assertIsInstance(model["safe_assignment_constraints"], list)
        self.assertIsInstance(model["operator_gate_checklist"], list)
        checklist_by_key = {item["key"]: item for item in model["operator_gate_checklist"]}
        self.assertIn("model_path", checklist_by_key)
        self.assertIn("model_file", checklist_by_key)
        self.assertIn("real_inference", checklist_by_key)
        self.assertIn("camera_gate", checklist_by_key)
        self.assertFalse(checklist_by_key["model_file"]["ok"])
        self.assertFalse(checklist_by_key["real_inference"]["ok"])
        self.assertFalse(checklist_by_key["camera_gate"]["ok"])
        self.assertIn("카메라 게이트", model["camera_gate_note_ko"])
        self.assertIn("상태 model_missing", rendered)
        self.assertIn("CPU 의존성", rendered)
        self.assertIn("fallback 활성", rendered)
        self.assertIn("실제 추론 비활성", rendered)
        self.assertIn("<th>YOLO 게이트</th><th>상태</th><th>판정</th><th>다음 조치</th>", rendered)
        self.assertIn("<td>모델 파일 존재</td><td>없음</td><td>대기</td>", rendered)
        self.assertIn("<td>실제 YOLO 추론</td><td>비활성</td><td>대기</td>", rendered)
        self.assertIn("<td>카메라 품질 게이트</td><td>미통과/별도 확인</td><td>대기</td>", rendered)
        self.assertIn("다음 운영자 화면", rendered)
        self.assertIn('href="http://127.0.0.1:9620/model"', rendered)
        self.assertIn("모델 파일 확인", rendered)
        self.assertIn("YOLO 배정", rendered)
        self.assertIn("완료 주장", rendered)
        self.assertIn("실제 YOLO/카메라 게이트 완료로 주장하지 않음", rendered)
        self.assertNotIn(missing_model, raw)
        self.assertNotIn(str(Path(missing_model).parent), raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("password_hash", raw)


if __name__ == "__main__":
    unittest.main()
