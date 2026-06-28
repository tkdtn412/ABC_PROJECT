# WEB_WIREFRAME.md

# ABC_PROJECT 웹 와이어프레임 설계서

## 개요

ABC_PROJECT는 두 개의 주요 영역으로 구성한다.

```text
/project
    └─ 도로 위험 관제 시스템

/hermes
    └─ 프로젝트 운영 시스템
```

웹 구현은 화면별 HTML을 분리하고, 공통 레이아웃은 `base.html`에서 관리한다.
CSS는 `static/css/stylesheet.css` 파일에서 통합 관리한다.

---

# 사이트맵

```text
/login

/project
    ├─ Dashboard
    ├─ Events
    ├─ Cameras
    ├─ Alerts
    └─ Settings

/hermes
    ├─ Operations
    ├─ Task Queue
    ├─ Workers
    ├─ Approval Requests
    └─ Reports
```

---

# 0. 파일 구조 설계

본 프로젝트는 Flask, Django, FastAPI 템플릿 구조로 확장 가능하도록 다음 구조를 기본으로 둔다.

```text
project_root/
│
├── app.py
│
├── static/
│   ├── css/
│   │   └── stylesheet.css
│   │
│   ├── js/
│   │   └── main.js
│   │
│   └── images/
│       └── logo.png
│
└── templates/
    ├── base.html
    │
    ├── auth/
    │   ├── login.html
    │   └── register.html
    │
    ├── dashboard/
    │   ├── dashboard.html
    │   ├── events.html
    │   ├── cameras.html
    │   ├── alerts.html
    │   └── statistics.html
    │
    └── admin/
        ├── users.html
        ├── organizations.html
        └── system.html
```

## 0.1 `templates` 역할

| 파일/폴더 | 역할 |
|---|---|
| `templates/base.html` | 전체 페이지 공통 구조 관리 |
| `templates/auth/login.html` | 기관 담당자 로그인 화면 |
| `templates/auth/register.html` | 기관 담당자 회원가입 화면 |
| `templates/dashboard/dashboard.html` | 관제 대시보드 화면 |
| `templates/dashboard/events.html` | 위험 이벤트 목록 및 상세 관리 화면 |
| `templates/dashboard/cameras.html` | 카메라 상태 관리 화면 |
| `templates/dashboard/alerts.html` | 기관 및 내비게이션 알림 관리 화면 |
| `templates/dashboard/statistics.html` | 위험 유형, 도로 구간, 시간대별 통계 화면 |
| `templates/admin/users.html` | 사용자 계정 관리 화면 |
| `templates/admin/organizations.html` | 기관 정보 관리 화면 |
| `templates/admin/system.html` | 서버, DB, API 상태 관리 화면 |

## 0.2 `base.html` 공통 레이아웃

`base.html`은 모든 화면의 공통 뼈대를 담당한다.

포함 내용:

```text
HTML 기본 구조
공통 CSS 연결
공통 JS 연결
상단 Header
좌측 Sidebar
메인 Content 영역
```

예시 구조:

```html
<!DOCTYPE html>
<html lang="ko">
<head>
    <meta charset="UTF-8">
    <title>{% block title %}ABC Road Safety{% endblock %}</title>
    <link rel="stylesheet" href="{{ url_for('static', filename='css/stylesheet.css') }}">
</head>
<body>

    <header class="top-header">
        <div class="logo">ABC Road Safety</div>
        <div class="header-menu">
            <span>관제센터 선택</span>
            <span>알림</span>
            <span>관리자</span>
        </div>
    </header>

    <aside class="sidebar">
        <a href="/dashboard">대시보드</a>
        <a href="/events">이벤트 관리</a>
        <a href="/cameras">카메라 관리</a>
        <a href="/alerts">알림 관리</a>
        <a href="/statistics">통계 분석</a>
        <a href="/admin/system">시스템 관리</a>
    </aside>

    <main class="content">
        {% block content %}
        {% endblock %}
    </main>

    <script src="{{ url_for('static', filename='js/main.js') }}"></script>
</body>
</html>
```

각 화면은 `base.html`을 상속받는다.

```html
{% extends "base.html" %}

{% block title %}
대시보드
{% endblock %}

{% block content %}
<section class="dashboard-layout">
    <h1>도로 위험 관제 대시보드</h1>
</section>
{% endblock %}
```

## 0.3 `static` 역할

| 파일/폴더 | 역할 |
|---|---|
| `static/css/stylesheet.css` | 전체 레이아웃, 다크 테마, 사이드바, 상단 헤더, 지도 영역, 이벤트 카드, CCTV 패널, 모바일 반응형 관리 |
| `static/js/main.js` | 이벤트 클릭, 상세 패널 열기, 필터 적용, 지도 마커 제어, 카메라 썸네일 선택, 알림 표시 |
| `static/images/logo.png` | 서비스 로고 이미지 |

## 0.4 구현 URL 설계

초기 구현 URL은 다음과 같이 둔다.

