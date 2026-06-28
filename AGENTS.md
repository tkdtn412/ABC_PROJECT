# ABC Road CCTV 0.3 작업 기준

이 저장소의 최상위 계획 기준 문서는 다음 하나입니다.

```text
사용자용_docs/plan_0_3.md
```

백그라운드 프로세서/Worker/Manager가 실제 실행 기준으로 읽는 하네스 실행 계층은 다음입니다.

```text
사용자용_docs/processor_harness/
```

`plan_0_3.md`는 사람/제품/결정 로그의 SOURCE_OF_TRUTH이고, `processor_harness/`는 그 계획에서 파생된 기계 실행용 EXECUTION_LAYER입니다. 두 문서가 충돌하면 `plan_0_3.md`가 우선이며, 프로세서는 자동 병합하지 말고 중단/보고합니다.

## 절대 원칙

- 0.2 문서/과거 ai_docs/기존 대시보드 문서는 0.3 구현 기준으로 사용하지 않습니다.
- 새 작업은 `/home/ubuntu/ABC_ROAD_CCTV_PROJECT_ver_0.3` 기준으로만 진행합니다.
- CPU 서버는 관제/API/DB 중심, GPU 서버는 영상 수신·분석·오버레이·CPU 전달 중심입니다.
- 완료 주장은 Auditor 검증 통과 후에만 합니다.
- Slack/Hermes 보고는 한국어, 간결, 사용자 조치 필요 여부 중심으로 합니다.
- 비밀값, 원본 영상, 대형 모델 파일, runtime/logs/models 산출물은 GitHub에 올리지 않습니다.

## 구현 시작 전 확인

1. `사용자용_docs/plan_0_3.md`의 D-001~D-017 결정 로그를 확인합니다.
2. `.env.example`을 기준으로 실제 `.env`를 로컬에만 만듭니다.
3. `.gitignore`가 runtime/logs/models/.env/원본영상/대형파일을 제외하는지 확인합니다.
4. `사용자용_docs/processor_harness/harness_config.json`과 `autonomous_backlog.json`을 실행 계층으로 확인합니다.
5. PostgreSQL schema/API contract/frame metadata contract를 먼저 맞춥니다.
6. 관제사 지도 메인 화면부터 구현합니다.
