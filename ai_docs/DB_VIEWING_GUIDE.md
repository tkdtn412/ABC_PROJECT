# DB 직접 확인 방법

현재 로컬 MVP DB 파일:

```text
/home/ubuntu/ABC_ROAD_CCTV_PROJECT/local_storage/abc_road_cctv.db
```

주의:
- 이 파일은 SQLite DB입니다.
- 조회는 `-readonly` 또는 `mode=ro` 방식으로 실행합니다.
- `UPDATE`, `DELETE`, `DROP`, `INSERT` 같은 수정 명령은 직접 실행하지 않습니다.
- 일반 관리자 화면과 공유용 출력에는 인증 검증값, 실제 세션 토큰, 원본 stream 참조, 로컬 프레임/영상 경로를 포함하지 않습니다.

## 1. sqlite3 CLI로 테이블 목록 확인

```bash
cd /home/ubuntu/ABC_ROAD_CCTV_PROJECT
sqlite3 -readonly local_storage/abc_road_cctv.db ".tables"
```

## 2. 안전한 운영 컬럼만 조회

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

## 3. Python으로 읽기 전용 테이블/행 수 확인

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

## 4. 관리자 UI/API에서 확인

- UI: `http://127.0.0.1:9620/db-guide`
- 안전 메타데이터 API: `http://127.0.0.1:9620/api/db/inspection`

`/api/db/inspection`은 행 값 없이 테이블명, 행 수, 일반 확인용 컬럼만 반환합니다.
