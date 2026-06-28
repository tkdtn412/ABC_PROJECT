# ABC Road CCTV — Active Agent Context

This file is intentionally minimal so Hermes/worker agents do not load stale project assumptions.

## Current source of truth

Read only these two planning documents before doing project work:

```text
사용자용_docs/0.2ver_계획서.md
사용자용_docs/사용자용_0.2ver_계획서.md
```

All older markdown docs in `ai_docs/`, `docs/`, `scripts/`, and `사용자용_docs/사용자용_프로세서별_docs/` are deprecated/removed from active context. Do not use old local-only, old dashboard, old processor, or old reporting assumptions.

## Active final principles

- Korean-first user reports.
- Final UI priority / 최종 UI 우선순위: 지도 먼저(map first) -> CCTV/event 선택 -> 지도 옆 패널(side panel)에서 live video, recent events, AI jurisdiction recommendation, and operator decision recording.
- Operator pages must not expose raw API/DB/developer route explanations.
- Sign-up is disabled for 0.2 / 회원가입 제거; login uses DB-seeded staff accounts only / DB 직원 계정으로만 로그인.
- CPU server is always open by current policy.
- GPU server use is user-controlled / GPU는 사용자 결정, max 1 hour per session / 1회 최대 1시간, and must close/open immediately on user request.
- AI inference/retraining runs on GPU; CPU can store/review detections, confidence/ROI, false-positive/false-negative feedback / 오탐·미탐, stats, and quality screens.
- Raw video storage is not implemented now / 원본 영상 저장 안 함; metadata/event/feedback only.
- Automatic recovery / 자동 복구 is max 2 attempts / 최대 2회 for the same fault before reporting.
- Slack 3-hour reports / Slack 3시간 보고 and work-status dashboard must show completed/in-progress/waiting task duration / 소요·경과 시간 in hours/minutes. User-facing time is KST.
- Do not start new processors, GPU/cloud, deploy, push, delete data, or store video without explicit user approval.

## Current cleanup state

Document cleanup is the current phase. Keep Slack/Hermes gateway running, but stop old ABC Road CCTV app/status/background processors before starting any new harness. 새 프로세서/하네스는 사용자 결정 전 시작하지 않는다.