```text
/login
/register

/dashboard

/events
/cameras
/alerts
/statistics

/admin/users
/admin/organizations
/admin/system
```

와이어프레임의 `/project` 영역은 구현 단계에서 `/dashboard`, `/events`, `/cameras`, `/alerts`, `/statistics` 화면으로 분리한다.
`/hermes` 운영 화면은 별도 운영 대시보드로 분리하거나, 초기에는 `/admin/system`에서 시스템 관리 일부로 표시할 수 있다.

---

# 1. Dashboard

URL

```text
/project
```

구현 파일

```text
templates/dashboard/dashboard.html
```

구현 URL

```text
/dashboard
```

## 목적

실시간 위험 상황 확인

## 역할

```text
지도 중심 관제 화면
KPI 카드
실시간 이벤트
라이브 CCTV
시스템 상태
카메라 썸네일
```

## 화면 구조

```text
┌────────────────────────────────────┐
│ ABC Road Safety                    │
├────────────────────────────────────┤
│ 온라인 카메라      12              │
│ 활성 이벤트        8               │
│ 긴급 이벤트        2               │
│ 평균 대응시간      34초            │
├────────────────────────────────────┤
│ 긴급 이벤트 목록                   │
│                                    │
│ HIGH 낙하물      SEG-102           │
│ HIGH 포트홀      SEG-208           │
│ MED  야생동물    SEG-117           │
├────────────────────────────────────┤
│ 카메라 상태                       │
│ CAM-01 ONLINE                     │
│ CAM-02 OFFLINE                    │
└────────────────────────────────────┘
```

---

# 2. Events

URL

```text
/project/events
```

구현 파일

```text
templates/dashboard/events.html
```

구현 URL

```text
/events
```

## 목적

위험 이벤트 관리

## 역할

```text
전체 위험 이벤트 목록
위험도 필터
상태 필터
이벤트 상세 확인
처리 상태 변경
```

## 화면

```text
┌─────────────────────────────────────────┐
│ 위험 이벤트                              │
├─────────────────────────────────────────┤
│ 유형 ▼ 위험도 ▼ 상태 ▼                  │
├─────────────────────────────────────────┤
│ HIGH │ 낙하물 │ NEW                     │
│ HIGH │ 포트홀 │ IN_PROGRESS             │
│ MED  │ 야생동물 │ CONFIRMED             │
└─────────────────────────────────────────┘
```

---

# 이벤트 상세 패널

```text
┌─────────────────────────────┐
│ HIGH 낙하물                 │
├─────────────────────────────┤
│ 이벤트 ID                   │
│ 카메라 ID                   │
│ 신뢰도                      │
│ 최초 감지 시각              │
│ 최근 감지 시각              │
├─────────────────────────────┤
│ 처리 이력                   │
│                             │
│ 관제사 확인                 │
│ 도로공사 배정               │
├─────────────────────────────┤
│ 확인 완료                   │
│ 조치 시작                   │
│ 해결 완료                   │
└─────────────────────────────┘
```

---

# 3. Cameras

URL

```text
/project/cameras
```

구현 파일

```text
templates/dashboard/cameras.html
```

구현 URL

```text
/cameras
```

## 목적

카메라 상태 확인

## 역할

```text
카메라 목록
온라인/오프라인 상태
최근 수신 시간
ROI 설정 상태
```

## 화면

```text
┌─────────────────────────────┐
│ 카메라 상태                 │
├─────────────────────────────┤
│ CAM-01                      │
│ ONLINE                      │
│ 마지막 수신 2초 전          │
│ ROI center_lane             │
├─────────────────────────────┤
│ CAM-02                      │
│ OFFLINE                     │
│ 마지막 수신 10분 전         │
└─────────────────────────────┘
```

---

# 4. Alerts

URL

```text
/project/alerts
```

구현 파일

```text
templates/dashboard/alerts.html
```

구현 URL

```text
/alerts
```

## 목적

기관 및 내비게이션 알림 확인

## 역할

```text
기관 알림 관리
내비게이션 알림 관리
긴급 알림 목록
알림 전송 상태
```

## 화면

```text
┌─────────────────────────────┐
│ 알림 피드                   │
├─────────────────────────────┤
│ HIGH 낙하물                 │
│ 감속 안내                   │
│ 기관 긴급 확인 요청         │
├─────────────────────────────┤
│ MED 포트홀                  │
│ 점검 요청                   │
└─────────────────────────────┘
```

---

# 5. Statistics

URL

```text
/statistics
```

구현 파일

```text
templates/dashboard/statistics.html
```

## 목적

위험 이벤트 통계 확인

## 역할

```text
위험 유형별 통계
도로 구간별 이벤트 수
시간대별 발생 추이
처리 완료율
```

## 화면

```text
┌─────────────────────────────┐
│ 통계 분석                   │
├─────────────────────────────┤
│ 위험 유형별 통계            │
│ 낙하물 42                   │
│ 포트홀 31                   │
│ 야생동물 12                 │
├─────────────────────────────┤
│ 도로 구간별 이벤트 수       │
│ 시간대별 발생 추이          │
│ 처리 완료율                 │
└─────────────────────────────┘
```

