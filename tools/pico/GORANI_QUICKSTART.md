# 고라니 인식 → 경고음, 어느 컴퓨터에서든 5분 안에

와이파이·서버·터널 없이 **USB 케이블 하나**로 동작하는 최소 구성입니다.
(와이파이가 바뀌는 환경에서는 이 방식이 가장 안정적입니다)

```
[노트북 웹캠] --YOLO--> [gorani_watch.py] --USB 시리얼--> [피코 pico_main.py] --> DFPlayer 경고음 + LED
```

## 1. 피코 준비 (이미 되어 있으면 생략)

- `tools/pico/pico_main.py`를 피코에 `main.py`로 업로드 (Thonny: File > Save as > Raspberry Pi Pico)
- DFPlayer: TX=GP4, RX=GP5, microSD `/mp3/0001.mp3`~`0008.mp3`
- LED(MOSFET)=GP14, LCD(선택)=GP0/GP1

## 2. 새 컴퓨터에서

```bash
git clone https://github.com/tkdtn412/ABC_PROJECT.git
cd ABC_PROJECT
pip install ultralytics opencv-python pyserial
```

## 3. 실행

```bash
python tools/pico/gorani_watch.py --test    # 먼저 경고음 1회 테스트 (카메라 불필요)
python tools/pico/gorani_watch.py --show    # 웹캠 감지 시작 (화면 표시)
```

동물이 화면에 잡히면 자동으로 경고음이 나옵니다. 10초 쿨다운 후 재발동.
옵션: `--camera 1`(웹캠 변경) · `--port COM5`(포트 지정) · `--conf 0.4`(민감도) · `--cooldown 5`

## 문제 해결

| 증상 | 확인 |
|---|---|
| 피코를 찾지 못함 | USB 케이블(데이터용인지), 장치관리자에서 COM 포트 확인, `--port COM5` 직접 지정 |
| 소리가 안 남 | microSD `/mp3/` 폴더의 0001~0008.mp3, DFPlayer 배선(TX4/RX5), 스피커 연결 |
| Thonny가 열려 있음 | Thonny가 시리얼 포트를 점유하면 스크립트가 연결 못 함 → Thonny 종료 후 실행 |
| 고라니를 못 잡음 | COCO 모델이라 horse/dog/cow 등으로 잡힘. `--conf 0.3`으로 낮춰보기. 커스텀 모델 완성 시 `--model best.pt` |

## 참고

- 와이파이 방식(`main.py` = Pico 2 W 폴링)은 네트워크가 바뀔 때마다 SSID/SERVER_URL/토큰 수정이 필요합니다 → `docs/PICO_LAPTOP_CONTROL.md`
- 이 스크립트는 대시보드 서버 없이 단독 동작합니다. 서버 연동 버전은 `apps/ops_dashboard/server.py`의 pico-alert 흐름 참고.
