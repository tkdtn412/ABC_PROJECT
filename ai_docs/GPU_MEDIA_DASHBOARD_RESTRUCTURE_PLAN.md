# GPU 영상 처리 + CPU 대시보드 구조 전환 계획


## 0. 현재 확정 운영 결정

```text
개발 위치: 현재 노트북/체크아웃, 단 노트북 내부 상시 백그라운드 프로세서는 사용하지 않음
코드 반영: origin/main 직접 push
CPU 서버: 대시보드/API/SQLite/ERD/단일 Slack 제어 프로세서
Slack gateway: 서버 측 소통/제어 용도 프로세서 하나만 사용
GPU 서버: 비용 때문에 만들어두되 closed/stopped, 사용자가 열고 정보를 주면 즉시 시작
목표: 최소 2대 카메라, 1920x1080, 25-30fps, YOLO 분석/오버레이/metadata 경로 준비
DB: SQLite metadata DB 유지, raw frame/video 저장 금지
```

이 문서가 `ai_docs` 안의 GPU/CPU/대시보드 구조 기준 문서다. 다른 문서가 local-only, no-dashboard, feature-branch/PR 기본, 다중 Slack gateway, SQLite 영상 저장을 암시하면 이 섹션 기준으로 정정한다.

---

## 1. 목표

현재 프로젝트의 목표는 단순 테스트용 CCTV 송출 구조에서 실제 관제 시스템에 가까운 구조로 전환하는 것이다.

핵심 목표:

```text
카메라/현장 PC
→ GPU/미디어 서버
→ 영상 수신, 분석, 오버레이 생성
→ CPU 대시보드/API 서버
→ 사용자 관제 화면
```

최종적으로는 다음 상태를 목표로 한다.

```text
1. 실제 카메라 영상이 안정적으로 들어온다.
2. GPU 서버가 영상을 분석하고 오버레이를 생성한다.
3. CPU 서버는 대시보드, DB, 이벤트, 사용자 관리를 담당한다.
4. 사용자는 대시보드에서 오버레이 영상과 위험 이벤트를 확인한다.
5. GPU가 꺼져도 구조적으로 원본 영상/상태 표시와 AI offline 표시가 가능하도록 확장한다.
```

---

## 2. 현재 구조 요약

현재 카메라 송출 구조는 개발/MVP 테스트용에 가깝다.

```text
노트북 C920
→ c920_frame_uploader.py
→ CPU 서버 /api/cctv/frame-upload
→ CPU 서버 대시보드
→ 사용자
```

현재 방식의 특징:

```text
- Python sender가 JPEG 프레임을 HTTP POST로 전송한다.
- CPU 서버가 프레임 수신과 대시보드 표시를 함께 담당한다.
- 빠른 MVP 검증에는 좋다.
- 실제 관제형 RTSP/SRT/VMS 구조와는 다르다.
- 다중 카메라, 장시간 운영, 오버레이 싱크에는 한계가 있다.
```

현재 방식에서 안정적인 sender 기준 파일:

```text
scripts/c920_frame_uploader.py
```

---

## 3. 목표 구조

1차 전환 목표 구조:

```text
[카메라 노트북/현장 PC]
- C920 또는 현장 카메라 연결
- ffmpeg 또는 sender 실행
- GPU 서버로 영상 전송

        ↓

[GPU/미디어 서버]
- 영상 수신
- 디코딩
- YOLO 분석
- bbox/class/confidence 생성
- 오버레이 프레임 생성
- overlay stream 제공
- detection/event metadata를 CPU 서버로 전송

        ↓

[CPU 대시보드/API 서버]
- 사용자 화면 제공
- 카메라 목록 관리
- 이벤트 DB 저장
- 운영자 확인/조치 상태 관리
- GPU 서버 상태 표시
- overlay stream URL을 대시보드에 연결

        ↓

[사용자 브라우저]
- 오버레이 영상 확인
- 위험 이벤트 확인
- 운영자 조치 수행
```

핵심 역할 분리:

