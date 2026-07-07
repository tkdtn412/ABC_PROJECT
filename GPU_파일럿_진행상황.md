# ABC ROAD — GPU 분석 파일럿 진행상황

_최종 갱신: 2026-07-07 (웹캠 실시간 분석 안정화 + AWS 서울 올인원 + Elastic IP 완료)_

## 현재 아키텍처 (동작 확인됨) ✅

**AWS 서울 단독 g4dn.2xlarge 올인원** — 분석·번인·대시보드·DB를 한 인스턴스에서 처리.

```
[노트북 웹캠 센더] --MJPEG push--> [워커 :8775] --번인(YOLO+박스)--> localhost
                                                                      │
                                                    forward(JPEG) ↓ (127.0.0.1)
                                        [대시보드 CPU :8001] --same-origin MJPEG--> [브라우저]
                                                    └ 이벤트/메타 → DB(SQLite + Supabase)
[세종 공개 HLS 105대] ---------- 브라우저 hls.js 직접재생 (서버 트래픽 0) ----------> [브라우저]
```

- **분석 대상**: 현재 テスト1 = 웹캠(camera_id=101) 1대. 나머지 105대(세종 HLS)는 브라우저가 원본 HLS 직접재생.
- **핵심 설계 결정 — 영상은 :8001 동일출처로 서빙**: 워커의 :8775 직결 MJPEG는 브라우저가 별도 포트로 붙어야 해서 사용자 네트워크/방화벽에서 막히면 "1프레임도 안 됨"이 됨. 워커·대시보드가 같은 인스턴스라 번인 JPEG를 localhost로 CPU에 넘기고(공짜), 브라우저는 대시보드와 같은 :8001만 사용 → 방화벽 문제 원천 제거. (`FORWARD_INCLUDE_JPEG=1` + `GPU_STREAM_BASE_URL=`빈값)

## 인프라 값 (고정)

| 항목 | 값 |
|---|---|
| 인스턴스 ID | `i-07a20115df81f6298` (g4dn.2xlarge, T4, ap-northeast-2c) |
| **고정 공인 IP (Elastic IP)** | **`3.34.219.65`** (alloc `eipalloc-09591a4c17e40e8c5`) — stop/start해도 불변 |
| SSH | `ssh -i ~/.ssh/abc-road-cctv-key-us-east-1.pem ubuntu@3.34.219.65` (허용 소스IP만 22 개방) |
| 대시보드 | `http://3.34.219.65:8001` (로그인 필요) |
| 워커 스트림(내부용) | `http://3.34.219.65:8775` (브라우저는 이제 미사용, :8001로 통합) |
| 보안그룹 | 22(허용 IP만) / 8001·8775(0.0.0.0) |

## 검증된 것 ✅
- 웹캠 → 워커 수신 → YOLO(yolo11s@960) → 번인 → localhost forward → CPU 저장 → **:8001 동일출처 MJPEG 서빙 (인증 요청으로 30fps 루프·실제 갱신 프레임 확인)**.
- 워커 :8775 외부 도달 ~16fps(백업 경로). 번인 프레임은 정지 아닌 실제 갱신(고유 md5 확인).
- テスト1 레코드 정상: `camera_id=101`, `hls_url=빈값` → MJPEG 셀 렌더.
- 서비스 2개(abc-dashboard, abc-worker) 모두 `enabled` → 인스턴스 부팅 시 자동 기동, `Restart=always`.

## 최신 변경 (2026-07-07 추가) ✅
- **HLS 분석 카메라 추가**: 조치원역 로타리(`camera_id=1`, 1920×1080 세종HLS)를 분석대상에 추가(`run_worker.sh --hls-source '1=...'`). 웹캠(101)과 **2대 동시 AI 분석**.
- **HLS 번인 무끊김 — 재생버퍼(jitter buffer) 구현**: HLS는 세그먼트 버스트로 도착해 "최신 1장" 서빙 시 81% freeze. `server.py`에 `OVERLAY_PLAYOUT`(카메라별 deque) + `stream_dashboard_overlay`가 `OVERLAY_PLAYOUT_FPS`(기본15)로 균일 서빙 → **15fps 완전 균일·freeze 0 검증**. 순서보장 위해 프레임 시퀀스 정렬 + 워커 `--forward-workers 3`. 지연 +약3초(`OVERLAY_PLAYOUT_PREBUFFER=45`).
  - 렌더 분기(`server.py hls_eff`): **분석 카메라=번인 MJPEG 동일출처**(`''`), 비분석=소스 HLS 직접재생(`hls`). 웹캠은 hls_url 없어 자동 MJPEG(연속 push라 재생버퍼 없이 저지연).
