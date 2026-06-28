<!--
통합 출처:
- ABC_PROJECT_ERD_설계안.md
- ABC_PROJECT_최소_ERD_설계안.md

정리 원칙:
- 두 ERD 문서의 중복 내용을 하나로 합쳤다.
- 실제 DB 설계에 필요한 최소 5개 테이블 구조를 기준으로 삼았다.
- 웹 와이어프레임 내용은 `ABC_PROJECT_웹_와이어프레임.md`로 분리해 유지한다.
-->

# ABC_PROJECT ERD 통합 설계안

## 0. 문서 목적

이 문서는 ABC_PROJECT의 도로 위험 감지·관제 MVP를 구현하기 위한 최소 데이터베이스 구조를 정리한 설계안이다.

기존 문서에는 ERD, 웹 와이어프레임, 중복 ERD 초안이 한 파일에 섞여 있었으므로, 이 파일은 **최소 ERD 설계**에 집중하도록 정리한다.

## 1. 설계 목표

MVP에서 반드시 지원해야 하는 데이터 흐름은 다음과 같다.

```text
기관 사용자 로그인
→ 카메라 상태 확인
→ AI 위험 이벤트 생성
→ 중복 이벤트 병합
→ 담당 기관·담당자 배정
→ 확인·조치·해결
→ 처리 이력 기록
→ 공개 안전 이벤트 및 파트너 알림 제공
```

반영 요구사항:

- 카메라 등록 및 연결 상태 관리
- YOLO·ROI 기반 위험 이벤트 생성
- 중복 이벤트 병합
- 관제 담당자의 확인·배정·조치 상태 관리
- 기관별 사용자와 권한 관리
- 처리 이력 및 외부 알림 이력 추적
- 공개 API에서 실제 영상, 파일 경로, 토큰, ROI 좌표, bbox 등 민감정보 차단
- `/api/v1/partner-road-alerts`는 별도 테이블 없이 이벤트 데이터에서 생성
- Hermes 작업 운영 정보는 제품 DB와 분리해 runtime JSON으로 관리

## 2. 최종 권장 최소 테이블

실제 기관 담당자가 로그인하고 이벤트를 처리하는 MVP까지 고려하면 다음 **5개 테이블**로 시작하는 것이 적절하다.

| 순서 | 테이블 | 역할 |
|---:|---|---|
| 1 | `organizations` | 지자체, 도로관리기관, 경찰·소방 등 기관 정보 |
| 2 | `app_users` | 기관 소속 사용자, 역할, 승인 상태 |
| 3 | `cameras` | 카메라, 도로 구간, ROI, 이벤트 정책 |
| 4 | `hazard_events` | 위험 탐지 결과와 현재 처리 상태 |
| 5 | `event_logs` | 상태 변경, 배정, 알림, 의견 등 처리 이력 |

### 공개 데모만 구현하는 경우

로그인, 기관 배정, 현장 조치가 없는 단순 공개 데모라면 아래 3개 테이블만으로도 시작할 수 있다.

```text
cameras
hazard_events
event_logs
```

다만 기관 운영과 담당자 배정을 추가할 예정이라면 처음부터 5개 테이블로 구성하는 편이 재설계 비용이 적다.

## 3. 최소 ERD

```mermaid
erDiagram
    ORGANIZATIONS ||--o{ APP_USERS : "소속"
    ORGANIZATIONS ||--o{ CAMERAS : "운영"
    CAMERAS ||--o{ HAZARD_EVENTS : "감지"
    ORGANIZATIONS ||--o{ HAZARD_EVENTS : "담당 기관"
    APP_USERS ||--o{ HAZARD_EVENTS : "담당자"
    HAZARD_EVENTS ||--o{ EVENT_LOGS : "처리 이력"
    APP_USERS ||--o{ EVENT_LOGS : "행위자"

    ORGANIZATIONS {
        uuid id PK
        varchar code UK
        varchar name
        varchar organization_type
        varchar jurisdiction_code
        jsonb jurisdiction_config
        varchar status
        timestamptz created_at
        timestamptz updated_at
    }

    APP_USERS {
        uuid id PK
        uuid organization_id FK
        varchar email UK
        varchar password_hash
        varchar name
        varchar phone
        varchar role
        varchar approval_status
        boolean active
        timestamptz created_at
        timestamptz updated_at
    }

    CAMERAS {
        uuid id PK
        uuid organization_id FK
        varchar camera_code UK
        varchar name
        varchar source_type
        text source_ref_encrypted
        varchar road_segment_id
        varchar location_label
        varchar status
        timestamptz last_seen_at
        jsonb roi_config
        jsonb event_policy
        boolean enabled
        timestamptz created_at
        timestamptz updated_at
    }

    HAZARD_EVENTS {
        uuid id PK
        uuid camera_id FK
        uuid assigned_organization_id FK
        uuid assigned_user_id FK
        varchar road_segment_id
        varchar hazard_type
        varchar severity
        numeric confidence
        varchar status
        varchar data_mode
        boolean publishable
        timestamptz first_seen_at
        timestamptz last_seen_at
        timestamptz expires_at
        integer occurrence_count
        varchar public_message
        text private_detection_ref
        timestamptz resolved_at
        timestamptz created_at
        timestamptz updated_at
    }

    EVENT_LOGS {
        uuid id PK
        uuid event_id FK
        uuid actor_user_id FK
        varchar action_type
        varchar from_status
        varchar to_status
        text message
        jsonb metadata
        timestamptz created_at
    }
```

