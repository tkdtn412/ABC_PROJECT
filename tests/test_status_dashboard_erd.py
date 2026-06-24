import json
import sqlite3
import tempfile
from pathlib import Path
import unittest

from scripts import status_dashboard


class StatusDashboardErdTests(unittest.TestCase):
    def test_db_erd_snapshot_reads_live_sqlite_relationships_without_sensitive_columns(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "sample.db"
            with sqlite3.connect(db_path) as conn:
                conn.executescript(
                    """
                    create table users(
                        id integer primary key,
                        email text not null,
                        password_hash text not null
                    );
                    create table sessions(
                        id integer primary key,
                        user_id integer not null,
                        token_hash text not null,
                        foreign key(user_id) references users(id)
                    );
                    insert into users(id, email, password_hash) values(1, 'a@example.com', 'secret');
                    insert into sessions(id, user_id, token_hash) values(1, 1, 'token-secret');
                    """
                )
            erd = status_dashboard.db_erd_snapshot(db_path)
            self.assertEqual(erd["state"], "ready")
            self.assertEqual(erd["table_count"], 2)
            self.assertEqual(erd["relationship_count"], 1)
            raw = json.dumps(erd, ensure_ascii=False)
            self.assertNotIn("password_hash", raw)
            self.assertNotIn("token_hash", raw)
            rendered = status_dashboard.db_erd_html(erd)
            self.assertIn("실시간 DB ERD", rendered)
            self.assertIn("users", rendered)
            self.assertIn("sessions.user_id", rendered)
            self.assertIn("users.id", rendered)
            self.assertIn("보안 컬럼", rendered)
            self.assertNotIn("password_hash", rendered)
            self.assertNotIn("token_hash", rendered)

    def test_status_snapshot_and_html_include_db_erd_section(self):
        data = status_dashboard.status_snapshot()
        self.assertIn("db_erd", data)
        body = status_dashboard.render_html(data).decode("utf-8")
        self.assertIn("실시간 DB ERD", body)
        self.assertIn("/api/db-erd", body)
        self.assertIn("대시보드 자동 갱신 때 같이 새로 읽습니다", body)

    def test_status_dashboard_model_card_exposes_fallback_endpoint_and_next_safe_work(self):
        model = status_dashboard.model_work_status()
        body = status_dashboard.model_card_html(model)
        raw = json.dumps(model, ensure_ascii=False)

        self.assertEqual(model["scope"], "yolo_model_safe_cpu_fallback")
        self.assertEqual(model["event_generation_endpoint"], "/api/detect-metadata")
        self.assertTrue(model["fallback_event_generation_active"])
        self.assertIn(model["next_safe_work"]["key"], {"model_path_config", "model_file_present", "cpu_dependency_ready", "real_inference_smoke", "camera_quality_gate"})
        self.assertEqual(model["next_safe_work"]["route"], "/model" if model["next_safe_work"]["key"] != "camera_quality_gate" else "/cctv-live")
        self.assertFalse(model["completion_claim_allowed"])
        self.assertIn("fallback 이벤트 경로", body)
        self.assertIn("<code>/api/detect-metadata</code>", body)
        self.assertIn("다음 안전 작업", body)
        self.assertIn("실제 YOLO/카메라 게이트 완료로 주장하지 않음", body)
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("token_hash", raw)
        self.assertNotIn("local_storage", raw)

    def test_standalone_db_erd_page_is_browser_friendly(self):
        body = status_dashboard.render_db_erd_page(status_dashboard.db_erd_snapshot()).decode("utf-8")
        self.assertIn("브라우저에서 바로 보는 사람용 화면", body)
        self.assertIn("작업 현황으로 돌아가기", body)
        self.assertIn("JSON API 열기", body)
        self.assertIn("실시간 DB ERD", body)
        self.assertNotIn("password_hash", body)
        self.assertNotIn("token_hash", body)

    def test_integrated_worker_roles_are_interpreted_without_offline_failure(self):
        workers = {
            "dashboardworker": {"state": "offline", "task": "별도 장기 프로세스 없음"},
            "qaworker": {"state": "idle", "task": "별도 장기 프로세스 없음"},
            "visionworker": {"state": "standby", "task": "별도 장기 프로세스 없음"},
        }
        cards = status_dashboard.worker_cards(workers, include_low_signal=True)
        summary = status_dashboard.integrated_role_interpretation(workers, cards)
        rendered = status_dashboard.integrated_role_interpretation_html(summary)
        roles = {role["name"]: role for role in summary["roles"]}

        self.assertEqual(summary["scope"], "integrated_virtual_worker_roles")
        self.assertEqual(roles["dashboardworker"]["interpreted_state_label_ko"], "통합 작업에 포함")
        self.assertEqual(roles["qaworker"]["interpreted_state_label_ko"], "자동 검증에 포함")
        self.assertTrue(roles["dashboardworker"]["low_signal_state"])
        self.assertIn("별도 장기 프로세스가 없어도 오프라인 실패로 표시하지 않습니다.", rendered)
        self.assertIn("<td>dashboardworker</td><td>별도 프로세스 없음</td><td>통합 작업에 포함</td>", rendered)
        self.assertIn("<td>qaworker</td><td>대기</td><td>자동 검증에 포함</td>", rendered)

    def test_integrated_worker_roles_remain_visible_when_low_signal_cards_are_hidden(self):
        workers = {
            "dashboardworker": {"state": "offline", "task": "별도 장기 프로세스 없음"},
            "qaworker": {"state": "idle", "task": "별도 장기 프로세스 없음"},
            "visionworker": {"state": "standby", "task": "별도 장기 프로세스 없음"},
        }
        visible_cards = status_dashboard.worker_cards(workers, include_low_signal=False)
        summary = status_dashboard.integrated_role_interpretation(workers, visible_cards)
        body = status_dashboard.render_html(
            {
                "generated_at_display": "2026/06/24 00:00:00",
                "project": {},
                "feature_worker": {},
                "workers": workers,
                "worker_cards": visible_cards,
                "integrated_role_interpretation": summary,
                "process_details": [],
                "camera_gate": {},
                "model": status_dashboard.model_work_status(),
                "db_erd": {"state": "missing", "tables": [], "relationships": []},
                "ports": {},
                "cost": {},
                "codex": {},
                "timeline": [],
            }
        ).decode("utf-8")

        self.assertEqual(visible_cards, [])
        self.assertIn("dashboardworker와 qaworker는 별도 장기 프로세스가 없더라도 오프라인 실패가 아닙니다.", body)
        self.assertIn("<td>dashboardworker</td><td>별도 프로세스 없음</td><td>통합 작업에 포함</td>", body)
        self.assertIn("<td>qaworker</td><td>대기</td><td>자동 검증에 포함</td>", body)


if __name__ == "__main__":
    unittest.main()