```text
GPU 서버 = 영상 전반, 분석, 오버레이
CPU 서버 = 대시보드, API, DB, 이벤트, 사용자 관리
```

---

## 4. 왜 이 구조가 실제 관제에 더 가까운가

실제 CCTV 관제/VMS 구조는 보통 다음과 같이 나뉜다.

```text
카메라
→ 미디어 서버/VMS/NVR
→ AI 분석 서버
→ 이벤트/API/DB 서버
→ 관제 대시보드
```

이번 프로젝트의 목표 구조는 이를 단순화한 형태다.

```text
카메라
→ GPU/미디어 서버
→ CPU 대시보드/API 서버
→ 사용자
```

장점:

```text
- 영상 처리 부하가 작은 CPU 서버에 몰리지 않는다.
- GPU 서버에서 같은 프레임에 분석과 오버레이를 수행하므로 싱크가 좋다.
- CPU 서버는 관제 시스템 본연의 역할인 이벤트/사용자/DB/화면 관리에 집중한다.
- 2대 이상 카메라 확장에 더 유리하다.
```

주의점:

```text
- GPU 서버가 영상의 중심이 되면 GPU 서버를 Stop했을 때 AI 오버레이 영상도 중단될 수 있다.
- 장기적으로는 GPU와 미디어 서버 역할을 분리하는 구조가 더 실제 운영에 가깝다.
```

장기 목표 구조:

```text
카메라
→ 별도 미디어 서버 또는 VMS
   ├→ 원본 영상 대시보드 표시
   └→ GPU AI 분석
→ CPU 이벤트/API/대시보드 서버
```

---

## 5. GPU가 없을 때의 원칙

실제 관제 구조에서는 GPU가 없어도 원본 영상은 나와야 한다.

정상 원칙:

```text
GPU 없음 = 원본 영상은 표시, AI 분석/오버레이는 offline
GPU 있음 = 원본 영상 + AI 오버레이 + 위험 이벤트 표시
```

따라서 장기 구조에서는 다음 상태를 지원해야 한다.

```text
- GPU online: overlay stream 사용
- GPU offline: 원본 stream 또는 AI offline 상태 표시
- GPU 장애: 대시보드 전체가 죽지 않고 분석 상태만 장애로 표시
```

---

## 6. 스트림 방식 변경 방향

현재 방식:

```text
JPEG 프레임을 HTTP POST
```

실제 관제형 목표 방식:

```text
RTSP / SRT / WebRTC / long-lived MJPEG / H.264 stream
```

단계별 전환:

```text
1단계: 기존 c920_frame_uploader.py를 사용하되 목적지를 GPU 서버로 변경
2단계: GPU 서버에서 수신 프레임을 YOLO 분석하고 오버레이 stream 생성
3단계: CPU 대시보드가 GPU overlay stream URL을 표시
4단계: 안정화 후 JPEG POST를 RTSP/SRT/MediaMTX 기반 구조로 전환
```

---

## 7. 2대 카메라 기준 GPU 서버 사양 방향

목표:

```text
카메라 2대
1920x1080
30fps 표시
GPU 서버 분석/오버레이
CPU 서버 대시보드
```

추천 사양:

```text
비용 절약 최소 테스트: g4dn.xlarge
권장 시작점: g5.xlarge
초기 개발/디버깅 여유: g5.2xlarge
```

현재 만들어 둔 `g5.2xlarge`는 2대 1080p30 실험에는 충분히 여유 있는 선택이다.

운영 기준:

```text
영상 표시: 카메라당 30fps
AI 분석: 처음에는 카메라당 5~10fps
오버레이: 분석 결과를 frame_id/timestamp 기준으로 적용
이벤트: 2~3프레임 이상 반복 감지 시 생성
```

중요:

```text
영상 표시 30fps와 AI 분석 30fps는 다르다.
실제 관제에서는 보통 모든 프레임을 AI 분석하지 않고 샘플링한다.
```

---

## 8. CPU 대시보드 서버 역할