## 4. 테이블 상세

### 4.1 `organizations`

기관과 관할 범위를 관리한다.

| 컬럼 | 타입 예시 | 필수 | 설명 |
|---|---|---:|---|
| `id` | UUID | O | 기관 PK |
| `code` | VARCHAR(50) | O | 시스템 내부 기관 코드 |
| `name` | VARCHAR(120) | O | 기관명 |
| `organization_type` | VARCHAR(30) | O | 기관 유형 |
| `jurisdiction_code` | VARCHAR(50) | X | 대표 행정구역·노선 코드 |
| `jurisdiction_config` | JSONB | X | 여러 도로 구간이나 관할 조건 |
| `status` | VARCHAR(20) | O | 기관 사용 상태 |
| `created_at` | TIMESTAMPTZ | O | 생성 시각 |
| `updated_at` | TIMESTAMPTZ | O | 수정 시각 |

권장 `organization_type`:

```text
municipality
road_authority
police
fire_department
navigation_partner
internal
```

권장 `status`:

```text
active
inactive
pending
```

`jurisdiction_config` 예시:

```json
{
  "administrative_codes": ["11680"],
  "road_segment_groups": ["SEOUL-GANGNAM-01"],
  "highway_routes": ["1", "100"]
}
```

관할 구역 검색과 공간 쿼리가 많아지는 시점에 `organization_jurisdictions` 또는 `road_segments` 테이블로 분리한다.

### 4.2 `app_users`

기관 소속 사용자와 권한을 관리한다.

| 컬럼 | 타입 예시 | 필수 | 설명 |
|---|---|---:|---|
| `id` | UUID | O | 사용자 PK |
| `organization_id` | UUID | O | 소속 기관 FK |
| `email` | VARCHAR(255) | O | 로그인 이메일 |
| `password_hash` | VARCHAR(255) | O | 해시된 비밀번호 |
| `name` | VARCHAR(80) | O | 사용자 이름 |
| `phone` | VARCHAR(30) | X | 긴급 알림용 연락처 |
| `role` | VARCHAR(30) | O | 서비스 권한 |
| `approval_status` | VARCHAR(20) | O | 가입 승인 상태 |
| `active` | BOOLEAN | O | 계정 활성화 여부 |
| `created_at` | TIMESTAMPTZ | O | 생성 시각 |
| `updated_at` | TIMESTAMPTZ | O | 수정 시각 |

권장 `role`:

| 역할 | 주요 권한 |
|---|---|
| `super_admin` | 전체 시스템 관리 |
| `organization_admin` | 기관 사용자·정책 관리 |
| `controller` | 이벤트 확인·배정·이관 |
| `field_operator` | 배정된 이벤트 조치 |
| `viewer` | 읽기 전용 |

권장 `approval_status`:

```text
pending
approved
rejected
```

### 4.3 `cameras`

카메라 기본 정보, 상태, 도로 구간, ROI와 이벤트 정책을 관리한다.

ROI와 정책을 별도 테이블로 분리하지 않고 JSON 컬럼에 포함하는 것이 최소 ERD의 핵심이다.

| 컬럼 | 타입 예시 | 필수 | 설명 |
|---|---|---:|---|
| `id` | UUID | O | 카메라 PK |
| `organization_id` | UUID | O | 운영 기관 FK |
| `camera_code` | VARCHAR(80) | O | 외부·화면 표시용 고유 코드 |
| `name` | VARCHAR(120) | O | 카메라 이름 |
| `source_type` | VARCHAR(30) | O | 입력 소스 유형 |
| `source_ref_encrypted` | TEXT | X | RTSP·브리지 주소 등 암호화 값 |
| `road_segment_id` | VARCHAR(100) | O | 공개 가능한 도로 구간 ID |
| `location_label` | VARCHAR(255) | X | 사람이 읽을 수 있는 위치 설명 |
| `status` | VARCHAR(20) | O | 연결 상태 |
| `last_seen_at` | TIMESTAMPTZ | X | 마지막 프레임·heartbeat 시각 |
| `roi_config` | JSONB | O | ROI preset과 private polygon |
| `event_policy` | JSONB | O | 임계값, TTL, 중복 병합 정책 |
| `enabled` | BOOLEAN | O | 분석 사용 여부 |
| `created_at` | TIMESTAMPTZ | O | 생성 시각 |
| `updated_at` | TIMESTAMPTZ | O | 수정 시각 |

권장 `source_type`:

```text
synthetic
webcam
mjpeg_bridge
rtsp
file_test
```

권장 `status`:

```text
online
offline
unknown
error
```

`roi_config` 예시:

```json
{
  "preset": "center_lane",
  "enabled": true,
  "polygon": [
    [0.15, 0.85],
    [0.42, 0.40],
    [0.58, 0.40],
    [0.85, 0.85]
  ]
}
```

`polygon`은 private 설정이며 공개 API에 포함하지 않는다.

`event_policy` 예시:

```json
{
  "default": {
    "min_confidence": 0.65,
    "ttl_seconds": 180,
    "duplicate_window_ms": 3000
  },
  "pothole": {
    "min_confidence": 0.70,
    "severity": "medium"
  },
  "road_obstacle": {
    "min_confidence": 0.65,
    "severity": "high",
    "ttl_seconds": 300
  }
}
```

