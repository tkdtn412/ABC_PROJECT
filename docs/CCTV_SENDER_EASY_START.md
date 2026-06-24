# CCTV 현장 PC 센더 쉬운 실행법

이 문서는 **카메라가 연결된 다른 PC**에서 무엇을 받고, 무엇을 실행하면 되는지 아주 쉽게 설명합니다.

목표는 단순합니다.

```text
현장 PC는 영상 송출만 한다.
서버/관리자 대시보드가 등록, DB, 관제 화면을 담당한다.
```

---

## 0. 먼저 알아둘 것

현장 PC에서 수정하거나 개발할 필요는 없습니다.

현장 PC가 해야 할 일은 아래 3개뿐입니다.

```text
1. 프로젝트 파일 다운로드
2. Python / ffmpeg 준비
3. 센더 실행
```

실시간 송출용 센더 파일은 이것입니다.

```text
scripts/c920_stream_sender.py
```

이 파일은 카메라 영상을 서버로 계속 보냅니다.

---

## 1. 관리자 대시보드에서 CCTV 먼저 등록

서버 관리자 대시보드에서 먼저 CCTV를 등록합니다.

```text
http://서버주소:9620/cctv-register
```

예시:

```text
http://54.87.186.216:9620/cctv-register
```

입력할 정보:

```text
CCTV ID
예: cctv-cheongju-osong-001

CCTV 이름
예: 청주 오송역 사거리 CCTV

지역
예: 충청북도 / 청주시

상세 위치
예: 오송역 앞 사거리 북측

위도 / 경도
예: 36.6200 / 127.3270

카메라 장치 이름
예: HD Pro Webcam C920
```

등록하면 서버 DB의 `cameras` 테이블에 저장됩니다.

---

## 2. 현장 PC에 필요한 프로그램 설치

Windows PC 기준입니다.

### 2-1. Python 설치

Python을 설치합니다.

```text
https://www.python.org/downloads/
```

설치할 때 가능하면 아래 옵션을 켭니다.

```text
Add python.exe to PATH
```

설치 확인:

```powershell
python --version
```

정상 예시:

```text
Python 3.11.x
```

---

### 2-2. ffmpeg 설치

ffmpeg도 필요합니다.

Windows에서 가장 쉬운 방법은 아래 중 하나입니다.

#### 방법 A: winget 사용

PowerShell에서 실행:

```powershell
winget install Gyan.FFmpeg
```

#### 방법 B: 직접 다운로드

```text
https://www.gyan.dev/ffmpeg/builds/
```

설치 확인:

```powershell
ffmpeg -version
```

---

## 3. 프로젝트 파일 다운로드

Git이 설치되어 있으면 PowerShell에서 실행합니다.

```powershell
git clone https://github.com/wjswpdbs7-code/ABC_PROJECT.git
```

이미 받은 적이 있으면 폴더로 이동해서 최신 파일을 받습니다.

```powershell
cd ABC_PROJECT
git pull
```

처음 받은 경우:

```powershell
cd ABC_PROJECT
```

중요 파일이 있는지 확인합니다.

```powershell
dir scripts\c920_stream_sender.py
```

파일이 보이면 준비 완료입니다.

---

## 4. 카메라 이름 확인

카메라 장치 이름을 확인합니다.

```powershell
ffmpeg -list_devices true -f dshow -i dummy
```

출력에서 카메라 이름을 찾습니다.

예시:

```text
"HD Pro Webcam C920"
```

이 이름을 실행 명령의 `--windows-device-name`에 넣습니다.

---

## 5. 센더 실행

관리자 대시보드 `/cctv-register` 화면에서 생성된 명령을 복사해서 실행하면 됩니다.

기본 예시는 아래와 같습니다.

```powershell
python scripts/c920_stream_sender.py `
  --server-host 54.87.186.216 `
  --server-port 9620 `
  --camera-id cctv-cheongju-osong-001 `
  --name "청주 오송역 사거리 CCTV" `
  --location "충청북도 청주시 오송역 앞" `
  --windows-device-name "HD Pro Webcam C920" `
  --width 1920 `
  --height 1080 `
  --fps 30 `
  --copy-camera-mjpeg
```

한 줄로 실행해도 됩니다.

```powershell
python scripts/c920_stream_sender.py --server-host 54.87.186.216 --server-port 9620 --camera-id cctv-cheongju-osong-001 --name "청주 오송역 사거리 CCTV" --location "충청북도 청주시 오송역 앞" --windows-device-name "HD Pro Webcam C920" --width 1920 --height 1080 --fps 30 --copy-camera-mjpeg
```

---

## 6. 실행되면 정상 화면

PowerShell에 이런 식으로 나오면 송출이 시작된 것입니다.

```text
c920 raw stream sender started
```

그리고 중간중간 이런 상태가 나옵니다.

```text
"state": "running"
"mode": "raw_mjpeg_stream"
"effective_send_fps": 30
"camera_id": "cctv-cheongju-osong-001"
```

---

## 7. 서버 대시보드에서 확인

관제사는 서버에서 확인합니다.

```text
http://서버주소:9620/cctv-register
```

여기서 CCTV를 고른 뒤:

```text
이 CCTV 영상 보기
```

버튼을 누릅니다.

또는 직접:

```text
http://서버주소:9620/cctv-live?camera_id=cctv-cheongju-osong-001
```

---

## 8. 정상 판정 기준

단순히 실행됐다고 정상은 아닙니다.

서버 화면에서 아래 기준이 보여야 합니다.

```text
해상도: 1920×1080
수신 FPS: 30fps 근접
지연시간: 100ms 이하
중복 프레임: 0
실제 영상이 사용자 화면에 표시됨
```

대시보드 상태는 이렇게 봅니다.

```text
등록됨        : DB에 CCTV 정보 저장 완료
연결 대기     : 현장 PC 센더 실행 전
송출 중       : 영상이 서버로 들어오는 중
품질 확인 중  : 목표 품질 반복 확인 중
정상          : 목표 품질 통과
품질 미달     : FPS/해상도/지연 문제 있음
```

---

## 9. 자주 나는 문제

### 문제 1. 카메라를 못 찾는 경우

카메라 이름이 다를 수 있습니다.

다시 확인합니다.

```powershell
ffmpeg -list_devices true -f dshow -i dummy
```

출력에 나온 이름을 그대로 넣습니다.

```powershell
--windows-device-name "출력에 나온 카메라 이름"
```

---

### 문제 2. 서버 연결 실패

서버 주소가 맞는지 확인합니다.

```powershell
--server-host 54.87.186.216
--server-port 9620
```

같은 사무실 내부 서버라면 공인 IP가 아니라 내부 IP를 써야 할 수 있습니다.

---

### 문제 3. FPS가 낮음

다른 프로그램이 카메라를 사용 중인지 확인합니다.

예:

```text
Zoom
Teams
카메라 앱
브라우저 화상회의
```

이런 프로그램을 끄고 다시 실행합니다.

---

## 10. 현장 PC 담당자가 기억할 한 줄

```text
현장 PC는 scripts/c920_stream_sender.py만 실행해서 서버로 영상 송출만 한다.
```

파일 수정, DB 수정, 서버 작업은 현장 PC에서 하지 않습니다.
