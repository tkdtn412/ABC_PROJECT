# 재시작 Runbook — AWS 서울 올인원 GPU 인스턴스

정지했던 인스턴스를 다시 켜서 웹캠 실시간 분석 대시보드를 복구하는 절차.
**Elastic IP(고정) + systemd auto-start** 덕분에 재구성 없이 켜기만 하면 됨.

## 고정 값
| 항목 | 값 |
|---|---|
| 인스턴스 ID | `i-07a20115df81f6298` (g4dn.2xlarge, ap-northeast-2c) |
| 고정 공인 IP | `3.34.219.65` (Elastic IP, stop/start 불변) |
| SSH 키 | `~/.ssh/abc-road-cctv-key-us-east-1.pem` |
| 대시보드 | `http://3.34.219.65:8001` |
| 리전 | ap-northeast-2 (서울) |

## 시작 절차
1. **인스턴스 시작** — 둘 중 하나:
   - AWS 콘솔: EC2 → 인스턴스 `i-07a20115df81f6298` 선택 → 인스턴스 상태 → 시작.
   - CLI(AWS 자격 있는 곳): `aws ec2 start-instances --instance-ids i-07a20115df81f6298 --region ap-northeast-2`
   - EIP는 정지 중에도 붙어 있어 시작하면 IP `3.34.219.65` 그대로.
2. **2~3분 대기** — 부팅 + systemd가 `abc-dashboard`, `abc-worker` 자동 기동(둘 다 `enabled`, `Restart=always`). GPU 워커는 YOLO 로드에 ~15초.
3. **동작 확인**:
   ```bash
   ssh -i ~/.ssh/abc-road-cctv-key-us-east-1.pem ubuntu@3.34.219.65 \
     'for s in abc-dashboard abc-worker; do echo "$s: $(systemctl is-active $s)"; done'
   ```
   둘 다 `active`면 OK. 대시보드 `http://3.34.219.65:8001` 접속(302→로그인).
4. **노트북 센더 실행**(Windows PowerShell) — IP 고정이라 이전 명령 그대로:
   ```powershell
   python abc_camera_sender.py `
     --capture-engine ffmpeg --ffmpeg-device "HD Pro Webcam C920" --camera-label webcam `
     --width 1920 --height 1080 --camera-fps 30 --transport mjpeg `
     --gpu-ingest-url http://3.34.219.65:8775/api/gpu/frame `
     --camera-id 101 --node-id camera-notebook `
     --push-fps 30 --push-workers 1 --analysis-width 960 --analysis-jpeg-quality 65
   ```
5. **대시보드 강력 새로고침**(Ctrl+F5) → テスト1 셀에서 번인 분석 영상 확인.

## 정지 절차 (미사용 시 과금 절약)
```bash
aws ec2 stop-instances --instance-ids i-07a20115df81f6298 --region ap-northeast-2
```
- 정지 중 과금: EBS 150GB gp3(~$12/월) + EIP 미사용분(~$3.6/월)만. 컴퓨팅 과금 없음.
- EIP는 유지(다음 시작 시 같은 IP). EIP를 완전히 놓으려면 `aws ec2 release-address --allocation-id eipalloc-09591a4c17e40e8c5` (그러면 고정 IP 사라짐).

## 문제 해결
- 영상 "1프레임도 안 됨": 브라우저가 :8775 직결이 아닌 :8001 동일출처를 쓰는지 확인. `.env.local`의 `GPU_STREAM_BASE_URL=`(빈값)이어야 함. 워커는 `FORWARD_INCLUDE_JPEG=1`.
- 워커가 센더 프레임 못 받음: 센더 `--gpu-ingest-url` IP가 `3.34.219.65`인지, 워커 :8775 LISTEN 중인지 확인.
- 동일출처 서빙 점검(인증 필요): `/stream/dashboard-overlay.mjpg?camera_id=101`는 로그인 세션 필수 — 무인증 curl은 401이 정상.
- 서비스 로그: `journalctl -u abc-worker -n 50` / `journalctl -u abc-dashboard -n 50`.
