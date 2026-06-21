# Road Hazard Events API v1

ABC_PROJECT MVP에서 도로관리 기관 또는 내비게이션 업체에 전달할 수 있는 **개인정보 안전 도로 위험 이벤트 피드** 계약이다.

현재 공개 데모는 실제 카메라 픽셀을 포함하지 않는 synthetic/aggregate-only 데이터만 사용한다. 실제 카메라 프레임, 영상, 로컬 저장 위치, 캡처 명령, 인증 정보는 이 API 응답에 포함하지 않는다.

## Endpoint

```http
GET /api/v1/road-hazard-events
```

현재 MVP에서는 외부 의존성 없는 로컬 mock API 서버와 정적 fixture를 함께 제공한다. 모바일 테스트용 서버는 대시보드(`/`)와 canonical API(`/api/v1/road-hazard-events`)를 같은 origin에서 제공하므로 Cloudflare 터널 링크에서도 별도 CORS 설정 없이 API를 바로 확인할 수 있다.

```bash
# 모바일 대시보드 + canonical API same-origin 서버
HOST=127.0.0.1 PORT=9510 ./scripts/start_mobile_test_server.sh
curl -fsS "http://127.0.0.1:9510/api/v1/road-hazard-events" | python3 -m json.tool

# API 단독 로컬 서버도 유지
./scripts/start_mock_api_server.sh
curl -fsS "http://127.0.0.1:8010/api/v1/road-hazard-events" | python3 -m json.tool
```

## 모바일 테스트 운영자 체크리스트

공개 모바일 링크를 공유하기 전 운영자는 아래 항목을 순서대로 확인한다. 공개 링크는 synthetic/aggregate/status/redacted summary만 제공해야 하며, 실제 카메라 픽셀이나 private 경로는 절대 포함하지 않는다.

- [ ] WSL repo root에서 로컬 모바일 서버를 loopback 전용으로 실행한다.

  ```bash
  cd /home/jjy_laptop/hrd/ABC_PROJECT/project_file
  HOST=127.0.0.1 PORT=9510 EVENT_FEED_MODE=synthetic ./scripts/start_mobile_test_server.sh
  ```

- [ ] 다른 WSL shell에서 로컬 링크 smoke check를 통과시킨다.

  ```bash
  cd /home/jjy_laptop/hrd/ABC_PROJECT/project_file
  ./scripts/check_mobile_link.sh http://127.0.0.1:9510/
  ```

- [ ] 로컬 브라우저에서 아래 화면이 열리는지 확인한다.
  - `http://127.0.0.1:9510/`
  - `http://127.0.0.1:9510/project`
  - `http://127.0.0.1:9510/hermes`

- [ ] canonical API가 public-safe privacy flag를 반환하는지 확인한다.

  ```bash
  curl -fsS "http://127.0.0.1:9510/api/v1/road-hazard-events" | python3 -m json.tool
  ```

  필수 확인값:
  - `privacy.synthetic_or_aggregate_only == true`
  - `privacy.contains_real_camera_pixels == false`
  - `privacy.contains_private_paths == false`
  - `privacy.publishable == true`

- [ ] 라이브 카메라 스트림 endpoint는 기본적으로 차단되어야 한다.

  ```bash
  curl -i "http://127.0.0.1:9510/api/v1/cctv-stream"
  ```

  기대값: HTTP `403`, MJPEG/image 응답 없음.

- [ ] 공개 모바일 링크가 필요할 때만 Windows PowerShell에서 Quick Tunnel helper를 실행한다.

  ```powershell
  powershell -ExecutionPolicy Bypass -File scripts/start_cloudflared_mobile.ps1
  ```

- [ ] helper가 출력한 `https://*.trycloudflare.com/` 링크에 대해 자동 public smoke check가 통과했는지 확인한다. 실패하면 링크를 공유하지 않는다.

- [ ] 공유 가능한 것은 synthetic/aggregate/status 화면과 API뿐이다. 아래 항목은 공개 링크, API 응답, HTML/JS, 로그, 커밋 메시지에 포함하지 않는다.
  - 실제 카메라 프레임/영상/썸네일
  - 얼굴/번호판 등 개인 식별 가능 픽셀
  - 로컬 사용자 경로, private capture path, 파일명
  - 캡처 명령, bridge URL, camera command
  - 인증 토큰, API key, cookie, session 값
  - `.jpg`, `.png`, `.mp4` 등 실제 media reference

