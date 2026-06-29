# ver0.4 제품 DB 마이그레이션

이 디렉터리는 관제사용 제품 DB의 스키마 골격만 관리한다.

## 현재 파일

- `migrations/001_initial_empty_product_schema.sql`: PostgreSQL + PostGIS용 초기 빈 DB 스키마

## CCTV 등록 폼 현재 범위

- 관제 화면에는 CCTV 등록 폼 골격을 표시한다.
- 저장 비활성 상태이며 실제 PostgreSQL/PostGIS 연결 전에는 행을 만들지 않는다.
- 저장 전 preview 계약은 필수값·좌표 범위·문자 길이를 확인하지만 제품 DB에 쓰지 않는다.
- 저장 API도 비활성 상태로 두며 조건 충족 전에는 요청이 와도 제품 DB 행을 만들지 않는다.
- 관제사 입력 전까지 행 생성 없음이 정상 상태다.

## 실제 DB 런타임 설정 이름

실제 PostgreSQL/PostGIS 값은 git에 넣지 않고 서버 런타임에만 둔다.

- `PRODUCT_DB_DSN`: 실제 접속 문자열 이름만 정의, 값은 `.env.local` 또는 서버 secret에 저장
- `PRODUCT_DB_SSLMODE`: SSL 동작 모드
- `PRODUCT_DB_SCHEMA`: 기본 `public`
- `PRODUCT_DB_CONNECT_TIMEOUT_SECONDS`: 선택 연결 대기 시간

현재 코드는 이 이름들을 계약으로만 노출하며 실제 DB 연결이나 제품 DB 쓰기는 하지 않는다.

## 운영 원칙

- 제품 DB는 처음에 빈 DB 상태로 시작한다.
- 제품 데이터 seed 금지: CCTV, 이벤트, 관할, 조치 로그 행을 자동 생성하지 않는다.
- 관제사가 직접 입력하거나 실제 관제 과정에서 생성된 데이터만 저장한다.
- 원본 영상은 저장하지 않는다.
- 실제 연결 문자열과 키 값은 런타임 환경에만 둔다.

## 적용 전 필요 조건

1. 사용자가 승인한 PostgreSQL/PostGIS 실행 환경
2. 서버 로컬 환경변수에 저장된 DB 접속 정보
3. 운영자가 입력한 실제 CCTV/관할 데이터

현재 안전 구현 범위는 파일 골격과 검증까지이며, 실제 DB 접속 또는 비용이 발생하는 실행은 하지 않는다.
