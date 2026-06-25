# DB / ERD 직접 확인 방법

## 현재 DB 원칙

이 프로젝트는 1차 MVP에서 SQLite로 충분합니다. 단, SQLite는 CPU 대시보드 서버의 metadata DB입니다.

SQLite에 저장할 것:

- cameras
- camera_heartbeats
- stream_health
- detection_results metadata
- events
- event_status_history
- users/sessions
- gpu_workers/camera_assignments 상태

SQLite에 저장하지 않을 것:

- 1920x1080 raw frames
- 25-30fps 연속 이미지
- long video/clip BLOB
- YOLO model files
- raw tensor
- secrets/tokens/passwords

## 서버 DB 파일

기본 서버 경로:

```text
/home/ubuntu/ABC_ROAD_CCTV_PROJECT/local_storage/abc_road_cctv.db
```

개발/노트북 경로는 checkout 위치에 따라 다음 상대 경로를 사용합니다.

```text
local_storage/abc_road_cctv.db
```

주의:

- 조회는 `-readonly` 또는 `mode=ro` 방식으로 실행합니다.
- `UPDATE`, `DELETE`, `DROP`, `INSERT` 같은 수정 명령은 직접 실행하지 않습니다.
- 운영 수정은 앱 관리자 UI/API로만 수행합니다.
- 일반 관리자 화면과 공유용 출력에는 인증 검증값, 실제 세션 토큰, 원본 stream 참조, 로컬 프레임/영상 경로를 포함하지 않습니다.

## 1. 서버 대시보드에서 read-only ERD 보기

권장 방식:

```text
http://CPU서버주소:9520/db-erd
http://CPU서버주소:9520/api/db-erd
```

또는 9620 앱 서버에 연결된 경우:

```text
http://CPU서버주소:9620/db-guide
http://CPU서버주소:9620/api/db/inspection
```

ERD/API는 서버 SQLite 파일을 열 때마다 현재 schema를 읽고, 테이블/컬럼/FK/index/row count를 표시합니다. WebSocket형 realtime DB가 아니라 on-demand live snapshot입니다.

## 2. sqlite3 CLI로 테이블 목록 확인

```bash
cd /home/ubuntu/ABC_ROAD_CCTV_PROJECT
sqlite3 -readonly local_storage/abc_road_cctv.db ".tables"
```

## 3. 안전한 운영 컬럼만 조회

카메라:

```bash
cd /home/ubuntu/ABC_ROAD_CCTV_PROJECT
sqlite3 -readonly local_storage/abc_road_cctv.db \
  "select camera_id,name,status,last_seen_at from cameras limit 20;"
```

이벤트:

```bash
cd /home/ubuntu/ABC_ROAD_CCTV_PROJECT
sqlite3 -readonly local_storage/abc_road_cctv.db \
  "select id,camera_id,label,risk,status,created_at from events order by id desc limit 20;"
```

세션 요약:

```bash
cd /home/ubuntu/ABC_ROAD_CCTV_PROJECT
sqlite3 -readonly local_storage/abc_road_cctv.db \
  "select id,user_id,created_at,expires_at,revoked_at from sessions order by id desc limit 20;"
```

GPU/카메라 assignment 테이블이 추가된 뒤:

```bash
cd /home/ubuntu/ABC_ROAD_CCTV_PROJECT
sqlite3 -readonly local_storage/abc_road_cctv.db \
  "select camera_id,worker_id,mode,active,updated_at from camera_assignments order by updated_at desc limit 20;"
```

## 4. Python으로 읽기 전용 테이블/행 수 확인

```bash
cd /home/ubuntu/ABC_ROAD_CCTV_PROJECT
python3 - <<'PY'
import sqlite3

con = sqlite3.connect('file:local_storage/abc_road_cctv.db?mode=ro', uri=True)
cur = con.cursor()
tables = [row[0] for row in cur.execute(
    "select name from sqlite_master where type='table' and name not like 'sqlite_%' order by name"
)]
for name in tables:
    row_count = cur.execute(f'select count(*) from {name}').fetchone()[0]
    print(f'{name}: {row_count} rows')
con.close()
PY
```

## 5. 외부 ERD/DB 도구

추천:

- DBeaver: SQLite/PostgreSQL 모두 지원, ERD 확인 가능.
- DB Browser for SQLite: 간단한 SQLite 확인용.
- CloudBeaver: 브라우저 DB 관리가 필요할 때. 외부 공개 시 로그인/HTTPS 필수.

Supabase/MySQL Workbench 같은 운영 경험이 필요해지면 PostgreSQL/Supabase 전환을 검토합니다. 현재 MVP에서는 SQLite + read-only ERD 대시보드가 더 단순하고 충분합니다.
