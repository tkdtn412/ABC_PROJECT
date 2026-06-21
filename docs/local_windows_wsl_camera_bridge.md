# 로컬 Windows-to-WSL 카메라 브리지 안전 점검

이 문서는 실제 카메라 프레임을 공개하지 않고 Windows 측 카메라 브리지를 WSL 분석 경로에서 사용할 수 있는지 확인하는 운영 절차다. 공개 대시보드/터널에는 합성 이벤트 또는 집계 메타데이터만 노출한다.

## 원칙

- 실제 카메라 프레임, 얼굴, 번호판, 실내 화면은 공개 링크에 노출하지 않는다.
- 브리지 URL, 장치명, 사용자 경로, 캡처 명령, 파일명은 API 응답/모바일 UI/공개 JSON/커밋 메시지에 넣지 않는다.
- `/api/v1/cctv-stream`은 기본 비활성화 상태를 유지한다.
- live camera 테스트는 반드시 loopback 호스트(`127.0.0.1` 또는 `localhost`)에서만 수행한다.
- 외부 공개 터널은 synthetic/aggregate-only 대시보드와 이벤트 API 검증에만 사용한다.

## WSL 집계 readiness 점검

브리지는 Windows 쪽에서 별도로 로컬/사설 네트워크 범위에 띄운 HTTP(S) MJPEG 호환 엔드포인트를 의미한다. 점검 스크립트는 URL 값을 출력하지 않고, 프레임을 저장하지 않으며, 메모리에서 읽힌 프레임 수만 집계한다.

```bash
.venv/bin/python scripts/check_windows_wsl_camera_bridge_readiness.py --frames 3
```

환경 변수로 브리지 URL을 전달할 수 있지만 결과 JSON에는 URL이 포함되지 않는다.

정상 상태는 다음 조건을 만족해야 한다.

- `schema_version = windows-wsl-camera-bridge-readiness.v1`
- `status = bridge_ready_local_only`
- `privacy.contains_real_camera_pixels = false`
- `privacy.contains_private_paths = false`
- `privacy.contains_private_media_urls = false`
- `privacy.contains_commands = false`
- `privacy.publishes_frame_files = false`
- `privacy.publishable = false`

## 로컬 live stream 시작 조건

live stream은 실제 픽셀을 다루므로 기본적으로 꺼져 있다. 반드시 아래 조건을 모두 만족할 때만 로컬 테스트에 한해 켠다.

1. 호스트 bind가 loopback이다.
2. 브리지 readiness가 통과한다.
3. 공개 터널을 live stream endpoint로 연결하지 않는다.
4. 테스트 후 서버를 종료한다.

서버 시작 스크립트는 `CAMERA_SOURCE=bridge_url`일 때 bridge readiness를 먼저 실행하고 실패 시 시작하지 않는다. 스크립트와 서버는 브리지 URL을 출력하지 않는다.

## 검증 명령

```bash
python3 -m py_compile mock_api/server.py scripts/check_windows_wsl_camera_bridge_readiness.py
python3 -m unittest tests.test_mock_api_server.WindowsWslCameraBridgeReadinessTest tests.test_mock_api_server.LiveCameraStartupGuardTest -v
python3 scripts/validate_mobile_artifacts.py
```

공개 링크 검증 시에는 `/api/v1/cctv-stream`이 계속 `403`이고 MJPEG/image marker가 없어야 한다.

## 문제 해결

- `bridge_unconfigured`: 브리지 URL이 설정되지 않았다. 공개 문서나 대시보드에는 URL을 쓰지 말고 로컬 환경 변수로만 전달한다.
- `unsafe_bridge_url`: public host, credential 포함 URL, `file://`, bind-all 주소 등 안전하지 않은 입력이다.
- `missing_opencv`: `.venv` 기반 OpenCV 설치 절차를 먼저 실행한다.
- `bridge_unreachable`: Windows 측 브리지가 로컬에서 접근되지 않는다. Windows 방화벽/WSL host 접근 경로를 로컬에서만 점검한다.
- `bridge_opened_no_frames`: 브리지는 열렸지만 프레임을 읽지 못했다. 공개 endpoint는 계속 비활성화한다.
