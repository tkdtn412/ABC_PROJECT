# 환경/README 초안 작업

## 출처

- source_of_truth: `사용자용_docs/plan_0_3.md`
- plan_step: .gitignore / .env.example / README 초안 작성
- execution_layer: `사용자용_docs/processor_harness/`

## 실행 원칙

- 이 파일은 계획서 다음 단계를 Worker Runner가 안전하게 쪼개기 위한 중간 실행 문서다.
- 실제 코드/DB/GPU/배포 변경은 별도 task JSON과 검증을 거쳐 수행한다.
- 기존 문서와 충돌하면 `plan_0_3.md`를 우선하고 중단/보고한다.
