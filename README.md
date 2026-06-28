# ABC Road CCTV Project 0.3

0.3은 기존 0.2 구현/문서의 영향을 제거하고 처음부터 새로 구성하는 CCTV 도로 위험 관제 하네스입니다.

## 현재 기준 문서

```text
사용자용_docs/plan_0_3.md
```

## 확정 방향 요약

```text
지도 중심 관제 MVP
Manager 중심 하네스
CPU/GPU 이중 중심형
CPU: FastAPI API + React/Vite + PostgreSQL
GPU: FastAPI + GStreamer/FFmpeg/OpenCV + YOLO11
영상: WebRTC 우선, MJPEG fallback
검증: pytest + httpx + Playwright + frame consistency + 성능 테스트
YOLO11 분석 목표: 30fps, 최저 15~20fps 조건부 허용
```

## 주요 디렉터리

```text
apps/cpu-api/          FastAPI API 서버
apps/operator-web/     React/Vite 관제사/운영 화면
apps/gpu-worker/       GPU 영상/YOLO pipeline
packages/shared-contracts/ API/frame metadata contract
scripts/               실행/검증/백업/GitHub 반영 스크립트
tests/                 API/E2E/frame/performance 검증
사용자용_docs/         사용자 기준 계획서와 목업
runtime/               로컬 상태 파일(gitignore)
logs/                  로컬 로그(gitignore)
models/                로컬 모델 파일(gitignore)
infra/                 환경/배포 템플릿
```

## 주의

비밀값, 원본 영상, 대형 모델, runtime/logs/models 산출물은 GitHub에 올리지 않습니다.
