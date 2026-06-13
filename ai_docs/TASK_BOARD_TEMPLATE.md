# TASK_BOARD_TEMPLATE.md — ABC_PROJECT 작업 보드 템플릿

이 문서는 나중에 Hermes Kanban 또는 수동 작업 보드를 만들 때 사용할 작업 분해 템플릿이다.

현재는 실제 task를 생성하지 않는다.

## 1. 작업 카드 기본 형식

```text
제목:
담당 프로필:
목표:
입력 자료:
작업 범위:
완료 기준:
검증 방법:
사용자 승인 필요 여부:
의존 작업:
```

## 2. 초기 작업 그래프 예시

### T0. 저장소/환경 준비
담당: devopsworker
목표:
- GitHub repo 접근 확인
- project_file Git 초기화/clone 방식 결정
- 기본 폴더 구조 생성
완료 기준:
- `git status` 가능
- README 초안 존재
- 민감정보 제외 설정 완료
사용자 승인 필요:
- SSH 인증 문제 발생 시 필요

### T1. 카메라 장치 조사
담당: visionworker
목표:
- 연결된 Logitech C920e 장치 확인
- `/dev/video*`, `/dev/v4l/by-id/` 확인
- 1대 프레임 캡처 테스트
완료 기준:
- 샘플 이미지 저장
- 사용 가능한 device path 기록
사용자 승인 필요:
- 카메라 연결/재연결 필요 시

### T2. 다중 카메라 입력 MVP
담당: visionworker
부모 작업: T1
목표:
- 2대 이상 카메라 동시 입력
- FPS 로그 출력
- reconnect 설계
완료 기준:
- 2대 동시 프레임 수집 성공
- 성능 로그 기록

### T3. 이벤트 스키마/API 초안
담당: backendworker
목표:
- 이벤트 JSON schema 정의
- SQLite DB schema 작성
- FastAPI 조회 API 작성
완료 기준:
- API 서버 실행
- 이벤트 저장/조회 테스트 통과

### T4. 대시보드 초안
담당: dashboardworker
부모 작업: T3
목표:
- Streamlit 이벤트 목록
- 카메라 상태 표시
- 모바일/태블릿/PC 반응형 화면
- 모바일에서 열 수 있는 테스트 링크 제공 방식 정리
완료 기준:
- dashboard 실행 가능
- 샘플 이벤트 표시
- 모바일 화면에서 주요 정보 확인 가능

### T5. mock 내비게이션 연동
담당: backendworker 또는 dashboardworker
부모 작업: T3
목표:
- 주변 위험 이벤트 API
- mock navigation client/page
완료 기준:
- 반경 기반 이벤트 조회 가능
- 사용자 알림 흐름 시연

### T6. 통합 테스트
담당: qaworker
부모 작업: T2, T3, T4
목표:
- 카메라 → AI → 이벤트 → API → 대시보드 흐름 검증
완료 기준:
- 테스트 결과 문서화
- FPS/지연시간 기록

### T7. 최종 문서/발표자료
담당: docsworker
부모 작업: T6
목표:
- README
- 최종 보고서
- 발표자료 초안
완료 기준:
- 비전문가용 설명 포함
- 실행 방법 포함
- 결과/한계/확장 계획 포함

## 3. 우선순위 원칙

1. 카메라 입력이 가장 먼저다.
2. API와 대시보드는 샘플 데이터로 먼저 만들 수 있다.
3. AI 모델 정확도 개선은 MVP 흐름이 완성된 뒤 진행한다.
4. 실제 내비게이션 연동은 mock으로 대체한다.
5. 실제 CCTV 연동은 MVP 이후로 미룬다.

## 4. 차단 상태 예시

worker는 다음 경우 task를 block 처리한다.

```text
[BLOCKED]
작업:
막힌 이유:
필요한 사용자 행동:
선택지:
추천:
```

예시:

```text
[BLOCKED]
작업: 카메라 2대 동시 입력 테스트
막힌 이유: 현재 1대만 연결되어 있음
필요한 사용자 행동: 두 번째 Logitech C920e 연결
선택지: 지금 연결 / 테스트 보류
추천: 지금 연결 후 최소 테스트 진행
```

## 5. manager 요약 템플릿

```text
진행 상황:
- 완료:
- 진행 중:
- 차단:

다음 작업:
- ...

사용자 확인 필요:
- ...
```