---

# 6. 로그인 / 회원가입 화면

## 6.1 login.html

경로

```text
templates/auth/login.html
```

URL

```text
/login
```

역할

```text
기관 담당자 로그인
이메일 입력
비밀번호 입력
로그인 버튼
회원가입 이동
```

화면 구조

```text
┌──────────────────────┐
│ ABC Road Safety      │
├──────────────────────┤
│ 이메일               │
│ 비밀번호             │
│                      │
│ [로그인]             │
│                      │
│ 회원가입             │
└──────────────────────┘
```

## 6.2 register.html

경로

```text
templates/auth/register.html
```

URL

```text
/register
```

역할

```text
기관 담당자 회원가입
기관명 입력
이름 입력
이메일 입력
비밀번호 입력
역할 선택
가입 신청
```

화면 구조

```text
┌──────────────────────┐
│ 회원가입              │
├──────────────────────┤
│ 기관명                │
│ 이름                  │
│ 이메일                │
│ 비밀번호              │
│ 역할 선택             │
│                      │
│ [가입 신청]           │
└──────────────────────┘
```

---

# 7. 관리자 화면

관리자 화면은 사용자, 기관, 시스템 상태를 관리한다.

## 7.1 users.html

경로

```text
templates/admin/users.html
```

URL

```text
/admin/users
```

역할

```text
사용자 계정 관리
사용자 승인 상태 확인
역할 변경
비활성화 처리
```

## 7.2 organizations.html

경로

```text
templates/admin/organizations.html
```

URL

```text
/admin/organizations
```

역할

```text
기관 정보 관리
기관별 담당자 확인
관제센터 연결 상태 확인
```

## 7.3 system.html

경로

```text
templates/admin/system.html
```

URL

```text
/admin/system
```

역할

```text
서버 상태 관리
DB 상태 관리
API 상태 관리
시스템 로그 요약 확인
```

---

# 8. Hermes Dashboard

URL

```text
/hermes
```

구현 후보

```text
별도 templates/hermes/ 폴더
또는 초기 MVP에서는 templates/admin/system.html 일부
```

## 목적

프로젝트 운영 관리

## 화면

```text
┌────────────────────────────────────┐
│ Hermes Operations                  │
├────────────────────────────────────┤
│ 진행률            68%              │
│ 작업중            3                │
│ Blocker           1                │
│ 승인요청          2                │
├────────────────────────────────────┤
│ Task Queue                         │
│                                    │
│ API Skeleton                       │
│ YOLO Wrapper                       │
│ Dashboard UI                       │
├────────────────────────────────────┤
│ Worker Status                      │
│                                    │
│ backendworker                      │
│ visionworker                       │
│ dashboardworker                    │
└────────────────────────────────────┘
```

---

# 모바일 화면

## Dashboard

```text
┌────────────────────┐
│ ABC Safety         │
├────────────────────┤
│ HIGH 위험 2건      │
│ 활성 이벤트 8건    │
├────────────────────┤
│ 낙하물             │
│ SEG-102            │
│ 92%                │
├────────────────────┤
│ 포트홀             │
│ SEG-208            │
│ 81%                │
├────────────────────┤
│ 홈 이벤트 카메라   │
└────────────────────┘
```

---

# MVP 우선 개발 순서

## 1차

```text
/login
/register
/dashboard
/events
```

## 2차

```text
/cameras
/alerts
```

## 3차

```text
/statistics
/admin/users
/admin/organizations
/admin/system
```

## 4차

```text
/hermes
지도
히트맵
통계분석 고도화
GPS 연동
```

---

# 최종 구조 요약

```text
base.html
    └─ 모든 화면의 공통 뼈대

stylesheet.css
    └─ 전체 디자인 통합 관리

login.html
register.html
    └─ 인증 화면

dashboard.html
events.html
cameras.html
alerts.html
statistics.html
    └─ 관제 주요 화면

users.html
organizations.html
system.html
    └─ 관리자 화면
```

---

# UI 설계 원칙

1. 이벤트 중심 UI
2. 실시간 위험 우선 표시
3. 모바일 우선 설계
4. 개인정보 노출 금지
5. 실제 영상 대신 이벤트 중심 제공
6. 기관 담당자 업무 흐름 중심 설계
7. HTML 파일은 화면 단위로 분리한다.
8. 공통 레이아웃은 `base.html`에서 관리한다.
9. CSS는 `stylesheet.css`에서 통합 관리한다.
10. 로그인과 회원가입은 별도 폴더 `auth`에서 관리한다.
11. 관제 화면은 `dashboard` 폴더에서 관리한다.
12. 관리자 기능은 `admin` 폴더에서 관리한다.
13. 추후 Flask, Django, FastAPI 템플릿 구조로 확장 가능하게 설계한다.
