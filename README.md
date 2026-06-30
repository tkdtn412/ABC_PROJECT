# ABC ROAD CCTV PROJECT ver 0.4

충청 지역 기반 CCTV 관제 시스템 ver 0.4 기준 저장소입니다.

- Canonical plan: `사용자용_docs/00_ver0.4_통합_한눈에_계획서.md`
- 작업 영역: `/home/ubuntu/ABC_ROAD_CCTV_PROJECT_ver_0.4`
- CPU/background server + GitHub가 source-of-truth입니다.
- 노트북/GPU 서버는 실행 노드이며 직접 코드/제품 DB를 수정하지 않습니다.
- 제품 DB는 초기 빈 DB입니다. 테스트/가상 운영 데이터는 제품 DB에 넣지 않습니다.
- 현재 관제 메뉴는 관제사가 직접 입력한 로컬 제품 데이터 기준으로 CCTV/이벤트/조치/관할/보고서 요약 수를 표시합니다.

## 빠른 실행
```bash
# 비밀번호는 화면/문서에 남기지 말고 프롬프트 또는 stdin으로만 입력합니다.
python3 scripts/init_login_db.py
# 자동화 환경 예: printf '%s\n' "$INITIAL_EMPLOYEE_PASSWORD" | python3 scripts/init_login_db.py --password-stdin
# 등록된 사원 계정/접속 주소 확인. 비밀번호/hash/salt 값은 출력하지 않습니다.
python3 scripts/show_login_accounts.py
python3 apps/ops_dashboard/server.py --host 0.0.0.0 --port 8000
```

## 비밀값
실제 키/비밀번호는 `.env.local`, `data/auth.db`, `harness/state.json`, `harness/runtime_nodes.json` 등 local/runtime 파일에만 둡니다. GitHub에는 올리지 않습니다. 로그인 DB 초기화 스크립트는 비밀번호 원문을 출력하거나 저장하지 않고 PBKDF2 hash와 salt만 local DB에 저장합니다.

작성 기준: 2026-06-30 03:12:45 KST
