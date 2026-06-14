# Privacy-safe Windows capture → WSL analysis demo

이 폴더는 실제 카메라 프레임을 공개하지 않고 Windows 캡처 → WSL 분석 흐름을 설명/검증하기 위한 최소 데모 도구를 담는다.

## 현재 확인된 카메라 테스트 결과

- Windows FFmpeg DirectShow: `HD Pro Webcam C920`, 1280x720 MJPEG 30fps 캡처 성공
- 10초 캡처: 301 frames, 약 30fps
- 5초 프레임 저장: 151 frames
- WSL OpenCV 분석: 151 frames 처리, 약 41.69fps
- 별도 로컬 카메라 작업 폴더에는 공개 가능한 프레임/리포트 파일이 없는 상태로 확인됨

## 공개해도 되는 산출물

- `mobile_test/index.html`
- `mobile_test/app.js`
- `mobile_test/privacy_safe_analysis.json`
- `mobile_test/api/v1/road_hazard_events.sample.json`
- `mobile_test/synthetic_road_preview.svg`
- `schemas/road_hazard_events_v1.schema.json`
- `docs/api/road_hazard_events_v1.md`

위 파일들은 합성 SVG/집계 메타데이터만 포함하며 실제 카메라 픽셀을 포함하지 않는다. `app.js`는 JSON의 개인정보 안전 플래그가 통과될 때만 도로 위험 이벤트 대시보드와 내비게이션 업체 연동 페이로드 미리보기를 렌더링한다. 공개 JSON에는 로컬 사용자 경로, private 캡처 폴더 경로, Windows 캡처 명령을 넣지 않고 문서 링크/요약만 남긴다.

## 공개하면 안 되는 산출물

- 실제 카메라 원본 프레임 디렉터리
- `data/raw/`, `data/private_captures/`
- `*.mp4`, `*.avi`, `*.mkv`, 실제 캡처 이미지
- 얼굴/번호판/실내/개인 사물이 보일 수 있는 화면

## 테스트 명령

### 1) 합성 공개 데모 생성

```bash
cd /home/jjy_laptop/hrd/ABC_PROJECT/project_file
python3 vision_demo/privacy_safe_pipeline.py
python3 -m json.tool mobile_test/privacy_safe_analysis.json >/tmp/privacy_safe_analysis.check.json
python3 -m json.tool mobile_test/api/v1/road_hazard_events.sample.json >/tmp/road_hazard_events.sample.check.json
python3 scripts/validate_api_contract.py
```

### 2) 로컬 모바일 확인 서버

```bash
cd /home/jjy_laptop/hrd/ABC_PROJECT/project_file
./scripts/start_mobile_test_server.sh
```

브라우저에서 `http://127.0.0.1:9510/` 또는 같은 네트워크의 WSL 호스트 IP로 확인한다. 외부 공개 터널에는 실제 프레임을 올리지 않는다.

대시보드 링크 점검:

```bash
cd /home/jjy_laptop/hrd/ABC_PROJECT/project_file
python3 scripts/validate_mobile_artifacts.py
./scripts/check_mobile_link.sh
```

검증 스크립트는 이벤트 필터/상세 UI 요소, API contract fixture/schema consistency, 개인정보 안전 플래그, 공개 JSON 내 로컬 경로/캡처 명령 비노출, `mobile_test/` 아래 recursive raster/video 파일 부재를 확인한다.

### 3) Windows 실제 캡처는 private 작업 영역에서만 수행

Windows 쪽 실제 캡처/브리지 실행 절차는 로컬 운영자 환경에서만 관리한다. 공개 문서, 모바일 JSON, API 응답, Git commit 메시지에는 장치명 전체, 사용자 경로, 캡처 명령, 프레임 파일명을 넣지 않는다.

### 4) WSL에서는 aggregate-only 분석만 실행

private 입력이 준비된 경우에도 WSL 분석은 프레임 픽셀을 공개 폴더로 복사하지 않고 집계 결과만 생성해야 한다. 실제 입력 위치는 로컬 환경 변수 또는 private 운영 메모로만 전달한다.

### 5) Windows-to-WSL 브리지 readiness 점검

```bash
.venv/bin/python scripts/check_windows_wsl_camera_bridge_readiness.py --frames 3
```

브리지 URL은 환경 변수로만 전달하고 결과 JSON에는 포함하지 않는다. 자세한 안전 절차는 `docs/local_windows_wsl_camera_bridge.md`를 따른다.
