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

    def test_standalone_db_erd_page_is_browser_friendly(self):
        body = status_dashboard.render_db_erd_page(status_dashboard.db_erd_snapshot()).decode("utf-8")
        self.assertIn("브라우저에서 바로 보는 사람용 화면", body)
        self.assertIn("작업 현황으로 돌아가기", body)
        self.assertIn("JSON API 열기", body)
        self.assertIn("실시간 DB ERD", body)
        self.assertNotIn("password_hash", body)
        self.assertNotIn("token_hash", body)


if __name__ == "__main__":
    unittest.main()