현재 CPU 서버는 영상 처리 서버가 아니라 관제 관리 서버로 두는 것이 좋다.

CPU 서버가 담당할 일:

```text
- 로그인/사용자/권한 관리
- 카메라 등록/목록 관리
- 이벤트 DB 저장
- 위험 이벤트 상태 변경
- 운영자 확인/조치 화면
- GPU 서버 health/status 표시
- overlay stream URL을 대시보드에 연결
- 원본/오버레이 영상 상태 표시
```

CPU 서버가 피해야 할 일:

```text
- 다수 카메라의 1080p30 원본 프레임 직접 처리
- YOLO 추론
- 영상 디코딩/인코딩/오버레이 생성
- 다중 MJPEG 고부하 중계
```

현재 CPU 서버 사양 기준 예상:

```text
JPEG frame-upload 직접 수신: 안정적으로 1대, 많아야 2대
대시보드/API/DB/이벤트 중심: 5~10대 상태/이벤트 관리 가능
```

단, 영상 스트림 자체는 GPU/미디어 서버가 담당한다는 조건이다.

---

## 9. 에이전트가 해야 할 일: 단계별 작업

### 9-1. 현재 상태 정리

에이전트 작업:

```text
1. GitHub main 기준으로 로컬/서버 코드 상태 확인
2. 불필요한 과거 background processor 제어 md 파일 제거 상태 확인: 이 노트북 내부에서는 상시 background processor를 사용하지 않고, 필요 시 다른 CPU 서버에서만 사용
3. 현재 실행 중인 노트북/서버 프로세스 확인
4. CPU 서버 9620/9520 상태 확인
5. GPU 서버 인스턴스 상태와 접속 가능 여부 확인
```

검증:

```text
- git status
- 서버 /api/health
- 서버 /api/status
- ps/ss 프로세스 확인
- GPU nvidia-smi
```

---

### 9-2. GPU 서버 기본 검증

에이전트 작업:

```text
1. GPU 서버 SSH 접속
2. nvidia-smi 확인
3. Python/PyTorch/CUDA 확인
4. YOLO 샘플 이미지 추론 확인
5. 결과를 비용/상태와 함께 보고
```

검증 명령 예시:

```bash
nvidia-smi
python3 - <<'PY'
import torch
print('torch:', torch.__version__)
print('cuda:', torch.cuda.is_available())
print('gpu:', torch.cuda.get_device_name(0) if torch.cuda.is_available() else 'none')
PY
```

YOLO smoke:

```bash
yolo checks
yolo predict model=yolo11n.pt source='https://ultralytics.com/images/bus.jpg' imgsz=640
```

---

### 9-3. GPU 서버용 영상 수신 프로그램 만들기

에이전트 작업:

```text
1. GPU 서버에서 frame upload를 받을 최소 API 작성
2. 카메라별 latest frame 저장
3. frame_id/timestamp/camera_id 기록
4. 수신 FPS, age, dropped/duplicate 상태 계산
5. health endpoint 추가
```

초기 endpoint 예시:

```text
POST /api/cctv/frame-upload
GET  /api/cctv/live-state
GET  /api/cctv/latest.jpg?camera_id=...
GET  /api/health
```

주의:

```text
- 처음에는 기존 c920_frame_uploader.py와 호환되게 만든다.
- 이후 RTSP/SRT/MediaMTX로 전환한다.
```

---

### 9-4. GPU YOLO 분석 worker 만들기

에이전트 작업:

```text
1. latest frame을 주기적으로 가져와 YOLO 분석
2. frame_id/timestamp를 결과에 포함
3. bbox/class/confidence/inference_ms 생성
4. 위험 라벨 필터링
5. 분석 FPS를 카메라별 설정 가능하게 구성
```

초기 분석 목표:

```text
- 카메라 1대
- 1080p 입력
- AI 분석 5fps부터 시작
- YOLO11n 또는 YOLOv8n 사용
```

결과 JSON 예시:

```json
{
  "camera_id": "c920-laptop-usb",
  "frame_id": 1234,
  "captured_at": "...",
  "model": "yolo11n",
  "inference_ms": 18.5,
  "detections": [
    {
      "label": "road_obstacle",
      "confidence": 0.82,
      "bbox": [0.1, 0.2, 0.4, 0.5]
    }
  ]
}
```

---

### 9-5. GPU 오버레이 stream 만들기

에이전트 작업:

```text
1. 같은 frame_id 기준으로 detection bbox를 그림
2. OpenCV로 박스/라벨/위험도 표시
3. overlay MJPEG stream endpoint 제공
4. 카메라별 overlay URL 생성
5. overlay stream 상태와 FPS 표시
```

초기 endpoint 예시:

```text
GET /cameras/{camera_id}/overlay.mjpg
GET /api/cameras/{camera_id}/overlay-state
```

중요 원칙:

```text
현재 프레임에 최신 결과를 아무렇게나 얹지 말 것.
frame_id/timestamp 기준으로 최대한 같은 프레임 또는 허용 지연 범위 안에서 붙일 것.
```

---

### 9-6. GPU → CPU 서버 metadata/event 전송

에이전트 작업:

```text
1. GPU 서버가 분석 결과를 CPU 서버로 POST
2. CPU 서버가 detection metadata 저장
3. event_policy로 위험 이벤트 생성 여부 판단
4. 중복 이벤트/cooldown/ROI 정책 적용
5. 대시보드에서 최근 분석 결과와 이벤트 표시
```

CPU 서버 수신 endpoint 예시:

```text
POST /api/detect-metadata
POST /api/events
GET  /api/model/status
GET  /api/dashboard-state
```

전송 데이터는 privacy-safe하게 유지:

```text
- frame pixel 원문 금지
- 로컬 경로 금지
- 모델 절대경로 금지
- token/password/hash 금지
- camera_id, frame_id, label, confidence, bbox, inference_ms 중심
```

---

### 9-7. CPU 대시보드 변경

에이전트 작업:

```text
1. 카메라 설정에 overlay_stream_url 추가
2. /cctv-live가 CPU 자체 latest frame 대신 GPU overlay stream을 표시하도록 옵션화
3. GPU online/offline 상태 표시
4. AI 분석 상태, inference FPS, latency 표시
5. GPU offline 시 원본 영상/AI offline fallback 화면 표시
6. 이벤트 목록과 영상 카드 연결
```

대시보드 화면 필수 표시:

```text
- 카메라 이름/ID
- 원본 또는 오버레이 영상
- GPU 상태
- 분석 FPS
- 영상 지연
- 최근 감지 결과
- 미해결 이벤트
- 운영자 확인/해결 버튼
```

---

### 9-8. 스트림 구조 고도화

초기 구현이 안정된 뒤 진행한다.

에이전트 작업:

```text
1. MediaMTX 또는 유사 미디어 서버 도입 검토
2. C920 sender를 RTSP/SRT/WebRTC/H.264 송출 방식으로 전환
3. GPU worker가 미디어 서버 stream에서 프레임 추출
4. overlay stream도 표준 stream 방식으로 제공
5. CPU 서버는 stream URL과 이벤트만 관리
```

전환 목표:

```text
현재: JPEG HTTP POST
목표: H.264 기반 RTSP/SRT/WebRTC 또는 long-lived stream
```

---

## 10. 에이전트 검증 기준

작업 완료 주장은 반드시 실제 검증 후에만 한다.

### 카메라 송출 검증

```text
- 카메라 장치 인식 확인
- sender 프로세스 유지 확인
- 서버 수신 frame_id 증가 확인
- FPS/latency/duplicate 확인
```

### GPU 검증

```text
- nvidia-smi 정상
- torch cuda true
- YOLO sample predict 성공
- 실제 카메라 프레임 분석 성공
- inference_ms 기록
```

### 오버레이 검증

```text
- overlay stream이 브라우저/HTTP 샘플로 실제 열림
- frame_id/timestamp 기준 mismatch 확인
- bbox가 영상 위에 표시됨
- 최소 30~60초 연속 동작 확인
```

