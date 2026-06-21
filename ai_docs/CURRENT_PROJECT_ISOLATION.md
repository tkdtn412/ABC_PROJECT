# 현재 프로젝트/기존 하네스 분리 기준

## Canonical current project

```text
/home/jjy_laptop/hrd/ABC_PROJECT/project_file
```

현재 진행 중인 앱, mock API, 모바일 대시보드, 테스트, runtime, logs, background harness는 모두 이 경로만 사용한다.

## Legacy harness path — exclude by default

```text
/home/jjy_laptop/hrd/ABC_ROAD_CCTV_PROJECT
```

이 경로는 기존 하네스/문서/상태 파일 잔재로 취급한다. 사용자가 명시적으로 요청하지 않는 한 다음을 하지 않는다.

- 여기서 background processor 시작 금지
- 여기서 status dashboard 시작 금지
- 여기서 cloudflared tunnel 시작 금지
- 여기서 cron workdir 설정 금지
- 여기서 앱 코드 수정/커밋 금지

## Clean start command

현재 프로젝트 전용 하네스를 새로 시작할 때만 다음을 사용한다.

```bash
cd /home/jjy_laptop/hrd/ABC_PROJECT/project_file
bash scripts/start_current_project_harness.sh
```

## Current-only local endpoints

```text
http://127.0.0.1:9510/project  # 현재 앱 대시보드
http://127.0.0.1:9510/hermes   # 현재 앱의 Hermes 현황 화면
http://127.0.0.1:9520/         # 현재 프로젝트 전용 harness 상태 대시보드
```

## Verification

```bash
python3 -m py_compile scripts/background_processor.py scripts/status_dashboard.py mock_api/server.py
bash -n scripts/start_current_project_harness.sh
python3 scripts/background_processor.py --once
curl -fsS http://127.0.0.1:9510/api/v1/project-status
curl -fsS http://127.0.0.1:9520/api/status
```

## 운영 원칙

- 실제 영상/프레임/개인 경로는 공개하지 않는다.
- 유료 GPU/AWS/cloud는 사용자 승인 전 사용하지 않는다.
- 기존 하네스와 섞이지 않도록 프로세스 cwd와 cron workdir를 항상 확인한다.