정적 fixture 파일은 다음 경로에 고정되어 있으며, mock API는 이 fixture를 검증한 뒤 같은 계약 형태로 응답한다. fixture 파일 자체는 모바일 서버의 정적 route로 직접 공개하지 않고 canonical endpoint를 통해서만 제공한다.

```text
mobile_test/api/v1/road_hazard_events.sample.json
```

### Event feed operating modes

mock API는 시작 시 공개 가능한 이벤트 피드만 선택한다. 기본값은 합성 fixture이며, private 파이프라인 결과를 사용할 때도 **adapter가 이미 생성한 `road-hazard-events.v1` 공개 계약 JSON**만 읽는다. raw 카메라 프레임, raw private aggregate 입력, 파일명, 로컬 경로, media URL은 서버 응답/로그/모바일 화면에 노출하지 않는다.

| 모드 | 입력 | 공개 `privacy.mode` | 공개 `source` |
|---|---|---|---|
| `synthetic` | `mobile_test/api/v1/road_hazard_events.sample.json` | `synthetic_public_demo` | `synthetic_public_demo` |
| `private_aggregate` | adapter가 생성한 public contract JSON | `private_aggregate_only` | `private_aggregate_adapter` |

private aggregate adapter 산출물을 서버 피드로 테스트하는 절차:

```bash
python3 scripts/adapt_private_aggregate_to_events.py \
  --input <redacted-private-aggregate.json> \
  --output /tmp/road_hazard_events.private_aggregate.json \
  --min-confidence 0.70 \
  --merge-duplicates

EVENT_FEED_MODE=private_aggregate \
PRIVATE_AGGREGATE_EVENTS_PATH=/tmp/road_hazard_events.private_aggregate.json \
HOST=127.0.0.1 PORT=9510 ./scripts/start_mobile_test_server.sh

curl -fsS "http://127.0.0.1:9510/api/v1/road-hazard-events?min_confidence=0.75&merge_duplicates=true" | python3 -m json.tool
```

로컬-only end-to-end smoke는 아래 스크립트 하나로 실행한다. 기본값은 임시 redacted aggregate 샘플을 만들고, 실제 private aggregate가 있을 때는 `PRIVATE_AGGREGATE_INPUT=<redacted-private-aggregate.json>`만 지정한다. 스크립트는 `127.0.0.1`에만 바인딩하고 temp adapter output을 사용하며, private path/파일명/media/token/capture command가 stdout/stderr/API 응답/server log에 나타나면 실패한다.

```bash
bash scripts/smoke_private_aggregate_mobile_api.sh

# 실제 private aggregate 입력이 준비된 경우에도 경로는 출력하지 않는다.
PRIVATE_AGGREGATE_INPUT=<redacted-private-aggregate.json> \
PRIVATE_CAPTURE_DIR=<redacted-private-capture-dir> \
bash scripts/smoke_private_aggregate_mobile_api.sh
```

성공 출력 예시:

```text
PASS smoke private aggregate mobile API: local-only 127.0.0.1:<port> returned private_aggregate_only events and redacted capture status
```

안전 로더 규칙:

- `private_aggregate` 모드는 `PRIVATE_AGGREGATE_EVENTS_PATH`가 없으면 시작/요청을 실패 처리한다.
- `synthetic` 모드에 aggregate path가 같이 들어오면 모호한 설정으로 거부한다.
- adapter output이 아닌 raw private aggregate 입력은 계약 검증에서 거부한다.
- 잘못된 mode/path/JSON 오류 메시지는 private path나 입력 내용을 echo하지 않는다.
- 시작 스크립트는 이벤트 피드 mode만 출력하고 aggregate output path는 출력하지 않는다.

지원하는 read-only 쿼리 파라미터:

| 파라미터 | 허용값 | 설명 |
|---|---|---|
| `hazard_type` | `pothole`, `fallen_object`, `stopped_vehicle`, `trash`, `wild_animal`, `road_damage` | 위험 유형 필터 |
| `severity` | `low`, `medium`, `high` | 위험도 필터 |
| `limit` | `1` 이상 `100` 이하 정수 | 최대 이벤트 수 |
| `min_confidence` | `0.0` 이상 `1.0` 이하 숫자 | 지정 신뢰도 이상의 이벤트만 반환 |
| `merge_duplicates` | `true`, `false`, `1`, `0`, `yes`, `no` | 같은 도로 구간/위험 유형에서 1초 이내 발생한 synthetic 중복 감지를 기존 event shape 안에서 병합 |
| `road_roi` | `all`, `lower_road`, `center_lane` | 서버에 미리 설정된 coarse 도로 ROI preset으로 이벤트를 필터한다. polygon/bbox/마스크 좌표는 응답하지 않음 |
| `roi_filter` | `true`, `false`, `1`, `0`, `yes`, `no` | legacy 편의값. `true`이면 `road_roi=lower_road`와 동일하게 처리 |

필터 적용 순서: `hazard_type`/`severity` → `min_confidence` → `road_roi`/`roi_filter` → `merge_duplicates` → `limit` 순서다. ROI 필터는 서버 설정 preset만 사용하고 public 응답에는 `roi_filter` 요약 카운트와 privacy flag만 포함한다. 병합은 공개 가능한 `road_segment_id`, `hazard_type`, `severity`, `confidence`, `timestamp_ms`, `action`만 사용하며 private frame ID, 파일명, 경로, bbox, 이미지 URL은 추가하지 않는다. 병합된 이벤트는 기존 계약을 유지하기 위해 별도 `merged_count` 같은 신규 필드를 만들지 않고, 가장 이른 `event_id`/`timestamp_ms`, 가장 높은 `severity`/`confidence`, hazard+severity 기반 권장 조치를 사용한다.

예시:

```bash
curl -fsS "http://127.0.0.1:9510/api/v1/road-hazard-events?min_confidence=0.75&merge_duplicates=true" | python3 -m json.tool
```

필터 결과가 비어 있으면 계약상 빈 `events` 응답을 만들지 않고 `404`를 반환한다. 이 API는 MVP 데모용 read-only endpoint이므로 `POST`, `PUT`, `PATCH`, `DELETE`는 `405`를 반환한다.

상태 확인 endpoint:

```http
GET /healthz
```

## Response envelope

| 필드 | 타입 | 설명 |
|---|---:|---|
| `contract_version` | string | 고정값 `road-hazard-events.v1` |
| `schema_version` | string | 현재 공개 분석 스키마 버전. 지금은 `0.5.0` |
| `feed_type` | string | 고정값 `road_hazard_events` |
| `generated_at` | string | UTC ISO-8601 생성 시각 |
| `privacy` | object | 공개 안전 보증 플래그 |
| `risk_summary` | object | 응답 이벤트 전체 요약 |
| `roi_filter` | object | road ROI preset 적용 여부와 카운트. geometry/bbox/path/media reference는 항상 false |
| `events` | array | 공개 가능한 도로 위험 이벤트 목록 |

## Privacy guarantees

응답의 `privacy` 객체는 아래 값을 만족해야 한다. 공개 합성 데모는 `synthetic_public_demo`, private 파이프라인에서 추출한 집계 이벤트를 공개 계약으로 변환한 결과는 `private_aggregate_only`를 사용한다.

```json
{
  "mode": "synthetic_public_demo | private_aggregate_only",
  "synthetic_or_aggregate_only": true,
  "contains_real_camera_pixels": false,
  "contains_private_paths": false,
  "publishable": true
}
```

금지 항목:

- 실제 카메라 프레임/영상/썸네일
- 얼굴, 번호판 등 개인 식별 가능 픽셀
- 로컬 저장 위치 또는 운영자 PC 경로
- 캡처 장치 실행 명령
- 인증 토큰, API 키, 쿠키, 세션 값
- raw image URL 또는 private media URL

## Event object

| 필드 | 타입 | 허용값/범위 | 설명 |
|---|---:|---|---|
| `event_id` | string | `syn-0000` 또는 `agg-0000` 형식 | 공개 synthetic/aggregate 이벤트 ID |
| `road_segment_id` | string | `synthetic-segment-001` 또는 `redacted-segment-001` 형식 | 공개 안전 도로 구간 ID |
| `hazard_type` | string | `pothole`, `fallen_object`, `stopped_vehicle`, `trash`, `wild_animal`, `road_damage` | 위험 유형 |
| `severity` | string | `low`, `medium`, `high` | 위험도 |
| `confidence` | number | `0.0` 이상 `1.0` 이하 | 감지 신뢰도 |
| `timestamp_ms` | integer | `0` 이상 | 공개 이벤트 타임라인 기준 위치 |
| `source` | string | `synthetic_public_demo`, `private_aggregate_adapter` | 공개 안전 이벤트 소스 |
| `action` | string | `slow_down`, `monitor`, `caution`, `avoid_object`, `lane_change_alert` | 내비게이션/관제 권장 조치 |