### CPU 대시보드 검증

```text
- /api/health 200
- /api/dashboard-state 200
- /cctv-live 200
- GPU 상태 표시
- overlay URL 표시
- 이벤트 생성/확인/해결 workflow 확인
```

### 통합 검증

```text
카메라 → GPU 수신 → YOLO 분석 → 오버레이 생성 → CPU 대시보드 표시 → 이벤트 DB 저장
```

이 전체 흐름이 실제로 동작해야 완료로 보고한다.

---

## 11. 진행 순서 요약

에이전트는 아래 순서로 진행한다.

```text
1. 현재 GitHub main 및 서버 상태 정리
2. GPU 서버 CUDA/YOLO 기본 검증
3. GPU 서버에 frame-upload 호환 수신 API 작성
4. 기존 c920_frame_uploader.py 목적지를 GPU 서버로 바꿔 1대 수신 테스트
5. GPU YOLO 분석 worker 작성
6. GPU overlay stream endpoint 작성
7. CPU 서버가 GPU overlay stream을 대시보드에 표시하도록 수정
8. GPU 분석 결과를 CPU 서버 이벤트 API로 전송
9. 1대 1080p30 표시 + 5~10fps 분석 안정화
10. 2대 카메라 입력 테스트
11. JPEG POST에서 RTSP/SRT/MediaMTX 구조로 고도화
12. 다중 카메라 등록/조회/지도 선택 UI를 관제사 중심으로 정리
13. 관제사에게 필요 없는 메뉴, raw API, 개발자 설명, 중복 상태 정보를 운영 화면에서 제거
```

---

## 12. 다중 카메라 등록/조회 구조

2대 이상의 카메라를 계속 추가할 수 있는 구조를 기본 전제로 한다.

핵심 원칙:

```text
- 카메라는 고정 개수로 하드코딩하지 않는다.
- camera_id, 위치, 이름, 상태, stream URL, GPU 분석 설정을 DB/config 기반으로 관리한다.
- 대시보드 화면은 등록된 카메라 목록을 조회해 동적으로 구성한다.
- 실시간 영상은 전체를 한 번에 무조건 띄우는 방식이 아니라, 특정 카메라를 선택해 열람하는 방식을 기본으로 한다.
```

### 12-1. 카메라 등록 정보

카메라 등록 시 최소 필드:

```text
camera_id            고유 ID, 예: cctv-cheongju-osong-001
name                 관제사가 보는 카메라 이름
region               시/도 또는 권역
city                 시/군/구
address              상세 위치
latitude             지도 표시용 위도
longitude            지도 표시용 경도
install_direction    설치 방향 또는 바라보는 방향
camera_type          C920, RTSP CCTV, IP camera 등
stream_source_type   frame_upload, rtsp, srt, webrtc, mjpeg 등
source_stream_url    원본 입력 주소 또는 sender 식별자
overlay_stream_url   GPU 서버가 생성한 오버레이 영상 주소
gpu_worker_id        담당 GPU worker 또는 분석 서버
status               online, offline, stale, maintenance
enabled              사용 여부
created_at
updated_at
```

운영 화면에 바로 노출할 필드:

```text
- 카메라 이름
- 카메라 ID
- 위치
- 현재 상태
- 최근 프레임 시간
- 영상 열람 버튼
- 최근 위험 이벤트 수
```

운영 화면에서 숨길 필드:

```text
- 내부 stream 원문 URL
- 서버 로컬 경로
- raw JSON
- DB 직접 명령
- 토큰/인증값
- 모델 절대경로
```

### 12-2. 카메라 등록/수정 API

에이전트는 다중 카메라를 위해 아래 API 계약을 구현해야 한다.

```text
GET    /api/cameras
POST   /api/cameras
GET    /api/cameras/{camera_id}
PATCH  /api/cameras/{camera_id}
POST   /api/cameras/{camera_id}/disable
POST   /api/cameras/{camera_id}/enable
GET    /api/cameras/{camera_id}/live-state
GET    /api/cameras/{camera_id}/events
```