정책을 관리자 화면에서 대량 검색하거나 버전별로 관리해야 할 때만 `event_policies` 테이블로 분리한다.

### 4.4 `hazard_events`

탐지된 위험과 현재 업무 처리 상태를 한 행으로 관리한다.

동일 카메라·도로 구간·위험 유형에서 짧은 시간 동안 반복 탐지되면 새 행을 계속 만들지 않고 기존 이벤트의 다음 값을 갱신한다.

- `last_seen_at`
- `occurrence_count`
- `confidence`
- `expires_at`
- 필요 시 `severity`

| 컬럼 | 타입 예시 | 필수 | 설명 |
|---|---|---:|---|
| `id` | UUID | O | 이벤트 PK |
| `camera_id` | UUID | O | 감지 카메라 FK |
| `assigned_organization_id` | UUID | X | 담당 기관 FK |
| `assigned_user_id` | UUID | X | 담당 사용자 FK |
| `road_segment_id` | VARCHAR(100) | O | 감지 당시 도로 구간 snapshot |
| `hazard_type` | VARCHAR(50) | O | 위험 유형 |
| `severity` | VARCHAR(20) | O | 위험도 |
| `confidence` | NUMERIC(5,4) | O | 0~1 탐지 신뢰도 |
| `status` | VARCHAR(30) | O | 현재 처리 상태 |
| `data_mode` | VARCHAR(20) | O | 데이터 출처·공개 범위 |
| `publishable` | BOOLEAN | O | 공개 API 포함 가능 여부 |
| `first_seen_at` | TIMESTAMPTZ | O | 최초 감지 시각 |
| `last_seen_at` | TIMESTAMPTZ | O | 최근 감지 시각 |
| `expires_at` | TIMESTAMPTZ | X | 이벤트 만료 시각 |
| `occurrence_count` | INTEGER | O | 병합된 탐지 횟수 |
| `public_message` | VARCHAR(500) | X | 공개 가능한 안내 문구 |
| `private_detection_ref` | TEXT | X | 내부 탐지 참조값 |
| `resolved_at` | TIMESTAMPTZ | X | 해결 시각 |
| `created_at` | TIMESTAMPTZ | O | 생성 시각 |
| `updated_at` | TIMESTAMPTZ | O | 수정 시각 |

권장 `hazard_type`:

```text
pothole
crack
road_obstacle
road_facility_damage
wildlife
manhole_damage
barrier_damage
accident_vehicle
construction_zone
other
```

권장 `severity`:

```text
low
medium
high
```

권장 `status`:

```text
new
confirmed
in_progress
resolved
ignored
escalated
expired
```

`active`는 별도 상태로 두지 않고 아래 조건으로 계산한다.

```sql
status IN ('new', 'confirmed', 'in_progress', 'escalated')
```

권장 `data_mode`:

```text
synthetic
aggregate
private
```

공개 API는 다음 조건을 만족하는 이벤트만 조회한다.

```sql
publishable = true
AND data_mode IN ('synthetic', 'aggregate')
```

상태 흐름:

```text
new
 ├─> confirmed
 │     ├─> in_progress
 │     │     └─> resolved
 │     ├─> ignored
 │     └─> escalated
 └─> expired
```

### 4.5 `event_logs`

이벤트 처리 이력을 append-only 방식으로 저장한다.

현재 상태는 `hazard_events.status`에 저장하고, 과거 변경 이력과 알림 결과는 `event_logs`에 저장한다.

| 컬럼 | 타입 예시 | 필수 | 설명 |
|---|---|---:|---|
| `id` | UUID | O | 로그 PK |
| `event_id` | UUID | O | 이벤트 FK |
| `actor_user_id` | UUID | X | 행위를 수행한 사용자 |
| `action_type` | VARCHAR(40) | O | 행위 종류 |
| `from_status` | VARCHAR(30) | X | 변경 전 상태 |
| `to_status` | VARCHAR(30) | X | 변경 후 상태 |
| `message` | TEXT | X | 의견 또는 시스템 설명 |
| `metadata` | JSONB | O | 알림 채널, 수신 결과 등 부가정보 |
| `created_at` | TIMESTAMPTZ | O | 이력 발생 시각 |

권장 `action_type`:

```text
created
merged
assigned
confirmed
status_changed
notified
notification_failed
commented
escalated
expired
```

이벤트 생성 로그 예시:

```json
{
  "action_type": "created",
  "metadata": {
    "source": "yolo_roi_pipeline",
    "roi_matched": true
  }
}
```

외부 알림 로그 예시:

```json
{
  "action_type": "notified",
  "metadata": {
    "channel": "partner_api",
    "target": "road_authority",
    "result": "accepted",
    "http_status": 200
  }
}
```

별도의 `notifications` 또는 `alert_deliveries` 테이블은 재시도 큐, 전송 통계, 다채널 알림이 복잡해질 때 추가한다.

## 5. 관계 정리

| 부모 | 자식 | 관계 | 설명 |
|---|---|---|---|
| `organizations` | `app_users` | 1:N | 한 기관에 여러 사용자 |
| `organizations` | `cameras` | 1:N | 한 기관이 여러 카메라 운영 |
| `cameras` | `hazard_events` | 1:N | 카메라에서 여러 이벤트 감지 |
| `organizations` | `hazard_events` | 1:N | 이벤트를 담당 기관에 배정 |
| `app_users` | `hazard_events` | 1:N | 담당자가 여러 이벤트 처리 |
| `hazard_events` | `event_logs` | 1:N | 이벤트마다 처리 이력 누적 |
| `app_users` | `event_logs` | 1:N | 사용자가 수행한 행위 기록 |

