# PROJECT_BRIEF.md — ABC_PROJECT 핵심 브리프

## 1. 프로젝트 한 줄 설명

도로 CCTV 또는 여러 대의 카메라 영상을 AI로 분석하여 도로 위 위험 요소를 찾고, 그 정보를 도로 관리 기관과 내비게이션 서비스에 제공하는 시스템을 만든다.

## 2. MVP 목표

초기 MVP는 다음을 증명하면 된다.

1. Logitech C920e 카메라 2대 이상 동시 입력
2. AI 모델로 최소 1개 위험 객체 감지
3. 감지 결과를 이벤트 JSON으로 변환
4. DB 저장
5. FastAPI로 이벤트 조회
6. Streamlit 대시보드 표시
7. mock 내비게이션 API 또는 화면으로 위험 알림 시연

## 3. 현재 리소스

하드웨어:
- Logitech C920e 계열 카메라 여러 대
- 현재 카메라 2대는 Windows 환경에 연결되어 있음. WSL에서 사용하려면 usbipd 또는 Windows/WSL 카메라 전달 방식을 확인해야 함.
- Ryzen 5 5500U / RAM 16GB / AMD Radeon 2GB급 PC 여러 대
- 저장소 약 477GB급 PC

예산:
- 수십만 원 수준

개발 도구:
- Hermes Agent
- OpenAI Codex Pro 구독 상태
- Slack 연동된 `manager` Hermes 프로필

GitHub:
- 저장소: `git@github.com:wjswpdbs7-code/ABC_PROJECT.git`
- 실제 작업 폴더: `/home/jjy_laptop/hrd/ABC_PROJECT/project_file`

주의:
- 현재 SSH remote 접근은 host key 또는 인증 확인이 필요하다.

## 4. 주요 기능

### 카메라 수집
- OpenCV로 USB 카메라 입력
- 카메라별 ID 관리
- 프레임 큐 구성
- 끊김 감지 및 재연결
- FPS/해상도 조절

### AI 감지
- YOLO 계열 경량 모델 사용
- 초기 클래스는 포트홀/도로 파손, 장애물/낙하물 중심
- 로컬 CPU 추론 우선, 학습은 클라우드 GPU 단기 사용 검토

### 이벤트 처리
- 감지 결과를 JSON 이벤트로 변환
- 같은 위치/같은 객체 중복 제거
- 위험도 계산
- 스냅샷 저장

### API
- 이벤트 등록/조회
- 카메라 상태 조회
- 주변 위험 이벤트 조회
- mock 내비게이션 연동

### 대시보드
- 카메라 상태
- 최근 이벤트
- 지도 표시
- 클래스별 통계
- 성능 지표
- 모바일/태블릿/PC에서 볼 수 있는 반응형 화면
- Slack 보고 시 바로 열 수 있는 테스트 링크 제공

## 5. 1차 감지 클래스

우선순위 1:
- pothole / road_damage
- obstacle / fallen_object
- stopped_vehicle / accident_vehicle

우선순위 2:
- wild_animal
- construction
- flooded_road / icy_road

## 6. 기술 스택

권장:
- Python
- OpenCV
- YOLO / Ultralytics 또는 ONNX Runtime
- FastAPI
- SQLite, 추후 PostgreSQL/PostGIS
- Streamlit + Folium
- Docker
- GitHub Actions는 추후

## 7. 핵심 리스크

- 실제 도로 CCTV 데이터 부족
- GPU 성능 부족
- 오탐/미탐
- 개인정보/번호판/얼굴 처리
- 내비게이션 업체 실제 연동 장벽
- USB 카메라 대역폭 및 장치 번호 변경

## 8. 권장 진행 방식

1. 문서/환경 정리
2. GitHub 저장소 연결 확인
3. 다중 카메라 입력 MVP
4. 샘플 영상/공개 데이터셋 추론
5. 이벤트 API/DB
6. 대시보드
7. mock 내비게이션
8. 테스트/보고서

지금 단계에서는 1번, 즉 문서/환경 정리까지만 수행한다.