주의:

```text
- 삭제는 물리 삭제보다 disable/maintenance 상태 전환을 우선한다.
- 이벤트 이력이 있는 카메라는 쉽게 삭제하지 않는다.
- camera_id 변경은 참조 무결성을 깨므로 금지하거나 별도 migration으로만 처리한다.
```

### 12-3. 실시간 영상 열람 방식

관제 화면은 모든 카메라의 1080p30 영상을 한 화면에 계속 띄우는 구조를 기본값으로 하지 않는다.

기본 열람 방식:

```text
1. 카메라 목록, 검색, 지도에서 카메라 선택
2. 선택된 카메라의 실시간 영상 열람
3. 같은 화면에서 현재 상태와 최근 이벤트 표시
4. 필요 시 다른 카메라로 전환
```

화면 구성:

```text
상단: 현재 선택 카메라 이름, 위치, 상태
중앙: 실시간 원본/오버레이 영상
우측 또는 하단: 최근 이벤트, AI 분석 상태, 조치 버튼
좌측 또는 별도 패널: 카메라 검색/목록/지도 선택
```

기본 URL 예시:

```text
/cameras                    카메라 목록/검색
/cameras/{camera_id}         카메라 상세/실시간 영상
/map                         지도 기반 카메라 선택
/events?camera_id=...        선택 카메라 이벤트
```

대시보드가 표시할 영상은 우선순위에 따라 결정한다.

```text
1. GPU overlay stream이 online이면 overlay_stream_url 표시
2. GPU offline이고 원본 stream이 있으면 원본 stream 표시 + AI offline 배지
3. 둘 다 없으면 마지막 상태/장애 원인 표시
```

### 12-4. 카메라 검색/필터

카메라가 2대 이상이 되면 검색과 필터가 필수다.

필수 검색 조건:

```text
- camera_id
- 카메라 이름
- 지역/주소
- 상태: online/offline/stale/maintenance
- 최근 이벤트 있음/없음
- 위험도
```

관제사 화면에서는 검색 결과를 아래처럼 단순하게 표시한다.

```text
상태 배지 | 카메라 이름 | 위치 | 최근 이벤트 | 영상 보기
```

---

## 13. 지도 기반 카메라 선택 구조

지도는 관제사가 카메라 위치를 직관적으로 선택하기 위한 핵심 UI다.

목표:

```text
- 지도에서 카메라 위치를 마커로 표시한다.
- 마커 색상으로 상태/위험도를 구분한다.
- 마커 클릭 시 해당 카메라 상세/실시간 영상으로 이동한다.
- 지도와 리스트 검색 결과가 서로 연동된다.
```

### 13-1. 지도 데이터 구조

지도용 API:

```text
GET /api/cameras/map
```

응답 필드:

```json
{
  "cameras": [
    {
      "camera_id": "cctv-cheongju-osong-001",
      "name": "오송역 사거리 북측 CCTV",
      "latitude": 36.6200,
      "longitude": 127.3270,
      "status": "online",
      "risk_level": "warning",
      "unresolved_event_count": 2,
      "last_seen_at": "...",
      "detail_url": "/cameras/cctv-cheongju-osong-001"
    }
  ]
}
```

지도 API는 운영자에게 필요한 공개 필드만 반환한다.

금지:

```text
- 내부 stream 원문 URL
- 서버 파일 경로
- secret/token/hash
- 모델 경로
- raw detection details 전체
```

### 13-2. 지도 UI 방안

초기 구현은 외부 유료 지도 API 없이 시작한다.

추천 단계:

```text
1단계: Leaflet + OpenStreetMap 타일
2단계: 카메라 마커 표시
3단계: 상태별 마커 색상
4단계: 마커 클릭 시 카메라 상세 패널 열기
5단계: 상세 패널에서 실시간 영상 열람 버튼 제공
6단계: 검색/필터와 지도 마커 연동
```