다음 FK는 이벤트 생성 시점에 배정되지 않을 수 있으므로 `NULL`을 허용한다.

```text
hazard_events.assigned_organization_id
hazard_events.assigned_user_id
event_logs.actor_user_id
```

AI나 시스템이 자동 생성한 로그는 `actor_user_id = NULL`로 저장한다.

## 6. 별도 테이블로 만들지 않는 항목

최소 ERD를 유지하기 위해 다음 항목은 초기에는 별도 테이블로 분리하지 않는다.

| 항목 | MVP 처리 방식 | 분리 시점 |
|---|---|---|
| ROI 설정 | `cameras.roi_config` JSONB | ROI 버전 관리와 재사용 필요 시 |
| 이벤트 정책 | `cameras.event_policy` JSONB | 정책 검색·승인·버전 관리 필요 시 |
| 도로 구간 | `road_segment_id` 문자열 | GPS, geometry, 도로명 검색 필요 시 |
| 파트너 알림 | `hazard_events`에서 API adapter로 변환 | 재시도 큐와 전송 통계 필요 시 |
| 카메라 상태 이력 | `cameras.status`, `last_seen_at` | 가동률 통계 필요 시 |
| 원본 탐지 결과 | 공개 DB에 저장하지 않음 | 내부 성능 분석 DB 분리 필요 시 |
| Hermes 작업 상태 | runtime JSON 사용 | 운영 DB를 별도 설계할 때 |

주의:

- 이벤트에는 카메라의 현재 도로 구간을 참조하지 않고 감지 당시 `road_segment_id`를 snapshot으로 저장한다.
- bounding box, 프레임, ROI polygon, 파일 경로는 공개용 DB 테이블에 저장하지 않는다.
- 필요한 경우 `private_detection_ref`에 내부 저장소 식별자만 기록하고 공개 API에서는 제외한다.

## 7. PostgreSQL DDL 예시

아래 SQL은 PostgreSQL 기준의 시작용 스키마다.

```sql
CREATE EXTENSION IF NOT EXISTS pgcrypto;

CREATE TABLE organizations (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    code VARCHAR(50) NOT NULL UNIQUE,
    name VARCHAR(120) NOT NULL,
    organization_type VARCHAR(30) NOT NULL,
    jurisdiction_code VARCHAR(50),
    jurisdiction_config JSONB NOT NULL DEFAULT '{}'::jsonb,
    status VARCHAR(20) NOT NULL DEFAULT 'active',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT ck_organizations_type CHECK (
        organization_type IN (
            'municipality',
            'road_authority',
            'police',
            'fire_department',
            'navigation_partner',
            'internal'
        )
    ),
    CONSTRAINT ck_organizations_status CHECK (
        status IN ('active', 'inactive', 'pending')
    )
);

CREATE TABLE app_users (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    organization_id UUID NOT NULL REFERENCES organizations(id) ON DELETE RESTRICT,
    email VARCHAR(255) NOT NULL UNIQUE,
    password_hash VARCHAR(255) NOT NULL,
    name VARCHAR(80) NOT NULL,
    phone VARCHAR(30),
    role VARCHAR(30) NOT NULL,
    approval_status VARCHAR(20) NOT NULL DEFAULT 'pending',
    active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT ck_app_users_role CHECK (
        role IN ('super_admin', 'organization_admin', 'controller', 'field_operator', 'viewer')
    ),
    CONSTRAINT ck_app_users_approval CHECK (
        approval_status IN ('pending', 'approved', 'rejected')
    )
);

CREATE TABLE cameras (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    organization_id UUID NOT NULL REFERENCES organizations(id) ON DELETE RESTRICT,
    camera_code VARCHAR(80) NOT NULL UNIQUE,
    name VARCHAR(120) NOT NULL,
    source_type VARCHAR(30) NOT NULL,
    source_ref_encrypted TEXT,
    road_segment_id VARCHAR(100) NOT NULL,
    location_label VARCHAR(255),
    status VARCHAR(20) NOT NULL DEFAULT 'unknown',
    last_seen_at TIMESTAMPTZ,
    roi_config JSONB NOT NULL DEFAULT '{"enabled":true,"preset":"lower_road"}'::jsonb,
    event_policy JSONB NOT NULL DEFAULT '{"default":{"min_confidence":0.65,"ttl_seconds":180,"duplicate_window_ms":3000}}'::jsonb,
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT ck_cameras_source_type CHECK (
        source_type IN ('synthetic', 'webcam', 'mjpeg_bridge', 'rtsp', 'file_test')
    ),
    CONSTRAINT ck_cameras_status CHECK (
        status IN ('online', 'offline', 'unknown', 'error')
    )
);

CREATE TABLE hazard_events (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    camera_id UUID NOT NULL REFERENCES cameras(id) ON DELETE RESTRICT,
    assigned_organization_id UUID REFERENCES organizations(id) ON DELETE SET NULL,
    assigned_user_id UUID REFERENCES app_users(id) ON DELETE SET NULL,
    road_segment_id VARCHAR(100) NOT NULL,
    hazard_type VARCHAR(50) NOT NULL,
    severity VARCHAR(20) NOT NULL,
    confidence NUMERIC(5,4) NOT NULL,
    status VARCHAR(30) NOT NULL DEFAULT 'new',
    data_mode VARCHAR(20) NOT NULL DEFAULT 'private',
    publishable BOOLEAN NOT NULL DEFAULT FALSE,
    first_seen_at TIMESTAMPTZ NOT NULL,
    last_seen_at TIMESTAMPTZ NOT NULL,
    expires_at TIMESTAMPTZ,
    occurrence_count INTEGER NOT NULL DEFAULT 1,
    public_message VARCHAR(500),
    private_detection_ref TEXT,
    resolved_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT ck_hazard_events_confidence CHECK (confidence >= 0 AND confidence <= 1),
    CONSTRAINT ck_hazard_events_occurrence_count CHECK (occurrence_count >= 1),
    CONSTRAINT ck_hazard_events_severity CHECK (severity IN ('low', 'medium', 'high')),
    CONSTRAINT ck_hazard_events_status CHECK (
        status IN ('new', 'confirmed', 'in_progress', 'resolved', 'ignored', 'escalated', 'expired')
    ),
    CONSTRAINT ck_hazard_events_data_mode CHECK (data_mode IN ('synthetic', 'aggregate', 'private')),
    CONSTRAINT ck_hazard_events_resolved_at CHECK (status <> 'resolved' OR resolved_at IS NOT NULL)
);

CREATE TABLE event_logs (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    event_id UUID NOT NULL REFERENCES hazard_events(id) ON DELETE CASCADE,
    actor_user_id UUID REFERENCES app_users(id) ON DELETE SET NULL,
    action_type VARCHAR(40) NOT NULL,
    from_status VARCHAR(30),
    to_status VARCHAR(30),
    message TEXT,
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT ck_event_logs_action_type CHECK (
        action_type IN (
            'created',
            'merged',
            'assigned',
            'confirmed',
            'status_changed',
            'notified',
            'notification_failed',
            'commented',
            'escalated',
            'expired'
        )
    )
);
```