## Example response

```json
{
  "contract_version": "road-hazard-events.v1",
  "schema_version": "0.5.0",
  "feed_type": "road_hazard_events",
  "generated_at": "2026-06-14T00:00:00+00:00",
  "privacy": {
    "mode": "synthetic_public_demo",
    "synthetic_or_aggregate_only": true,
    "contains_real_camera_pixels": false,
    "contains_private_paths": false,
    "publishable": true
  },
  "risk_summary": {
    "overall_level": "high",
    "top_hazard": "pothole",
    "incident_count": 1
  },
  "roi_filter": {
    "schema_version": "redacted-road-roi-filter.v1",
    "applied": true,
    "preset": "lower_road",
    "profile_id": "lower_road_v1",
    "scope": "road_surface",
    "source": "server_configured",
    "candidate_count": 2,
    "included_count": 1,
    "excluded_count": 1,
    "contains_roi_geometry": false,
    "contains_bounding_boxes": false,
    "contains_private_paths": false,
    "contains_media_references": false
  },
  "events": [
    {
      "event_id": "syn-0000",
      "road_segment_id": "synthetic-segment-001",
      "hazard_type": "pothole",
      "severity": "medium",
      "confidence": 0.725,
      "timestamp_ms": 0,
      "source": "synthetic_public_demo",
      "action": "slow_down"
    }
  ]
}
```

## Validation

계약 파일과 fixture는 아래 명령으로 검증한다.

```bash
python3 vision_demo/privacy_safe_pipeline.py
python3 scripts/validate_api_contract.py
python3 scripts/validate_mobile_artifacts.py
```

private aggregate JSON을 별도 파일로 검증할 때는 adapter와 validator를 다음처럼 사용한다. 입력 JSON은 `privacy_mode=private_aggregate_only`와 `incidents` 또는 `aggregate_events` 배열만 허용하며, private path/파일명/영상 참조/토큰/캡처 명령이 있으면 실패한다.

```bash
python3 scripts/adapt_private_aggregate_to_events.py \
  --input <redacted-private-aggregate.json> \
  --output /tmp/road_hazard_events.private_aggregate.json \
  --min-confidence 0.70 \
  --merge-duplicates
python3 scripts/validate_api_contract.py \
  --input /tmp/road_hazard_events.private_aggregate.json \
  --skip-public-scan
```

검증 내용:

- JSON schema와 수동 privacy invariant 검증
- `risk_summary.incident_count == len(events)`
- enum/숫자 범위/필수 필드 확인
- public 디렉터리의 raster/video 파일 부재 확인
- 공개 JSON/HTML/JS/SVG/schema 내 private path, media reference, credential-like string, raw frame reference 차단

## Related local MVP endpoints

### `GET /api/v1/partner-road-alerts`

도로관리 기관/내비게이션 업체 연동을 위한 read-only 파트너 알림 피드다. 새 private 데이터를 만들지 않고, 이미 검증된 `road-hazard-events.v1` 이벤트를 `partner-road-alerts.v1` 형태로 변환한다. 응답에는 TTL, 우선순위, 내비게이션 조치, 도로관리기관 조치가 포함되지만 실제 GPS, 카메라 ID, 프레임, 파일명, 로컬 경로, 인증 정보는 포함하지 않는다.

모바일 `/project` 대시보드는 이 endpoint를 직접 호출하는 “파트너 도로 알림 피드” 패널을 포함한다. 위험 유형/위험도/신뢰도/도로 ROI 버튼은 이벤트 API 쿼리(`hazard_type`, `severity`, `min_confidence`, `road_roi`, `merge_duplicates`)와 파트너 알림 API 쿼리(`hazard_type`, `min_severity`, `min_confidence`, `road_roi`, `merge_duplicates`, `limit=5`)에 함께 반영된다.

지원 쿼리:

| 파라미터 | 허용값 | 기본값 | 설명 |
|---|---|---:|---|
| `audience` | `all`, `navigation`, `road_authority` | `all` | downstream 소비자 표시용 필터 |
| `min_severity` | `low`, `medium`, `high` | `low` | 지정 위험도 이상의 alert만 반환 |
| `hazard_type` | `pothole`, `fallen_object`, `stopped_vehicle`, `trash`, `wild_animal`, `road_damage` | optional | 기존 이벤트 위험 유형 필터 |
| `min_confidence` | `0.0` 이상 `1.0` 이하 숫자 | optional | 기존 이벤트 신뢰도 필터 |
| `merge_duplicates` | `true`, `false`, `1`, `0`, `yes`, `no` | `true` | 파트너 피드는 기본 중복 병합 |
| `road_roi` | `all`, `lower_road`, `center_lane` | optional | 이벤트 API와 같은 서버 설정 ROI preset을 pass-through |
| `limit` | `1` 이상 `100` 이하 정수 | optional | 최대 알림 수 |

예시:

```bash
curl -fsS "http://127.0.0.1:9510/api/v1/partner-road-alerts?audience=all&min_severity=medium&min_confidence=0.70&merge_duplicates=true&limit=5" | python3 -m json.tool
```

응답 핵심 형태:

```json
{
  "contract_version": "partner-road-alerts.v1",
  "schema_version": "0.1.0",
  "feed_type": "partner_road_alerts",
  "audience": "all",
  "privacy": {
    "mode": "synthetic_public_demo | private_aggregate_only",
    "synthetic_or_aggregate_only": true,
    "contains_real_camera_pixels": false,
    "contains_private_paths": false,
    "contains_private_filenames": false,
    "contains_private_media_urls": false,
    "contains_precise_gps": false,
    "publishable": true
  },
  "summary": {
    "alert_count": 1,
    "highest_severity": "high",
    "top_hazard": "fallen_object"
  },
  "alerts": [
    {
      "alert_id": "alert-syn-0001",
      "source_event_ids": ["syn-0001"],
      "road_segment_id": "synthetic-segment-001",
      "hazard_type": "fallen_object",
      "severity": "high",
      "confidence": 0.9,
      "first_seen_ms": 1000,
      "last_seen_ms": 1000,
      "status": "active",
      "ttl_seconds": 300,
      "navigation_action": "avoid_object",
      "authority_action": "dispatch_clearance",
      "priority": "urgent",
      "public_message": "high severity fallen_object alert on a public-safe road segment."
    }
  ]
}
```

### `GET /api/v1/project-status`

모바일 테스트 화면에서 현재 작업 상태, Git 상태, 서비스 상태를 aggregate-only로 확인하기 위한 read-only endpoint다. 실제 카메라 프레임, private path, 토큰은 반환하지 않는다.

### `GET /api/v1/private-capture-status`

private 캡처 폴더가 명시적으로 설정된 경우에도 top-level supported image count와 준비 상태만 집계해서 반환한다. 응답은 항상 `private-capture-status.v1`이며, 경로/파일명/프레임/픽셀/캡처 명령은 반환하지 않는다.

핵심 privacy 플래그:

```json
{
  "mode": "private_aggregate_only",
  "synthetic_or_aggregate_only": true,
  "contains_real_camera_pixels": false,
  "contains_private_paths": false,
  "contains_private_filenames": false,
  "contains_private_media_urls": false,
  "contains_commands": false,
  "publishes_frame_files": false,
  "publishable": true
}
```

예시 실행:

```bash
PRIVATE_CAPTURE_DIR=<redacted-private-capture-dir> ./scripts/start_mobile_test_server.sh
curl -fsS "http://127.0.0.1:9510/api/v1/private-capture-status" | python3 -m json.tool
```

주의: 위 명령에서 private path는 서버 입력으로만 사용하며, public response와 모바일 화면에는 노출되지 않아야 한다.

## 다음 확장 후보

1. 실제 모델 분석 결과는 private pipeline에서 aggregate event만 추출한 뒤 adapter로 같은 계약에 맞춰 변환
2. Windows 캡처 → WSL 분석 파이프라인을 adapter output mode로 연결하는 로컬-only smoke script 추가
3. 외부 업체 연동 전 rate limit, 서명, 재전송 정책 별도 설계