마커 색상 기준:

```text
초록: online / 정상
노랑: warning / 위험 후보 또는 지연
빨강: critical / 미해결 위험 이벤트
회색: offline / maintenance
```

지도 클릭 흐름:

```text
지도 마커 클릭
→ 카메라 요약 팝업
→ [실시간 보기] 버튼
→ /cameras/{camera_id} 이동
```

카메라 상세 패널 표시 항목:

```text
- 카메라 이름
- 위치
- 상태
- 최근 프레임 시간
- 미해결 이벤트 수
- 실시간 보기 버튼
```

지도에 표시하지 말 것:

```text
- API raw 링크
- DB 명령
- 내부 모델/서버 경로
- 개발자 디버그 패널
- 과도한 JSON dump
```

### 13-3. 지도 구현 시 에이전트 작업

에이전트는 다음 순서로 구현한다.

```text
1. cameras 테이블 또는 config에 latitude/longitude 필드 확인/추가
2. /api/cameras/map 구현
3. /map HTML route 구현
4. Leaflet 지도 렌더링
5. camera status/risk_level별 마커 색상 적용
6. 마커 클릭 → 카메라 상세 이동 연결
7. 검색/필터와 지도 표시를 연동
8. 지도 화면에서 raw/debug/API 정보를 제거
9. 2개 이상 카메라 seed/test data로 회귀 테스트
```

검증:

```text
- 등록 카메라 2대 이상이 지도에 표시됨
- camera_id/위치 기준 검색 가능
- 마커 클릭 시 해당 카메라 상세로 이동
- offline/critical 상태 색상 구분
- 운영자 화면에 raw JSON/API/DB 명령이 노출되지 않음
```

---

## 14. 관제사 중심 UI/메뉴 정리 원칙

현재 운영자/관제사 화면에는 실제 관제에 필요 없는 메뉴와 정보가 섞이면 안 된다.

핵심 원칙:

```text
관제사가 지금 판단하고 행동하는 데 필요한 정보만 남긴다.
개발자용 정보, raw API, DB 명령, 내부 경로, 긴 설명은 운영 화면에서 제거한다.
```

### 14-1. 관제사에게 필요한 화면

필수 메뉴:

```text
실시간 관제      /live 또는 /cameras/{camera_id}
카메라 목록      /cameras
지도 관제        /map
이벤트/알림      /events
설정/관리자      /settings 또는 /admin, 필요한 경우만
```

관제사 화면에서 제거하거나 숨길 메뉴:

```text
- developer
- api-tools
- db-guide
- raw JSON 링크
- unittest 결과 상세
- 내부 worker/debug 카드
- 모델 경로/환경변수 상세
- Git/GitHub 작업 로그
- 장문의 구현 설명
```

개발자용 정보가 필요하면 별도 관리자/개발자 route에 격리한다.

```text
/developer
/db-guide
/work-status
```

단, 이 route들은 일반 관제사 기본 메뉴에 노출하지 않는다.

### 14-2. 화면별 필요한 정보만 남기기

실시간 관제 화면:

```text
필수:
- 선택 카메라 영상
- 카메라 이름/위치/상태
- AI 분석 상태
- 최근 감지 결과
- 미해결 이벤트
- 확인/해결 버튼

제거:
- raw endpoint 링크
- DB 조회 명령
- 모델 내부 경로
- 긴 route 설명
- 테스트 로그
```

카메라 목록 화면:

```text
필수:
- 검색/필터
- 상태 배지
- 카메라 이름/ID
- 위치
- 최근 프레임 시간
- 미해결 이벤트 수
- 영상 보기 버튼

제거:
- stream 원문 URL
- 내부 파일 경로
- API payload dump
```

지도 화면:

```text
필수:
- 지도
- 카메라 마커
- 상태/위험도 색상
- 선택 카메라 요약
- 실시간 보기 이동

제거:
- 개발자 디버그 정보
- raw JSON
- DB 명령
```

이벤트 화면:

```text
필수:
- 미해결 이벤트 우선 표시
- 카메라 이름/위치
- 위험 종류/시간/위험도
- 현재 상태
- 확인/해결 버튼
- 해당 카메라 영상 보기

제거:
- 전체 detection JSON
- 모델 내부 confidence dump 과다 표시
- 불필요한 구현 설명
```

### 14-3. 디자인/배치 원칙

관제사 화면은 정보가 많아도 사용감을 해치지 않아야 한다.

배치 원칙:

```text
- 가장 중요한 영상과 위험 상태를 화면 상단/중앙에 둔다.
- 조치 버튼은 이벤트 근처에 둔다.
- 상태 배지는 색상과 짧은 문구로 표시한다.
- 긴 설명 대신 짧은 라벨과 툴팁을 사용한다.
- 한 화면에 raw 데이터와 운영 UI를 섞지 않는다.
- 모바일보다 데스크톱 관제 화면을 우선한다.
```

시각 우선순위:

```text
1순위: 현재 위험/미해결 이벤트
2순위: 선택 카메라 영상
3순위: 카메라 online/offline/stale 상태
4순위: AI 분석 상태
5순위: 검색/필터/지도 이동
```

상태 표현:

```text
정상: 초록
주의: 노랑
위험: 빨강
오프라인/점검: 회색
```

### 14-4. UI 정리 시 에이전트 작업

에이전트는 기능 추가와 동시에 UI 삭제/정리를 반드시 수행한다.

작업 순서:

```text
1. 현재 메뉴 목록을 수집한다.
2. 관제사 필수 메뉴와 개발자/관리자 메뉴를 분리한다.
3. 관제사 기본 nav에서 developer/api/db/work-status 계열을 제거한다.
4. 실시간/카메라/지도/이벤트 화면에 필요한 정보만 남긴다.
5. raw JSON/API/DB 명령은 /developer 또는 /db-guide로 이동한다.
6. 각 화면별 HTML smoke 테스트를 추가한다.
7. 운영자 화면에 금지 문구/API 링크가 없는지 회귀 테스트한다.
```

회귀 테스트 기준:

```text
- /cameras에 raw JSON 링크 없음
- /map에 raw JSON 링크 없음
- /cameras/{camera_id}에 DB 명령 없음
- /events에 내부 경로/token/hash 없음
- /developer에는 개발자용 raw endpoint가 격리되어 있음
```

---

## 15. 비용/운영 원칙

```text
- GPU 서버는 켜져 있는 동안 계속 비용이 든다.
- 테스트가 끝나면 반드시 Stop 한다.
- CPU 서버는 대시보드/API/DB 중심으로 유지한다.
- 영상 저장, 모델 파일, DB, 로그, 프레임은 GitHub에 올리지 않는다.
- 큰 구조 변경은 GitHub main을 기준으로 관리한다.
```

추천 운영:

```text
초기 개발/디버깅: g5.2xlarge 사용 가능
안정화 후 비용 최적화: g5.xlarge로 다운 테스트
저비용 실험: g4dn.xlarge 가능하나 분석 FPS를 낮춰야 함
```

---

## 16. 완료 기준

1차 완료 기준:

```text
- C920 1대 영상이 GPU 서버로 들어간다.
- GPU 서버가 YOLO 분석을 수행한다.
- GPU 서버가 오버레이 stream을 제공한다.
- CPU 대시보드가 overlay stream을 표시한다.
- CPU 서버 DB/API에 detection/event metadata가 저장된다.
- GPU online/offline 상태가 대시보드에 표시된다.
```

2차 완료 기준:

```text
- 1920x1080 30fps 카메라 2대 표시
- 카메라당 5~10fps 이상 AI 분석
- 오버레이 지연/싱크 상태 표시
- 이벤트 중복 방지/cooldown/ROI 적용
- 30분 이상 연속 안정성 테스트
```

최종 방향:

```text
실제 관제 시스템에 가까운 Camera → Media/GPU → Event/API → Dashboard 구조로 전환한다.
```