## 8. 권장 인덱스

```sql
-- 기관별 사용자 조회
CREATE INDEX idx_app_users_organization
    ON app_users (organization_id, active);

-- 카메라 상태 화면
CREATE INDEX idx_cameras_status_last_seen
    ON cameras (status, last_seen_at DESC);

-- 도로 구간별 카메라
CREATE INDEX idx_cameras_road_segment
    ON cameras (road_segment_id);

-- 관제 이벤트 기본 목록
CREATE INDEX idx_hazard_events_status_time
    ON hazard_events (status, last_seen_at DESC);

-- 위험도 필터
CREATE INDEX idx_hazard_events_severity_time
    ON hazard_events (severity, last_seen_at DESC);

-- 도로 구간별 이벤트
CREATE INDEX idx_hazard_events_road_status
    ON hazard_events (road_segment_id, status, last_seen_at DESC);

-- 중복 이벤트 검색
CREATE INDEX idx_hazard_events_dedup
    ON hazard_events (camera_id, road_segment_id, hazard_type, last_seen_at DESC);

-- 담당자 업무 목록
CREATE INDEX idx_hazard_events_assignee
    ON hazard_events (assigned_user_id, status, updated_at DESC);

-- 공개 API 전용 조회
CREATE INDEX idx_hazard_events_public
    ON hazard_events (publishable, data_mode, status, last_seen_at DESC);

-- 이벤트 상세 이력
CREATE INDEX idx_event_logs_event_time
    ON event_logs (event_id, created_at DESC);
```

## 9. 이벤트 중복 병합 처리

중복 이벤트는 별도 테이블 없이 `hazard_events` 한 행을 갱신한다.

### 9.1 검색 조건 예시

```sql
SELECT id
FROM hazard_events
WHERE camera_id = :camera_id
  AND road_segment_id = :road_segment_id
  AND hazard_type = :hazard_type
  AND status IN ('new', 'confirmed', 'in_progress', 'escalated')
  AND last_seen_at >= :duplicate_window_start
ORDER BY last_seen_at DESC
LIMIT 1;
```

### 9.2 기존 이벤트가 있으면

```sql
UPDATE hazard_events
SET
    last_seen_at = :detected_at,
    confidence = GREATEST(confidence, :new_confidence),
    occurrence_count = occurrence_count + 1,
    expires_at = :new_expires_at,
    updated_at = NOW()
WHERE id = :event_id;
```

그리고 `event_logs.action_type = 'merged'` 이력을 추가한다.

### 9.3 기존 이벤트가 없으면

새 `hazard_events` 행을 생성하고 `event_logs.action_type = 'created'`를 기록한다.

## 10. 공개 API 데이터 생성

### 10.1 공개 위험 이벤트

```sql
SELECT
    e.id,
    e.road_segment_id,
    e.hazard_type,
    e.severity,
    e.confidence,
    e.status,
    e.first_seen_at,
    e.last_seen_at,
    e.expires_at,
    e.public_message,
    c.camera_code
FROM hazard_events e
JOIN cameras c ON c.id = e.camera_id
WHERE e.publishable = TRUE
  AND e.data_mode IN ('synthetic', 'aggregate');
```

### 10.2 외부에 포함하면 안 되는 컬럼

```text
app_users.password_hash
cameras.source_ref_encrypted
cameras.roi_config.polygon
hazard_events.private_detection_ref
event_logs.metadata 내부의 private 값
```

공개 응답에는 API 레이어에서 다음 안전 플래그를 추가한다.

