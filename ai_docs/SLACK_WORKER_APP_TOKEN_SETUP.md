# 직원별/역할별 Slack 앱 토큰 생성 계획

작성 목적: 각 Hermes worker를 Slack에서 별도 봇 persona로 보이게 할 때 필요한 Slack 앱과 토큰 생성 절차를 정리한다.

## 중요한 제한

Hermes나 현재 `xoxb-` bot token만으로는 새 Slack 앱 토큰을 자동 발급할 수 없다.
Slack 앱 생성과 토큰 발급은 Slack App 관리자 권한으로 `https://api.slack.com/apps`에서 수행해야 한다.

자동으로 만들 수 없는 값:
- `SLACK_BOT_TOKEN` (`xoxb-...`)
- `SLACK_APP_TOKEN` (`xapp-...`)

Hermes가 준비할 수 있는 것:
- worker별 Hermes profile
- worker별 `.env` 입력 위치
- Slack App Manifest 템플릿
- 발급 후 토큰 검증 명령
- gateway 실행/상태 확인 명령

## 권장 worker별 Slack 앱 매핑

| Hermes profile | Slack 앱 이름 | Slack Bot Display Name | 용도 |
|---|---|---|---|
| `backendworker` | `ABC Backend Worker` | `abc-backend-worker` | API/DB/mock server |
| `visionworker` | `ABC Vision Worker` | `abc-vision-worker` | CCTV/OpenCV/모델 |
| `dashboardworker` | `ABC Dashboard Worker` | `abc-dashboard-worker` | UI/대시보드 |
| `devopsworker` | `ABC DevOps Worker` | `abc-devops-worker` | 서버/터널/배포 |
| `qaworker` | `ABC QA Worker` | `abc-qa-worker` | 테스트/검증 |
| `docsworker` | `ABC Docs Worker` | `abc-docs-worker` | 문서/보고서 |

주의:
- 같은 Slack App Token을 여러 Hermes gateway에서 공유하면 안 된다.
- 각 worker가 Slack에서 직접 DM 가능한 별도 봇이어야 한다면 앱도 토큰도 각각 따로 발급한다.
- 일반 운영은 manager만 Slack에 연결하고 worker는 내부 작업자로 두는 방식이 더 안정적이다.

## 공통 Slack App Manifest 템플릿

Slack 앱 생성 화면에서 `Create New App` → `From an app manifest`를 선택하고 아래 템플릿의 `display_information.name`, `features.bot_user.display_name`만 worker별로 바꾼다.

```yaml
display_information:
  name: ABC Backend Worker
features:
  bot_user:
    display_name: abc-backend-worker
    always_online: true
oauth_config:
  scopes:
    bot:
      - app_mentions:read
      - channels:history
      - channels:read
      - chat:write
      - groups:history
      - im:history
      - im:read
      - im:write
      - users:read
settings:
  event_subscriptions:
    bot_events:
      - app_mention
      - message.channels
      - message.groups
      - message.im
  interactivity:
    is_enabled: true
  org_deploy_enabled: false
  socket_mode_enabled: true
  token_rotation_enabled: false
```

## worker별 생성 절차

각 worker마다 반복한다.

1. Slack 앱 생성
   - https://api.slack.com/apps
   - Create New App
   - From an app manifest
   - Workspace 선택
   - 위 manifest 적용

2. Bot Token 발급
   - OAuth & Permissions
   - Install to Workspace 또는 Reinstall to Workspace
   - `Bot User OAuth Token` 복사
   - 값은 `xoxb-`로 시작해야 한다.

3. App-Level Token 발급
   - Basic Information
   - App-Level Tokens
   - Generate Token and Scopes
   - scope: `connections:write`
   - 값은 `xapp-`로 시작해야 한다.

4. worker profile `.env`에 저장

예: backendworker

```dotenv
SLACK_BOT_TOKEN=<xoxb-...>
SLACK_APP_TOKEN=<xapp-...>
SLACK_ALLOWED_USERS=<관리자 Slack member ID 또는 허용 직원 ID 목록>
# 운영 중에는 가능하면 false/미설정 권장
GATEWAY_ALLOW_ALL_USERS=false
```

profile별 env 경로 확인:

```bash
hermes --profile backendworker config env-path
hermes --profile visionworker config env-path
hermes --profile dashboardworker config env-path
hermes --profile devopsworker config env-path
hermes --profile qaworker config env-path
hermes --profile docsworker config env-path
```

## 토큰 저장 후 검증 명령

각 profile마다 실행한다.

```bash
PROFILE=backendworker
ENV=$(hermes --profile "$PROFILE" config env-path)
set -a; . "$ENV"; set +a
python3 - <<'PY'
import os, json, urllib.request
bot = os.environ.get('SLACK_BOT_TOKEN', '')
app = os.environ.get('SLACK_APP_TOKEN', '')
for name, value, prefix in [('SLACK_BOT_TOKEN', bot, 'xoxb-'), ('SLACK_APP_TOKEN', app, 'xapp-')]:
    print(name, 'present=', bool(value), 'prefix_ok=', value.startswith(prefix), 'len=', len(value))
req = urllib.request.Request('https://slack.com/api/auth.test', headers={'Authorization': 'Bearer ' + bot})
print('bot_auth=', json.loads(urllib.request.urlopen(req, timeout=20).read().decode()).get('ok'))
req = urllib.request.Request('https://slack.com/api/apps.connections.open', data=b'', headers={'Authorization': 'Bearer ' + app, 'Content-Type': 'application/x-www-form-urlencoded'})
print('socket_open=', json.loads(urllib.request.urlopen(req, timeout=20).read().decode()).get('ok'))
PY
```

## gateway 실행

각 worker 앱을 Slack에서 직접 DM 가능하게 만들려면 worker별 gateway를 따로 실행해야 한다.

```bash
hermes --profile backendworker gateway run
```

foreground 검증 후 서비스 설치:

```bash
printf 'y\ny\n' | hermes --profile backendworker gateway install --force
hermes --profile backendworker gateway status
```

나머지 worker도 동일하게 반복한다.

## 현재 권장 상태

현재는 자동 작업을 일시중단한 상태이므로, worker별 Slack 앱을 실제로 붙이기 전에 먼저 다음을 권장한다.

1. manager 대시보드의 작업 상태 표시가 정확히 paused/working을 반영하는지 확인.
2. manager loop 주기를 1분에서 30분 이상으로 낮추기.
3. worker heartbeat/Kanban 상태를 붙인 뒤 worker 앱을 연결.

이 순서를 지키면 Slack 앱을 여러 개 만들어도 “누가 작업 중인지”가 더 명확하게 표시된다.
