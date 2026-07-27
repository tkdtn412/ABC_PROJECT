# 노트북에서 Pico 보드 조작하기

이 문서는 **대시보드/AI 서버는 다른 컴퓨터에서 계속 실행**하고, **노트북은 Pico 보드 설정/업로드/확인만 담당**하는 방법입니다.

## 1. 필요한 것

- Pico 2 W 보드
- 노트북
- USB 케이블
- Thonny 또는 `mpremote`
- 이 프로젝트의 Pico 파일:
  - `tools/pico/main.py`
  - 필요하면 `firmware/RPI_PICO2_W-20260406-v1.28.0.uf2`

## 2. 서버 쪽에서 먼저 확인할 것

서버 컴퓨터에서 대시보드가 켜져 있어야 합니다.

```text
http://127.0.0.1:8001/
```

휴대폰/피코가 외부에서 접속하려면 HTTPS 터널 주소가 필요합니다.

현재 예시:

```text
https://por-cad-heroes-christopher.trycloudflare.com
```

이 주소는 임시 주소라서 서버를 다시 켜거나 터널을 다시 만들면 바뀔 수 있습니다. 바뀌면 Pico의 `SERVER_URL`도 다시 바꿔야 합니다.

서버 상태 확인:

```text
https://현재-터널주소/api/pico-alert/status
```

정상이라면 JSON이 열립니다.

## 3. 노트북에서 Pico 파일 수정

노트북에서 `tools/pico/main.py`를 열고 아래 3개를 확인합니다.

```python
WIFI_SSID = "내 와이파이 이름"
WIFI_PASSWORD = "내 와이파이 비밀번호"
SERVER_URL = "https://현재-터널주소"
PICO_WIFI_TOKEN = "서버 .env.local 의 PICO_WIFI_TOKEN 값"
```

토큰 값은 서버 컴퓨터의 `.env.local`에서 `PICO_WIFI_TOKEN=` 줄을 확인해서 그대로 복사합니다.

주의: 이 토큰은 GitHub에 올리지 않습니다.

Pico 배선 기본값:

```python
LCD_SDA_PIN = 1
LCD_SCL_PIN = 0
LCD_ADDR = 0x27
EXTERNAL_LED_PIN = 14
SOUND_MODE = "dfplayer"
DFPLAYER_TX_PIN = 4
DFPLAYER_RX_PIN = 5
DFPLAYER_VOLUME = 24
BUZZER_PIN = 15  # SOUND_MODE = "buzzer"일 때만 쓰는 예비 핀
```

LCD는 코드에서 `GP1/GP0`, `GP0/GP1` 두 조합을 자동으로 스캔합니다. 그래도 LCD가 안 뜨면 LCD 전원, GND, SDA/SCL 배선을 먼저 봅니다.

DFPlayer/LED 배선 기준:

- Pico `GP14` → MOSFET gate → 외부 경고 LED 전원 제어
- Pico `GP4` → 1 kΩ 직렬 저항 → DFPlayer `RX`
- Pico `GP5` ← DFPlayer `TX` (선택, 없어도 재생 명령은 가능)
- DFPlayer microSD: `/mp3/0001.mp3`부터 `/mp3/0008.mp3`
- Pico GND, LM2596 OUT-, DFPlayer GND, MOSFET source는 모두 공통 GND로 묶습니다.
- `GP0`은 LCD SCL로 쓰고 있으므로 DFPlayer RX에 연결하지 않습니다.
- 현재 Pico 코드는 DFPlayer의 `mp3` 폴더 재생 명령을 사용합니다. 야생동물/쓰레기/휴대폰 테스트 알림은 `0001`~`0008` 중 랜덤 재생하고, `0005`, `0006`은 조금 더 자주 나오게 했습니다. 포트홀은 `0003`을 사용합니다.

전원 부품 기준:

- `DC 전원잭 2P 클립터미널 변환 암(5.5/2.1)`은 필수입니다.
- `DC to DC M/F 전원 연장케이블`은 전원선 길이가 부족할 때만 선택입니다.
- LM2596 출력은 DFPlayer/LED를 연결하기 전에 멀티미터로 5V에 맞춥니다.
- DFPlayer 전원 불안정이나 Pico 리셋이 있으면 DFPlayer VCC/GND 가까이에 470 µF 이상 콘덴서를 추가합니다.

## 4. Thonny로 Pico에 넣는 방법

1. Pico를 노트북에 USB로 연결합니다.
2. Thonny 실행
3. 오른쪽 아래 인터프리터를 `MicroPython (Raspberry Pi Pico)` 또는 `Pico W / Pico 2 W`로 선택
4. `tools/pico/main.py` 열기
5. Wi-Fi/서버 주소/토큰 수정
6. `File > Save as...`
7. `Raspberry Pi Pico` 선택
8. 파일 이름을 반드시 `main.py`로 저장
9. Pico 리셋 또는 USB 뺐다 다시 꽂기