```json
{
  "synthetic_or_aggregate_only": true,
  "contains_real_camera_pixels": false,
  "contains_private_paths": false,
  "contains_private_media_urls": false,
  "contains_bounding_boxes": false,
  "contains_roi_geometry": false,
  "publishable": true
}
```

### 10.3 파트너 알림

`partner-road-alerts.v1`은 `hazard_events`를 별도 테이블로 복사하지 않고 API adapter에서 변환한다.

```text
hazard_events.id              → alert_id
hazard_events.id              → source_event_ids
hazard_events.road_segment_id → road_segment_id
hazard_events.hazard_type     → hazard_type
hazard_events.severity        → severity
hazard_events.confidence      → confidence
hazard_events.status          → status
hazard_events.expires_at      → TTL 계산
hazard_events.public_message  → public_message
```

`navigation_action`, `authority_action`, `priority`는 위험 유형과 위험도에 따른 애플리케이션 규칙으로 생성한다.

## 11. 트랜잭션 처리 권장안

상태 변경 시 다음 작업을 하나의 트랜잭션으로 처리한다.

```text
1. hazard_events 현재 상태 확인
2. 상태 전환 가능 여부 검증
3. hazard_events.status와 담당자 갱신
4. event_logs 이력 추가
5. COMMIT
```

예시:

```sql
BEGIN;

UPDATE hazard_events
SET
    status = 'in_progress',
    assigned_user_id = :user_id,
    updated_at = NOW()
WHERE id = :event_id
  AND status = 'confirmed';

INSERT INTO event_logs (
    event_id,
    actor_user_id,
    action_type,
    from_status,
    to_status,
    message
)
VALUES (
    :event_id,
    :user_id,
    'status_changed',
    'confirmed',
    'in_progress',
    '현장 조치를 시작했습니다.'
);

COMMIT;
```

## 12. 애플리케이션에서 검증할 규칙

다음 규칙은 단순 FK만으로 처리하기 어려우므로 서비스 계층에서 검증한다.

- `assigned_user_id`의 사용자가 `assigned_organization_id` 소속인지 확인
- 사용자가 해당 도로 구간을 담당할 권한이 있는지 확인
- 허용되지 않은 상태 전환 차단
- `publishable = true`일 때 `data_mode = private` 금지
- 공개 메시지에 경로, URL, 토큰, 파일명이 포함되지 않았는지 검사
- `source_ref_encrypted` 복호화 권한 제한
- `roi_config.polygon`을 공개 DTO에서 제거
- 해결 상태 변경 시 `resolved_at` 자동 설정
- 이벤트 재활성화 시 이전 상태 이력 기록

## 13. 확장이 필요할 때 추가할 테이블

아래 요구가 실제로 생기기 전에는 테이블을 추가하지 않는다.

| 추가 테이블 | 추가 시점 |
|---|---|
| `road_segments` | GPS, geometry, 도로명, 노선 메타데이터 검색 필요 |
| `organization_jurisdictions` | 기관별 관할 구간이 많고 다대다 검색 필요 |
| `roi_profiles` | ROI 버전 관리와 재사용 필요 |
| `event_policies` | 정책을 UI에서 검색·버전·승인 관리 |
| `event_assignments` | 이벤트에 여러 기관·담당자 동시 배정 |
| `alert_deliveries` | SMS, Slack, 카카오, Partner API 재시도 큐 필요 |
| `camera_health_logs` | 카메라 가동률·장애 시간 통계 필요 |
| `model_detections` | raw 탐지 성능 분석과 모델 재학습 데이터 필요 |
| `event_media` | 승인된 비식별 이미지·클립 저장 필요 |
| `refresh_tokens` | 자체 인증에서 다중 기기 세션 관리 필요 |
| `audit_logs` | 이벤트 외 관리자 설정·계정 변경 감사 필요 |

## 14. 화면과 테이블 연결

| 화면 | 주요 테이블 |
|---|---|
| `/project` 대시보드 | `hazard_events`, `cameras` |
| `/project/events` | `hazard_events`, `cameras`, `app_users` |
| 이벤트 상세 패널 | `hazard_events`, `event_logs` |
| `/project/cameras` | `cameras`, `organizations` |
| `/project/alerts` | `hazard_events`, `event_logs` |
| 사용자·권한 | `organizations`, `app_users` |
| `/hermes` | 제품 DB가 아닌 runtime JSON 우선 |

## 15. API와 테이블 연결

| API | 데이터 원천 |
|---|---|
| `GET /api/v1/road-hazard-events` | `hazard_events` + 공개 가능한 `cameras` 컬럼 |
| `GET /api/v1/partner-road-alerts` | `hazard_events`를 adapter에서 변환 |
| 이벤트 상태 변경 API | `hazard_events` 갱신 + `event_logs` 생성 |
| 카메라 상태 API | `cameras` |
| 사용자·담당자 API | `app_users`, `organizations` |
| `GET /api/v1/project-status` | runtime JSON |
| `GET /api/v1/private-capture-status` | private runtime 집계 |
| `GET /api/v1/cctv-stream` | DB가 아닌 local-only stream, 공개 기본 `403` |

## 16. 정리된 최종 권장안

ABC_PROJECT의 첫 운영형 MVP는 다음 **5개 테이블**로 시작한다.

```text
organizations
app_users
cameras
hazard_events
event_logs
```

최소화 원칙:

1. ROI는 `cameras.roi_config`에 저장한다.
2. 위험 이벤트 정책은 `cameras.event_policy`에 저장한다.
3. 도로 구간은 초기에는 문자열 ID로 관리한다.
4. 현재 담당자는 `hazard_events`에 직접 저장한다.
5. 모든 상태 변경과 알림 결과는 `event_logs`에 누적한다.
6. 파트너 알림은 이벤트 데이터에서 실시간 변환한다.
7. 실제 프레임·영상·bbox·ROI geometry는 공개 DB 구조에 저장하지 않는다.
8. Hermes 작업 운영 정보는 제품 DB와 분리해 runtime JSON으로 유지한다.

## 17. 통합 정리 메모

이 문서는 기존 dogyeong 폴더의 ERD 관련 두 문서를 하나로 합친 통합본이다.

통합 대상:

```text
ABC_PROJECT_ERD_설계안.md
ABC_PROJECT_최소_ERD_설계안.md
```

정리 결과:

- ERD 설계의 기준 문서는 이 파일 `ABC_PROJECT_ERD_통합_설계안.md`로 본다.
- 핵심 테이블은 `organizations`, `app_users`, `cameras`, `hazard_events`, `event_logs` 5개로 유지한다.
- ROI, 이벤트 정책, 도로 구간, 파트너 알림, Hermes 운영 상태는 MVP 단계에서 별도 제품 DB 테이블로 과분리하지 않는다.
- 웹 화면 구조와 와이어프레임은 별도 문서 `ABC_PROJECT_웹_와이어프레임.md`에서 관리한다.
- 공개 API에는 실제 프레임, 영상, bbox, ROI geometry, private path, token, source URL을 포함하지 않는다.

권장 사용 방식:

1. DB/API 구현 시 이 통합 ERD 문서를 기준으로 한다.
2. 화면 설계나 UX 흐름은 `ABC_PROJECT_웹_와이어프레임.md`를 기준으로 한다.
3. 기존 두 ERD 초안 파일은 참고용으로 남겨둘 수 있으나, 이후 수정은 통합본에만 반영하는 것이 좋다.

## 18. 전체 파일 검토 반영 보강안

`/home/dog0/hermes/ABC_PROJECT/` 내부의 문서, API 코드, 모바일 화면, 검증 스크립트, 테스트 파일을 읽은 결과 현재 ERD에서 보강하면 좋은 부분은 다음과 같다.

### 18.1 보강이 필요한 이유

현재 코드와 문서에는 다음 기능이 이미 API·화면·검증 스크립트 수준으로 존재하거나 요구사항으로 반복 등장한다.

| 확인된 항목 | 관련 파일 예시 | ERD 반영 방향 |
|---|---|---|
| `road_roi=all|lower_road|center_lane` 필터 | `docs/api/road_hazard_events_v1.md`, `mobile_test/app.js`, `vision_demo/model_inference.py` | 이벤트에 적용된 ROI preset/결과를 snapshot으로 남기는 후보 필요 |
| `/api/v1/live-detections` redacted summary | `mock_api/server.py`, `tests/test_mock_api_server.py` | 실제 bbox 저장 금지, transient/runtime 데이터로 분리 |
| `/api/v1/private-capture-status` | `mock_api/server.py`, `scripts/check_mobile_link.sh` | 제품 DB가 아니라 private runtime 집계로 유지 |
| `/api/v1/project-status`와 `/hermes` | `mobile_test/hermes-dashboard.js`, `ai_docs/STATUS_SCHEMA.md` | 제품 DB와 별도 runtime JSON 또는 운영 DB로 분리 |
| `partner-road-alerts.v1` | `docs/api/road_hazard_events_v1.md`, `mobile_test/app.js` | `hazard_events`에서 read model로 변환, 테이블 중복 생성 금지 |
| 공개 artifact privacy validator | `scripts/validate_mobile_artifacts.py`, `scripts/check_mobile_link.sh` | 공개 가능 여부와 redaction flags를 데이터 모델 규칙으로 명시 |
| 카메라 readiness/model readiness | `scripts/check_live_camera_readiness.py`, `mobile_test/hermes-dashboard.js` | 운영 상태는 `/hermes` runtime 계층에 둔다 |

### 18.2 제품 DB와 runtime 운영 상태 분리 원칙

ERD는 제품 DB와 Hermes 운영 상태를 섞지 않는다.

| 구분 | 저장 위치 | 예시 |
|---|---|---|
| 제품 DB | PostgreSQL 또는 SQLite 제품 스키마 | `organizations`, `app_users`, `cameras`, `hazard_events`, `event_logs` |
| 공개 API read model | API adapter/view | `road-hazard-events.v1`, `partner-road-alerts.v1` |
| live detection summary | runtime memory/file, TTL cache | `/api/v1/live-detections` |
| private capture aggregate | runtime JSON 또는 private local scan 결과 | `/api/v1/private-capture-status` |
| Hermes 작업 상태 | `runtime/*.json` 또는 별도 운영 DB | `/api/v1/project-status`, `/hermes` |
| 실제 프레임/영상 | 기본 미저장, 승인 시 private storage | public DB/API 저장 금지 |

따라서 `live_detections`, `project_status`, `worker_status`, `approval_requests`는 이 제품 DB의 기본 테이블로 넣지 않는다. 필요하면 별도 운영 DB 또는 runtime JSON으로 관리한다.

### 18.3 `hazard_events` 보강 컬럼 후보