- **분류/매핑 코드 재검토·수정**(`abc_gpu_overlay_worker.py`):
  - **person을 '차량'에서 분리** → `'pedestrian'`('보행자'). 정지→사고 휴리스틱에서도 제외(사람을 차량/사고로 오인하던 버그 수정).
  - 이벤트 매핑을 `LABEL_EVENT_MAP` 단일 소스로 통합. **커스텀 학습 대상(포트홀·도로파손·야생동물·로드킬·낙하물·사고차량·라바콘)을 taxonomy·표시·색상·allowlist에 미리 포함** → 커스텀 모델 로드 시 코드 수정 없이 자동 반영. (현 COCO 모델은 미출력, "배관"만 선반영)

## 재시작 절차 (RESTART) — `deploy/RESTART_RUNBOOK.md` 참조
고정 IP + 서비스 auto-start라 마찰 최소:
1. 인스턴스 시작(AWS 콘솔 또는 `aws ec2 start-instances --instance-ids i-07a20115df81f6298 --region ap-northeast-2`). EIP는 그대로 붙어 있음 → IP `3.34.219.65` 불변.
2. 2~3분 대기(부팅 + 서비스 auto-start).
3. 대시보드 접속 `http://3.34.219.65:8001`.
4. 노트북에서 센더 실행(아래 명령, IP 고정이라 그대로 재사용).
5. 대시보드 강력 새로고침 → テスト1 셀 확인.

### 센더 명령 (Windows, ffmpeg C920)
```powershell
python abc_camera_sender.py `
  --capture-engine ffmpeg --ffmpeg-device "HD Pro Webcam C920" --camera-label webcam `
  --width 1920 --height 1080 --camera-fps 30 `
  --transport mjpeg `
  --gpu-ingest-url http://3.34.219.65:8775/api/gpu/frame `
  --camera-id 101 --node-id camera-notebook `
  --push-fps 30 --push-workers 1 `
  --analysis-width 960 --analysis-jpeg-quality 65
```
- `--gpu-ingest-url`는 워커 :8775 (센더→워커 인입은 토큰 불필요). 대시보드 :8001과 별개.
- `--push-workers 1`이 순서 안정(부드러움). 프레임 더 필요하면 2~3 시도(워커 시퀀스 가드가 순서 역전 방어).

## 알려진 이슈 / 남은 일
1. **ITS URL 영구 갱신 불가(서버 IP 차단)**: openapi.its.go.kr가 AWS 서버 IP를 타임아웃 차단, residential IP(노트북)는 통과. ITS 카메라 쓰려면 노트북에서 받아 서버로 push 필요. (현재 분석은 웹캠만이라 미영향)
2. **주행차로 ROI 미설정**(조치원역 등): `ANALYSIS_ROI` 없으면 `in_roi=True`라 갓길 주차차까지 '사고 의심'으로 오탐. → 카메라별 주행차로 폴리곤 지정 필요(재학습 불필요, 설정 이슈). `ANALYSIS_ROI` env로 적용.
3. 커스텀 모델(포트홀·도로파손·야생동물·낙하물·사고차량) 미학습 → 실제 탐지 불가(taxonomy엔 선반영됨). 학습 방법론·데이터·비용은 별도 계획서 논의(조인트 학습으로 기존 차량탐지 망각 방지 + 도메인 파인튜닝).
4. 이벤트 테이블에 테스트 이벤트 7건 존재(운영 전 정리 대상).
5. **비용**: 인스턴스 실행 중 g4dn.2xlarge 과금(~$0.9/h). **정지 중엔 EBS(150GB gp3)~$12/월 + EIP ~$3.6/월만** 과금. 미사용 시 stop.

## 가드레일 메모
자동 모드 차단(사용자가 `!` 또는 콘솔로 실행): 인스턴스 launch/start, 보안그룹 완화, SSH키 등록, 시크릿 임베드. 시크릿은 `.env.local`(gitignore)에만.

---
## 이전 이력 (참고) — RunPod 일본 H100 구조는 폐기됨
초기엔 RunPod 일본(AP-JP-1) H100 + AWS 서울 CPU(t3.medium, 3.34.177.26) 분리 구조였으나, ①CPU 2vCPU가 프레임 전송 75% 드랍 ②RunPod HTTP 프록시 불안정(403) ③일본→서울 경로 지연으로 폐기. AWS 서울 단독 GPU 인스턴스로 통합하며 프레임 드랍·프록시·경로지연을 한 번에 제거. 좌표 오버레이(브라우저가 소스 HLS 직접재생 + 좌표만 폴링)도 시도했으나, 웹캠은 소스 HLS가 없어 번인 MJPEG 동일출처 서빙으로 확정.