정상 부팅이면 LCD에 아래처럼 떠야 합니다.

```text
ABC SAFE ROAD
PICO WIFI
```

Wi-Fi 연결 후:

```text
PICO WIFI READY
192.168.x.x
```

## 5. mpremote로 넣는 방법

노트북에 Python이 있으면:

```powershell
python -m pip install mpremote
```

Pico가 연결된 포트 확인:

```powershell
python -m serial.tools.list_ports
```

파일 업로드:

```powershell
mpremote connect COM포트 fs cp tools/pico/main.py :main.py
mpremote connect COM포트 reset
```

예:

```powershell
mpremote connect COM3 fs cp tools/pico/main.py :main.py
mpremote connect COM3 reset
```

## 6. 서버에서 Pico가 붙었는지 확인

서버 또는 노트북 브라우저에서:

```text
https://현재-터널주소/api/pico-alert/status
```

여기에서 아래 값이 바뀌면 Pico가 서버에 polling 중입니다.

```json
"last_poll_at_kst": "..."
"last_node_id": "pico2w-alert-1"
```

`last_poll_at_kst`가 계속 비어 있으면 Pico가 현재 서버에 접속하지 못하는 상태입니다.

## 7. 테스트 알림 보내기

서버에서 쓰레기 알림이 발생하면 Pico에 전달됩니다.

현재 서버 설정은 쓰레기도 소리/LED가 켜지도록 되어 있어야 합니다.
서버 설정 이름은 호환성 때문에 `BUZZER`로 남아 있지만, 현재 Pico 앱에서는 DFPlayer 소리 재생 시간으로 사용합니다.

```env
PICO_ALERT_TRASH_BUZZER_ENABLED=true
PICO_ALERT_TRASH_LED_ENABLED=true
PICO_ALERT_TRASH_BUZZER_MS=2500
PICO_ALERT_TRASH_LED_SECONDS=5
```

상태 페이지에서 마지막 알림이 이렇게 보이면 서버 payload는 정상입니다.

```json
"kind": "trash",
"line1": "TRASH DETECTED",
"lcd": true,
"led": true,
"buzzer": true,
"buzzer_ms": 2500,
"sound": true,
"sound_ms": 2500,
"sound_track": 0
```

## 8. 증상별 확인

### LED만 짧게 깜빡임

대부분 알림 수신이 아니라 Pico가 대기 중이거나 polling 중이라는 표시입니다.

서버 상태에서 확인:

```json
"delivered": 0,
"last_poll_at_kst": ""
```

이면 Pico가 서버 알림을 아직 가져가지 못한 것입니다.

확인할 것:

- `SERVER_URL`이 현재 터널 주소인지
- `PICO_WIFI_TOKEN`이 서버 `.env.local` 값과 같은지
- Pico가 인터넷 되는 Wi-Fi에 붙었는지
- 터널 주소가 아직 살아 있는지

### LCD가 안 뜸

확인할 것:

- LCD VCC/GND
- SDA/SCL 배선
- I2C 주소 `0x27` 또는 `0x3F`
- LCD 가변저항 밝기

현재 `main.py`는 `GP1/GP0`, `GP0/GP1`을 모두 스캔합니다.

### 소리가 안 남

확인할 것:

- DFPlayer VCC/GND가 LM2596 5V/GND에 연결됐는지
- Pico `GP4`가 DFPlayer `RX`에 연결됐는지
- DFPlayer microSD에 `0001.mp3`, `0002.mp3`, `0003.mp3` 파일이 있는지
- `SOUND_MODE = "dfplayer"`인지
- 서버 payload에 `"sound": true` 또는 `"buzzer": true`가 있는지

서버 payload에 `"sound": false`이고 `"buzzer": false`면 보드는 소리를 내지 않습니다.

### 예전 주소로 붙는 것 같음

Pico 안에 저장된 `main.py`가 예전 파일일 수 있습니다.

다시 `main.py`를 Pico에 저장하고 리셋하세요.

## 9. 핵심 요약

노트북에서 해야 하는 일은 이것뿐입니다.

1. `tools/pico/main.py`에서 Wi-Fi, `SERVER_URL`, token 맞추기
2. Pico에 `main.py`로 저장
3. Pico 리셋
4. `/api/pico-alert/status`에서 `last_poll_at_kst`가 바뀌는지 확인
5. 휴대폰 시연에서 쓰레기 감지하면 Pico가 LCD/LED/DFPlayer를 실행