현재 최소 ERD는 충분히 작지만, 실제 API와 ROI 필터 흐름을 고려하면 아래 컬럼은 MVP 구현 시 추가 후보로 검토할 수 있다.

| 컬럼 | 타입 예시 | 필수 | 목적 |
|---|---|---:|---|
| `roi_preset` | VARCHAR(30) | X | 이벤트 생성 당시 적용된 ROI preset snapshot |
| `roi_matched` | BOOLEAN | X | 도로 ROI 조건을 통과했는지 여부 |
| `dedup_key` | VARCHAR(200) | X | 중복 병합 기준 키. 예: camera+segment+hazard |
| `event_source` | VARCHAR(40) | X | `synthetic_demo`, `private_aggregate`, `live_yolo`, `manual` 등 |
| `confirmed_at` | TIMESTAMPTZ | X | 관리자가 확인한 시각. 로그만으로 부족할 때 사용 |
| `assigned_at` | TIMESTAMPTZ | X | 담당자/기관 배정 시각 |
| `closed_reason` | VARCHAR(40) | X | `resolved`, `false_positive`, `expired`, `duplicate` 등 종료 이유 |

최소 구현에서는 위 정보를 `event_logs.metadata`로도 저장할 수 있다. 다만 대시보드에서 ROI/출처/처리시간 필터가 자주 필요하면 컬럼으로 승격한다.

### 18.4 보강 DDL 후보

최소 5개 테이블 구조를 유지하면서 필요한 경우 아래 migration을 추가한다.

```sql
ALTER TABLE hazard_events
    ADD COLUMN roi_preset VARCHAR(30),
    ADD COLUMN roi_matched BOOLEAN,
    ADD COLUMN dedup_key VARCHAR(200),
    ADD COLUMN event_source VARCHAR(40),
    ADD COLUMN confirmed_at TIMESTAMPTZ,
    ADD COLUMN assigned_at TIMESTAMPTZ,
    ADD COLUMN closed_reason VARCHAR(40);

ALTER TABLE hazard_events
    ADD CONSTRAINT ck_hazard_events_roi_preset CHECK (
        roi_preset IS NULL OR roi_preset IN ('all', 'lower_road', 'center_lane')
    );

ALTER TABLE hazard_events
    ADD CONSTRAINT ck_hazard_events_event_source CHECK (
        event_source IS NULL OR event_source IN (
            'synthetic_demo',
            'private_aggregate',
            'live_yolo',
            'manual'
        )
    );

CREATE INDEX idx_hazard_events_roi_status
    ON hazard_events (roi_preset, status, last_seen_at DESC);

CREATE INDEX idx_hazard_events_dedup_key
    ON hazard_events (dedup_key, last_seen_at DESC);
```

### 18.5 공개 API read model 보강

공개 API는 DB row를 그대로 반환하지 않고 read model로 변환한다.

#### `road-hazard-events.v1`

| API 필드 | DB/계산 원천 | 공개 주의 |
|---|---|---|
| `event_id` | `hazard_events.id` | UUID 또는 public-safe id |
| `road_segment_id` | `hazard_events.road_segment_id` | 정밀 GPS 대신 segment id 우선 |
| `hazard_type` | `hazard_events.hazard_type` | 허용 enum만 |
| `severity` | `hazard_events.severity` | low/medium/high |
| `confidence` | `hazard_events.confidence` | 0~1 |
| `status` | `hazard_events.status` | 공개 가능한 상태만 |
| `roi_filter` | `roi_preset`, `roi_matched` 또는 API 계산 | polygon/bbox 미포함 |
| `privacy` | API layer | 실제 픽셀/path/media/bbox false |

#### `partner-road-alerts.v1`

| API 필드 | DB/계산 원천 |
|---|---|
| `alert_id` | 이벤트 id 기반 public id |
| `source_event_ids` | `hazard_events.id` |
| `navigation_action` | hazard_type + severity 정책 계산 |
| `authority_action` | hazard_type + assigned organization 정책 계산 |
| `priority` | severity + confidence + TTL 계산 |
| `ttl_seconds` | `expires_at - now()` 또는 event policy |
| `public_message` | `hazard_events.public_message` 또는 템플릿 |

### 18.6 공개 금지 데이터 규칙

다음 데이터는 제품 DB에 저장하더라도 공개 DTO에서는 반드시 제거한다. 가능하면 제품 DB에도 저장하지 않고 private runtime/cache에만 둔다.

```text
실제 프레임/영상
bbox, bbox_norm
ROI polygon/mask/geometry
RTSP URL, bridge URL, source_ref 원문
로컬 파일 경로와 파일명
토큰, 쿠키, API key, .env 값
정밀 GPS 좌표
얼굴·번호판 등 식별 가능 픽셀
```

### 18.7 ERD 보강 최종 결론

- 기본 테이블 수는 계속 5개로 유지한다.
- `hazard_events`는 이벤트의 현재 상태와 공개 가능한 summary 중심으로 둔다.
- live detection, private capture, Hermes 작업 상태는 제품 DB 테이블로 만들지 않는다.
- ROI preset과 event source는 실제 필터/통계가 필요하면 `hazard_events` 보강 컬럼으로 추가한다.
- 웹 화면 요구사항이 늘어나도 먼저 API read model과 runtime JSON으로 해결하고, 반복 조회·검색·감사가 필요해질 때만 테이블을 늘린다.

