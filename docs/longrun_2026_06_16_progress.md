# 2026-06-16 장시간 자율 개선 진행 로그

## 목표

- AI Hub 다운로드 데이터셋을 활용한 모델/데이터 파이프라인 개선
- 브라우저 live CCTV UI와 오버레이 최신성 개선
- 가능한 명령 기반 검증 수행
- 커밋/푸시 없음

## 진행 메모

- 시작 시 `git status -sb` 확인: `main...origin/main`, 미추적 `.hermes_longrun_task.md` 존재.
- AI Hub 원본 데이터는 `data/aihub_downloads` 아래 ZIP 중심 구조이며 총 수십 GB 규모라 전체 압축 해제는 피함.
- `unzip` 명령은 없음. 표준 라이브러리 `zipfile`로 ZIP 내부 라벨/이미지 구조를 확인함.

## 변경 내용

- `.gitignore`
  - `data/generated_aihub_yolo/`를 ignore 대상에 추가했다.
- `scripts/convert_aihub_to_yolo.py`
  - AI Hub ZIP을 전체 압축 해제하지 않고 직접 읽는 YOLO 샘플 변환기를 추가했다.
  - 178/179 도로 표면/장애물, 645 고라니/멧돼지, 71306 도로부속시설 파손, 557 도로관리객체 계열을 통합 클래스에 매핑한다.
  - `--dry-run`, `--clean`, `--max-images`, `--output-root`, `--per-source-quota`, `--train-ratio`, `--include-class`, `--exclude-class`, `--seed`, `--summary-json`를 지원한다.
  - 같은 dataset 키의 이미지 ZIP을 우선 매칭해 같은 파일명 충돌과 `missing_images` 오해를 줄였다.
  - bbox, wildlife point bbox, crack polyline/segmentation 기반 bbox를 YOLO 형식으로 정규화한다.
  - 실제 변환과 dry-run 모두 `--summary-json` 지정 시 원본 category 빈도, 통합 class 매핑 빈도, 누락 이미지 예시를 기록한다.
- `scripts/validate_yolo_dataset.py`
  - 생성된 YOLO `dataset.yaml` 기준으로 train/val 이미지, 라벨, 객체 수, class distribution, empty label, missing/orphan label, class id/좌표 범위 오류를 검증하는 스크립트를 추가했다.
- `scripts/check_yolo_training_readiness.py`
  - 긴 GPU 학습을 시작하지 않고 YOLO 데이터셋 검증, `ultralytics` 패키지, `yolo` CLI, smoke train 명령, venv 설치 명령을 보고하는 준비 점검 스크립트를 추가했다.
- `docs/aihub_yolo_pipeline.md`
  - 변환 재현 명령, 새 CLI 옵션, 생성 데이터셋 검증 명령, YOLO 학습 준비 점검 명령을 문서화했다.
- `mock_api/server.py`
  - `/api/v1/live-detections` 응답에 `fresh`, `server_time_ms`, `stream_frame_id`, `detector_frame_id`, `input_size` 메타데이터를 추가했다.
  - fresh하지 않은 탐지는 `ok_no_fresh_detections` 상태로 내려 stale overlay를 붙잡지 않도록 했다.
- `mobile_test/app.js`
  - live CCTV overlay가 `fresh === true`이고 TTL 안에 있는 탐지만 그리도록 강화했다.
  - fresh 탐지가 없거나 API 오류가 나면 감지 목록과 canvas overlay를 비운다.
  - UI에 모델 confidence/input size, 탐지 age, detector/stream frame id를 표시한다.
- `tests/test_aihub_converter.py`
  - 합성 ZIP 기반 변환기 단위 테스트를 추가했다.
  - bbox clipping, polyline/segmentation/point bbox 변환, 누락 이미지 기록, deterministic split, class include/exclude, YOLO 데이터셋 검증, 학습 준비 보고서 테스트를 추가했다.
  - dry-run summary JSON 생성 테스트를 추가했다.
- `tests/test_mock_api_server.py`
  - live detection freshness 필드 검증을 추가했다.
  - OpenCV 미설치와 loopback socket 금지 환경은 skip으로 분리했다.

## 생성 산출물

- `data/generated_aihub_yolo/road_hazard_sample/`
  - `--max-images 60 --train-ratio 0.8 --seed 20260616` 기준 생성
  - train 이미지 48장 / train 라벨 48개 / 객체 186개
  - val 이미지 12장 / val 라벨 12개 / 객체 42개
  - 총 이미지 60장, 라벨 박스 228개
  - 클래스 분포: `crack` 91, `pothole` 22, `road_obstacle` 35, `wildlife_gorani` 10, `wildlife_boar` 1, `manhole` 8, `barrier` 37, `traffic_safety_facility` 14, `road_facility_damage` 10
  - `summary.json`, `validation_report.json`, `training_readiness.json` 생성
  - 이 경로는 `.gitignore` 대상이다.

## 실행 명령 및 결과

- `git status -sb`
  - 시작 결과: `main...origin/main`, 미추적 `.hermes_longrun_task.md`.
- `git status -sb`
  - 종료 결과: `.gitignore`, `mobile_test/app.js`, `mock_api/server.py`, `tests/test_mock_api_server.py` 수정, `docs/aihub_yolo_pipeline.md`, `docs/longrun_2026_06_16_progress.md`, `scripts/convert_aihub_to_yolo.py`, `tests/test_aihub_converter.py` 미추적 추가. 기존 미추적 `.hermes_longrun_task.md`는 그대로 둠.
- `git ls-files data/generated_aihub_yolo/road_hazard_sample | wc -l`
  - 통과. tracked 생성 데이터 파일 0개.
- `python3 scripts/convert_aihub_to_yolo.py --dry-run --max-images 60`
  - 이전 실행 통과.
- `python3 scripts/convert_aihub_to_yolo.py --clean --max-images 60`
  - 이전 실행 통과.
- `python3 scripts/convert_aihub_to_yolo.py --dry-run --max-images 60 --train-ratio 0.8 --seed 20260616 --summary-json /tmp/aihub_dry_summary.json`
  - 통과. label ZIP 28개, image ZIP 28개, JSON 60개 확인. 이미지 60장/라벨 박스 228개, missing_images 0, invalid_boxes 4, skipped_categories 21.
  - split: train 48, val 12.
  - `/tmp/aihub_dry_summary.json` 생성 확인. `dry_run=true`, `images=60`, `missing_images=0`.
- `python3 scripts/convert_aihub_to_yolo.py --clean --max-images 60 --train-ratio 0.8 --seed 20260616 --summary-json data/generated_aihub_yolo/road_hazard_sample/summary.json`
  - 통과. ignored 생성 경로에 YOLO 샘플 데이터셋과 summary JSON을 생성했다.
- `python3 scripts/validate_yolo_dataset.py --dataset-yaml data/generated_aihub_yolo/road_hazard_sample/dataset.yaml --report-json data/generated_aihub_yolo/road_hazard_sample/validation_report.json`
  - 통과. 이미지 60장, 라벨 파일 60개, 객체 228개, empty/missing/orphan label 0, invalid/out-of-range row 0.
- `python3 scripts/check_yolo_training_readiness.py --dataset-yaml data/generated_aihub_yolo/road_hazard_sample/dataset.yaml --report-json data/generated_aihub_yolo/road_hazard_sample/training_readiness.json`
  - 데이터셋 검증은 통과.
  - 현재 환경에 `ultralytics` 패키지와 `yolo` CLI가 없어 exit 2. 긴 학습은 실행하지 않음. 보고서에 로컬 venv 설치 명령과 smoke train 명령 기록.
- `awk 'NF != 5 ...' data/generated_aihub_yolo/.../labels/*.txt`
  - 통과. YOLO 라벨 값 범위 오류 없음.
- `python3 -m py_compile scripts/convert_aihub_to_yolo.py mock_api/server.py`
  - 통과.
- `python3 -m py_compile scripts/convert_aihub_to_yolo.py scripts/validate_yolo_dataset.py scripts/check_yolo_training_readiness.py`
  - 통과.
- `python3 -m unittest tests.test_aihub_converter`
  - 통과. 11개 테스트 실행.
- `python3 -m unittest tests.test_aihub_converter tests.test_mock_api_server`
  - 통과. 48개 실행, 2개 skip.
  - skip 사유: 현재 환경에 `cv2` 없음, 샌드박스에서 loopback socket 생성 금지.
- `python3 scripts/validate_mobile_artifacts.py`
  - 통과. 모바일 정적 산출물/fixture 개인정보 안전 검증 통과.
- `python3 scripts/validate_api_contract.py mobile_test/api/v1/road_hazard_events.sample.json`
  - 실패. 명령 인자 형식 오류.
- `python3 scripts/validate_api_contract.py --input mobile_test/api/v1/road_hazard_events.sample.json`
  - 통과. 9개 이벤트 schema/privacy 검증 통과.
- `node --check mobile_test/app.js`
  - 통과. JavaScript 문법 오류 없음.

## 남은 차단 사항

- 현재 실행 환경에서 loopback socket 생성이 금지되어 로컬 HTTP 서버를 띄우고 `curl`로 `/api/v1/live-detections`를 직접 확인하지 못했다.
- 현재 Python 환경에 OpenCV(`cv2`)가 없어 실제 JPEG overlay 렌더링 테스트와 ONNX 추론 실측은 skip됐다.
- 실제 카메라 연결 여부는 확인하지 않았다. 카메라/Windows bridge가 없으면 live CCTV 실화면 검증은 불가하다.
- 이번 seed 기반 60장 샘플에서는 `missing_images=0`이다. 더 큰 변환에서 누락이 다시 늘면 `summary.json`의 `missing_image_examples`로 라벨 ZIP과 이미지 ZIP 세부 묶음 불일치를 먼저 확인한다.
- 현재 Python 환경에 `ultralytics`와 `yolo` CLI가 없어 학습 smoke는 준비 점검까지만 수행했다.

## 권장 다음 명령

```bash
python3 scripts/convert_aihub_to_yolo.py --dry-run --max-images 120 --train-ratio 0.8 --seed 20260616 --summary-json /tmp/aihub_dry_summary_120.json
python3 scripts/convert_aihub_to_yolo.py --clean --max-images 120 --train-ratio 0.8 --seed 20260616 --summary-json data/generated_aihub_yolo/road_hazard_sample/summary.json
python3 scripts/validate_yolo_dataset.py --dataset-yaml data/generated_aihub_yolo/road_hazard_sample/dataset.yaml --report-json data/generated_aihub_yolo/road_hazard_sample/validation_report.json
python3 scripts/check_yolo_training_readiness.py --dataset-yaml data/generated_aihub_yolo/road_hazard_sample/dataset.yaml --report-json data/generated_aihub_yolo/road_hazard_sample/training_readiness.json
python3 -m unittest tests.test_aihub_converter tests.test_mock_api_server
python3 scripts/validate_mobile_artifacts.py
node --check mobile_test/app.js
```

OpenCV/Ultralytics가 설치된 로컬 가상환경에서는 다음을 추가로 실행한다.

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install ultralytics opencv-python
yolo detect train model=yolo11n.pt data=data/generated_aihub_yolo/road_hazard_sample/dataset.yaml epochs=1 imgsz=640 batch=2 workers=0
```

## 2026-06-16 09:34 KST 추가 장시간 개선 결과

- 실행 로그: `logs/abc_5h_worker_20260616_090843.log`
- ZIP 구조 인벤토리: `data/generated_aihub_yolo/aihub_zip_inventory_20260616.json`
- 커밋/푸시: 사용자 지시에 따라 수행하지 않음.
- 원본 데이터: `data/aihub_downloads` ZIP 원본 보존. 전체 압축 해제 없이 Python `zipfile`로 직접 변환.
- 사용 데이터셋: 178, 179 minimal, 179 balanced extra, 645, 71306, 557.

### YOLO 변환 단계

- 120장 단계: 120 images / 457 objects, 검증 오류 0.
- 500장 단계: 479 images / 1,737 objects, 검증 오류 0. 일부 source 가용 이미지 부족.
- 2,000장 단계: 1,729 images / 4,393 objects, 검증 오류 0. 균등 source quota 제한 확인.
- 10,000장 단계: 최초 파일명 충돌로 변환 집계와 실제 파일 수가 불일치하여 출력 stem에 ZIP/JSON 기반 hash를 추가함.
- 전체 dry-run: 57,393 images / 101,049 objects 가능성을 확인했으나 source path 힌트 때문에 `scrofa`, `board`, 정상 시설물 매핑 오류를 발견함.
- 최종 전체 변환: 57,021 images / 100,119 objects, 검증 오류 0.

### 최종 데이터셋 규모

- 경로: `data/generated_aihub_yolo/road_hazard_sample`
- train: 45,640 images / 45,640 label files / 80,058 objects
- val: 11,381 images / 11,381 label files / 20,061 objects
- total: 57,021 images / 57,021 label files / 100,119 objects
- 라벨 품질: empty label 0, missing label 0, orphan label 0, invalid row 0, out-of-range bbox 0.

### Balanced subset

- 경로: `data/generated_aihub_yolo/road_hazard_balanced_subset`
- 생성 명령: `python3 scripts/create_yolo_balanced_subset.py --dataset-yaml data/generated_aihub_yolo/road_hazard_sample/dataset.yaml --output-root data/generated_aihub_yolo/road_hazard_balanced_subset --target-per-class 1000 --clean --mode hardlink`
- hardlink 기반이라 원본 이미지 중복 저장을 최소화함.
- total: 6,933 images / 6,933 label files / 13,300 objects
- split: train 6,861 images / 12,637 objects, val 72 images / 663 objects
- 클래스 분포: `crack` 2,710, `traffic_safety_facility` 1,993, `pothole` 1,922, `road_facility_damage` 1,563, `wildlife_boar` 1,386, `manhole` 1,265, `barrier` 1,084, `wildlife_gorani` 1,012, `road_obstacle` 365
- imbalance: max/min present ratio 7.42:1, 5% 미만 희소 클래스 없음.

### 최종 클래스 분포

- `barrier`: 53,053
- `traffic_safety_facility`: 14,703
- `road_facility_damage`: 10,720
- `manhole`: 6,808
- `wildlife_boar`: 4,310
- `wildlife_gorani`: 4,029
- `pothole`: 3,421
- `crack`: 2,710
- `road_obstacle`: 365
- imbalance: max/min present ratio 145.35:1, 5% 미만 희소 클래스 `road_obstacle`.

### 개선 사항

- `scripts/convert_aihub_to_yolo.py`
  - `dataset.yaml`을 `path: .`로 생성해 검증기/학습기 경로 중복 해석을 방지함.
  - 출력 파일명에 안정 hash를 넣어 동일 stem 이미지가 서로 덮어쓰지 않게 함.
  - source path 힌트가 class label보다 우선되는 문제를 제거함.
  - `board`가 `boar`로 오인되는 부분 문자열 매칭을 단어 단위로 제한함.
  - `scrofa`는 `wildlife_boar`, `inermis`는 `wildlife_gorani`, 정상 안전시설은 `traffic_safety_facility`, 파손 시설은 `road_facility_damage`로 정리함.
- `tests/test_aihub_converter.py`
  - class mapping 회귀 테스트와 duplicate image stem 보존 테스트를 추가함.
- `scripts/create_yolo_balanced_subset.py`
  - 전체 YOLO 데이터셋에서 rare class를 우선 포함하는 hardlink/copy 기반 balanced subset 생성기를 추가함.
- `tests/test_mock_api_server.py`
  - live overlay TTL 만료 시 빈 detection을 반환하는 서버 테스트를 추가함.
  - 모바일 JS가 `fresh`와 TTL 조건을 모두 만족할 때만 overlay를 그리는지 정적 검증을 추가함.

### 학습 준비

- `scripts/check_yolo_training_readiness.py` 실행 결과 데이터셋 검증은 통과.
- blocker: 현재 환경에 `ultralytics` Python package와 `yolo` CLI가 없음.
- 사용자 지시에 따라 패키지 설치는 하지 않았고, 1 epoch smoke train은 실행하지 않음.

### 최종 테스트

- `python3 -m unittest tests.test_aihub_converter tests.test_mock_api_server`: OK, 60 tests, 2 skipped.
- `python3 scripts/validate_mobile_artifacts.py`: PASS.
- `python3 scripts/validate_api_contract.py --input mobile_test/api/v1/road_hazard_events.sample.json`: PASS.
- `node --check mobile_test/app.js`: PASS.
- `python3 scripts/validate_yolo_dataset.py --dataset-yaml data/generated_aihub_yolo/road_hazard_sample/dataset.yaml --report-json data/generated_aihub_yolo/road_hazard_sample/validation_report.json`: PASS.
- `data/generated_aihub_yolo/aihub_zip_inventory_20260616.json`: dataset별 ZIP 수, label/image-like ZIP 수, JSON/image member 수, bad ZIP 수 0 기록.
- `python3 scripts/create_yolo_balanced_subset.py --dataset-yaml data/generated_aihub_yolo/road_hazard_sample/dataset.yaml --output-root data/generated_aihub_yolo/road_hazard_balanced_subset --target-per-class 1000 --clean --mode hardlink`: PASS.
- `python3 scripts/validate_yolo_dataset.py --dataset-yaml data/generated_aihub_yolo/road_hazard_balanced_subset/dataset.yaml --report-json data/generated_aihub_yolo/road_hazard_balanced_subset/validation_report.json`: PASS.

### Blocker

- `ultralytics`/`yolo` CLI 없음: 설치 금지 조건 때문에 smoke train 미실행.
- AI Hub 라벨 중 10,025개는 현재 다운로드된 이미지 ZIP에서 대응 이미지를 찾지 못함. `conversion_summary_full.json`의 `missing_image_examples`에 예시 기록.
- `road_obstacle`은 전체셋/균형 subset 모두 365객체로 절대량이 부족하다. 추가 장애물 원천 데이터 확보 또는 augmentation이 필요하다.

## 2026-06-16 09:54 KST 추가 실행 결과

- 실행 로그: `logs/abc_5h_worker_20260616_094356.log`
- 커밋/푸시: 사용자 지시에 따라 수행하지 않음.
- 원본 데이터: `data/aihub_downloads` 원본 ZIP 보존. 전체 압축 해제 없이 ZIP 직접 읽기 방식 유지.
- 사용 데이터셋: 178, 179 minimal, 179 balanced extra, 645, 71306, 557.

### 변환기 개선

- `scripts/convert_aihub_to_yolo.py`
  - `dataset_645_wildlife_gorani_boar_validation`처럼 한 source 안에 종별 라벨 ZIP이 나뉜 경우, 첫 ZIP이 source quota를 독점하지 않도록 wildlife 라벨 ZIP별 상한을 적용함.
  - 이 수정으로 `VL_01.고라니.zip`이 먼저 quota를 채워 `VL_02.멧돼지.zip`이 샘플링되지 않던 문제를 해결함.
- `tests/test_aihub_converter.py`
  - wildlife source quota가 고라니/멧돼지 라벨 ZIP 양쪽을 모두 포함하는지 회귀 테스트 추가.
- `tests/test_mock_api_server.py`
  - `/api/v1/live-detections` 응답이 stale overlay box를 `fresh=false`, `detections=[]`, `ok_no_fresh_detections`로 정리하는지 직접 테스트 추가.

### 단계별 YOLO 변환/검증

- 120장 단계: 120 images / 454 objects, 검증 오류 0. `wildlife_boar` 12, `wildlife_gorani` 10 포함.
- 500장 단계: 479 images / 1,758 objects, 검증 오류 0. 9개 통합 클래스 모두 포함.
- 2,000장 단계: 1,729 images / 4,428 objects, 검증 오류 0. 9개 통합 클래스 모두 포함.
- 10,000장 단계: 현재 ZIP에서 실제 매칭 가능한 8,006 images / 15,910 objects, 검증 오류 0.
- 최종 10,000장 출력 split: train 6,799 images / 13,460 objects, val 1,207 images / 2,450 objects.

### 최종 10,000장 클래스 분포

- `barrier`: 3,894
- `pothole`: 3,212
- `traffic_safety_facility`: 2,529
- `road_facility_damage`: 1,746
- `wildlife_boar`: 1,301
- `manhole`: 1,139
- `crack`: 920
- `wildlife_gorani`: 844
- `road_obstacle`: 325
- imbalance: max/min present ratio 11.98:1, zero object class 없음.

### 전체 데이터 dry-run

- 변환 가능 추정: 57,021 images / 100,119 objects.
- source 분포: 178=64, 179 balanced extra=2,204, 179 minimal=1,278, 557=29,248, 645=7,610, 71306=16,617.

## 2026-06-16 10:07 KST 추가 실행 결과

- 실행 로그: `logs/abc_5h_worker_20260616_100721.log`
- 커밋/푸시: 사용자 지시에 따라 수행하지 않음.
- 원본 데이터: `data/aihub_downloads` 원본 ZIP 보존. 전체 압축 해제 없이 ZIP 직접 읽기 방식 유지.
- 사용 데이터셋: 178, 179 minimal, 179 balanced extra, 645, 71306, 557.

### ZIP 구조 및 전체 dry-run

- label ZIP 28개, image ZIP 28개 확인.
- 전체 dry-run 결과: 44,439 images / 77,237 objects 변환 가능.
- dry-run source 분포: 178=64, 179 balanced extra=2,204, 179 minimal=1,278, 557=16,666, 645=7,610, 71306=16,617.
- dry-run 클래스 분포: `barrier` 31,876, `traffic_safety_facility` 14,703, `road_facility_damage` 10,720, `manhole` 5,103, `wildlife_boar` 4,310, `wildlife_gorani` 4,029, `pothole` 3,421, `crack` 2,710, `road_obstacle` 365.
- blocker: 179 balanced extra 일부 라벨 10,025개는 현재 다운로드된 이미지 ZIP에서 대응 이미지를 찾지 못함. 최종 생성 세트에는 포함하지 않음.

### 단계별 YOLO 변환/검증

- 120장 단계: 120 images / 454 objects, 검증 오류 0.
- 500장 단계: 479 images / 1,758 objects, 검증 오류 0. 178 source가 64장만 제공되어 목표보다 작음.
- 2,000장 단계: 1,729 images / 4,428 objects, 검증 오류 0. 균등 source quota 한계 확인.
- 10,000장 균등 quota 단계: 8,006 images / 15,910 objects, 검증 오류 0.
- 10,000장 quota 조정 단계: 10,000 images / 21,012 objects, 검증 오류 0.
- 기본 경로 `data/generated_aihub_yolo/road_hazard_sample`은 quota 조정 10,000장 세트로 갱신함.

### 최종 10,000장 클래스 분포

- `barrier`: 4,906
- `pothole`: 3,421
- `traffic_safety_facility`: 3,009
- `crack`: 2,710
- `road_facility_damage`: 2,326
- `manhole`: 1,640
- `wildlife_boar`: 1,543
- `wildlife_gorani`: 1,092
- `road_obstacle`: 365
- imbalance: max/min present ratio 13.44:1, zero object class 없음.

### Balanced subset

- 경로: `data/generated_aihub_yolo/road_hazard_balanced_subset`
- 생성 명령: `python3 scripts/create_yolo_balanced_subset.py --dataset-yaml data/generated_aihub_yolo/road_hazard_sample/dataset.yaml --output-root data/generated_aihub_yolo/road_hazard_balanced_subset --target-per-class 1000 --clean`
- total: 6,744 images / 6,744 label files / 14,641 objects.
- 클래스 분포: `crack` 2,710, `barrier` 2,454, `traffic_safety_facility` 1,986, `pothole` 1,882, `road_facility_damage` 1,560, `wildlife_boar` 1,468, `manhole` 1,202, `wildlife_gorani` 1,014, `road_obstacle` 365.
- imbalance: max/min present ratio 7.42:1.

### 학습 준비

- `scripts/check_yolo_training_readiness.py` 실행 결과 데이터셋 검증은 통과.
- blocker: 현재 환경에 `ultralytics` Python package와 `yolo` CLI가 없음.
- 사용자 지시에 따라 패키지 설치는 하지 않았고, 1 epoch smoke train은 실행하지 않음.

### Live CCTV overlay 확인

- `/api/v1/live-detections` 서버 코드는 TTL 만료 시 `fresh=false`, `detections=[]`, `status=ok_no_fresh_detections`로 응답하도록 확인됨.
- `mobile_test/app.js`는 `payload.fresh === true`, payload age, detector age가 모두 TTL 안에 있을 때만 canvas overlay를 그리도록 확인됨.
- 기존 회귀 테스트가 stale overlay 제거와 모바일 JS fresh+TTL 조건을 검증함.

### 최종 테스트

- `python3 -m unittest tests.test_aihub_converter tests.test_mock_api_server`: OK, 62 tests, 2 skipped.
- `python3 scripts/validate_mobile_artifacts.py`: PASS.
- `python3 scripts/validate_api_contract.py --input mobile_test/api/v1/road_hazard_events.sample.json`: PASS.
- `node --check mobile_test/app.js`: PASS.
- `python3 scripts/validate_yolo_dataset.py --dataset-yaml data/generated_aihub_yolo/road_hazard_sample/dataset.yaml --report-json data/generated_aihub_yolo/road_hazard_sample/validation_report.json`: PASS.
- `python3 scripts/validate_yolo_dataset.py --dataset-yaml data/generated_aihub_yolo/road_hazard_balanced_subset/dataset.yaml --report-json data/generated_aihub_yolo/road_hazard_balanced_subset/validation_report.json`: PASS.

## 2026-06-16 10:36 KST quota 재분배 후 최신 보정

- 실행 로그: `logs/abc_5h_worker_20260616_103600.log`
- 커밋/푸시: 사용자 지시에 따라 수행하지 않음.
- 원본 데이터: `data/aihub_downloads` 원본 ZIP 보존. 전체 압축 해제 없이 ZIP 직접 읽기 유지.

### 변환기/Live CCTV 추가 개선

- `scripts/convert_aihub_to_yolo.py`
  - source별 균등 quota를 먼저 적용한 뒤 목표 이미지 수가 남으면 큰 source에서 자동 보충하도록 개선함.
  - 이 수정으로 10,000장 목표가 8,006장에서 멈추던 문제를 해결함.
- `mock_api/server.py`
  - `/api/v1/live-detections` 기본 응답에도 `stream_frame_id`, `detector_frame_id`, `stream`, `detector`를 항상 포함하도록 고정함.
- `tests/test_mock_api_server.py`
  - live-detections disabled 응답 구조와 stale overlay 응답의 frame id / detector age 검증 추가.

### 단계별 변환/검증

- 120장 단계: 120 images / 454 objects, 검증 오류 0.
- 500장 단계: 479 images / 1,758 objects, 검증 오류 0.
- 2,000장 단계: 1,729 images / 4,428 objects, 검증 오류 0.
- 10,000장 단계, quota 재분배 전: 8,006 images / 15,910 objects, 검증 오류 0.
- 10,000장 단계, quota 재분배 후: 10,000 images / 21,366 objects, 검증 오류 0.

### 최신 10,000장 데이터셋

- 경로: `data/generated_aihub_yolo/road_hazard_sample`
- split: train 8,190 images / 17,811 objects, val 1,810 images / 3,555 objects.
- 라벨 품질: empty label 0, missing label 0, orphan label 0, invalid row 0, out-of-range bbox 0.
- source 분포: 178=64, 179 balanced extra=2,204, 179 minimal=1,278, 557=3,122, 645=1,666, 71306=1,666.
- 클래스 분포: `barrier` 6,389, `pothole` 3,421, `traffic_safety_facility` 2,715, `crack` 2,710, `manhole` 1,875, `road_facility_damage` 1,746, `wildlife_boar` 1,301, `wildlife_gorani` 844, `road_obstacle` 365.

### 최신 Balanced subset

- 경로: `data/generated_aihub_yolo/road_hazard_balanced_subset`
- source: 최신 `data/generated_aihub_yolo/road_hazard_sample`
- target per class: 500
- 규모: 3,524 images / 7,927 objects, 검증 오류 0.
- 클래스 분포: `crack` 2,710, `barrier` 1,352, `traffic_safety_facility` 1,232, `pothole` 938, `wildlife_boar` 896, `road_facility_damage` 806, `manhole` 719, `wildlife_gorani` 509, `road_obstacle` 365.
- `crack`과 `road_obstacle`은 원본 샘플의 available image count가 각각 149/195라 target 500 이미지를 채우지 못함.

### 전체 데이터 dry-run

- 변환 가능 추정: 57,021 images / 100,119 objects.
- source 분포: 178=64, 179 balanced extra=2,204, 179 minimal=1,278, 557=29,248, 645=7,610, 71306=16,617.
- blocker: 179 balanced extra 일부 Mainroad 라벨 10,025개는 현재 다운로드된 이미지 ZIP에서 대응 이미지를 찾지 못함. 예시는 `data/generated_aihub_yolo/full_dry_run_summary.json`에 기록.
- 추가 확인: `scripts/inspect_aihub_zip_inventory.py`에 `member_stem_matching`을 추가해 dataset별 라벨/image stem 교집합을 기록함.
- `dataset_179_road_obstacle_surface_balanced_extra`: label stems 12,418, image stems 2,419, intersection 2,393, label-only 10,025, image-only 26. 따라서 누락 10,025건은 변환 로직 문제가 아니라 현재 다운로드된 ZIP 구성 불일치로 판단함.

### 학습 준비와 blocker

- `scripts/check_yolo_training_readiness.py` 결과: 데이터셋 검증은 통과.
- blocker: 현재 Python 환경에 `ultralytics` package와 `yolo` CLI가 없어 1 epoch smoke train 미실행.

### 최신 최종 테스트

- `python3 -m unittest tests.test_aihub_converter tests.test_mock_api_server`: OK, 63 tests, 2 skipped.
- `python3 scripts/validate_mobile_artifacts.py`: PASS.
- `python3 scripts/validate_api_contract.py --input mobile_test/api/v1/road_hazard_events.sample.json`: PASS.
- `node --check mobile_test/app.js`: PASS.
- `python3 scripts/validate_yolo_dataset.py --dataset-yaml data/generated_aihub_yolo/road_hazard_sample/dataset.yaml --report-json data/generated_aihub_yolo/road_hazard_sample/validation_report.json`: PASS.

### Blocker / 다음 작업

- `ultralytics`/`yolo` CLI 없음: 설치 금지 조건 때문에 smoke train 미실행.
- 전체 실제 변환은 dry-run으로만 확인함. 현재 generated 데이터만 약 24GB 이상이라, 전체 44,439장 실제 복사는 디스크 사용량 확인 후 진행하는 것이 안전함.
- `road_obstacle`은 365객체로 여전히 부족하다. 추가 179/장애물 원천 데이터 확보 또는 augmentation 정책이 필요함.
- class 분포: `barrier` 53,053, `traffic_safety_facility` 14,703, `road_facility_damage` 10,720, `manhole` 6,808, `wildlife_boar` 4,310, `wildlife_gorani` 4,029, `pothole` 3,421, `crack` 2,710, `road_obstacle` 365.
- blocker: 라벨 10,025건은 현재 다운로드된 이미지 ZIP에서 대응 이미지를 찾지 못함.

### 학습 준비

- `scripts/check_yolo_training_readiness.py` 실행 결과, YOLO 데이터셋 자체는 오류 없음.
- blocker: 현재 Python 환경에 `ultralytics` package와 `yolo` CLI가 없음.
- 사용자 지시에 따라 설치하지 않았고, 1 epoch smoke train은 미실행.

### 최종 테스트

- `python3 -m unittest tests.test_aihub_converter tests.test_mock_api_server`: OK, 62 tests, 2 skipped.
- `python3 scripts/validate_mobile_artifacts.py`: PASS.
- `python3 scripts/validate_api_contract.py --input mobile_test/api/v1/road_hazard_events.sample.json`: PASS.
- `node --check mobile_test/app.js`: PASS.
- `python3 scripts/validate_yolo_dataset.py --dataset-yaml data/generated_aihub_yolo/road_hazard_sample/dataset.yaml --report-json data/generated_aihub_yolo/road_hazard_sample/validation_report.json`: PASS.

### 추가 전체 실제 변환

- 디스크 여유 확인 후 `road_hazard_sample`을 전체 가용 데이터셋으로 실제 확장 변환함.
- 최종 출력 경로: `data/generated_aihub_yolo/road_hazard_sample`
- total: 57,021 images / 57,021 label files / 100,119 objects
- split: train 48,515 images / 85,139 objects, val 8,506 images / 14,980 objects
- 검증 결과: empty label 0, missing label 0, orphan label 0, invalid row 0, out-of-range bbox 0
- 클래스 분포: `barrier` 53,053, `traffic_safety_facility` 14,703, `road_facility_damage` 10,720, `manhole` 6,808, `wildlife_boar` 4,310, `wildlife_gorani` 4,029, `pothole` 3,421, `crack` 2,710, `road_obstacle` 365
- 학습 준비 점검: 데이터셋 검증은 통과, `ultralytics`/`yolo` CLI 부재로 smoke train 미실행
- balanced subset 재생성: `data/generated_aihub_yolo/road_hazard_balanced_subset`, 6,934 images / 13,365 objects, 검증 오류 0, max/min present ratio 7.42:1

## 2026-06-16 10:32 KST 재검증 및 추가 개선

- 실행 로그: `logs/abc_5h_worker_20260616_102314.log`
- 커밋/푸시: 사용자 지시에 따라 수행하지 않음.
- 원본 데이터: `data/aihub_downloads` 원본 ZIP 보존. 전체 압축 해제 없이 ZIP 직접 읽기 방식 유지.
- 코드 추가: `scripts/inspect_aihub_zip_inventory.py`
- 테스트 추가: `tests/test_aihub_converter.py`에 ZIP 인벤토리 단위 테스트 추가.

### ZIP 구조 인벤토리

- 명령: `python3 scripts/inspect_aihub_zip_inventory.py --input-root data/aihub_downloads --report-json data/generated_aihub_yolo/aihub_zip_inventory_20260616.json`
- totals: 56 ZIP, label-like ZIP 28, image-like ZIP 28, JSON members 77,880, image members 67,881, bad ZIP 0.
- 사용 데이터셋: 178, 179 highway minimal, 179 balanced extra, 557, 645, 71306.

### 단계별 YOLO 변환/검증

- 120장: 120 images / 454 objects, 검증 오류 0. `road_facility_damage`는 0이라 초소형 smoke 전용으로만 적합.
- 500장: 479 images / 1,758 objects, 검증 오류 0. 9개 통합 클래스 모두 포함.
- 2,000장: 1,729 images / 4,428 objects, 검증 오류 0. 균등 source quota와 178 가용량 한계 확인.
- 10,000장 균등 quota: 8,006 images / 15,910 objects, 검증 오류 0.
- 10,000장 quota-adjusted: 10,000 images / 21,012 objects, 검증 오류 0.
- 전체 dry-run: 57,021 images / 100,119 objects 변환 가능 확인. 실제 전체 복사는 이번 재검증에서는 생략.

### 현재 기본 학습 후보

- 경로: `data/generated_aihub_yolo/road_hazard_sample`
- 규모: 10,000 images / 10,000 label files / 21,012 objects
- split: train 7,967 images / 16,680 objects, val 2,033 images / 4,332 objects
- 라벨 품질: empty label 0, missing label 0, orphan label 0, invalid row 0, out-of-range bbox 0
- 클래스 분포: `barrier` 4,906, `pothole` 3,421, `traffic_safety_facility` 3,009, `crack` 2,710, `road_facility_damage` 2,326, `manhole` 1,640, `wildlife_boar` 1,543, `wildlife_gorani` 1,092, `road_obstacle` 365
- imbalance: max/min present ratio 13.44:1, zero object class 없음.

### Balanced subset

- 경로: `data/generated_aihub_yolo/road_hazard_balanced_subset`
- 명령: `python3 scripts/create_yolo_balanced_subset.py --dataset-yaml data/generated_aihub_yolo/road_hazard_sample/dataset.yaml --output-root data/generated_aihub_yolo/road_hazard_balanced_subset --target-per-class 1000 --clean --mode hardlink`
- 규모: 6,744 images / 6,744 label files / 14,641 objects
- split: train 6,415 images / 13,637 objects, val 329 images / 1,004 objects
- 클래스 분포: `crack` 2,710, `barrier` 2,454, `traffic_safety_facility` 1,986, `pothole` 1,882, `road_facility_damage` 1,560, `wildlife_boar` 1,468, `manhole` 1,202, `wildlife_gorani` 1,014, `road_obstacle` 365
- imbalance: max/min present ratio 7.42:1.

### 학습 준비와 blocker

- `scripts/check_yolo_training_readiness.py` 결과: 데이터셋 검증은 통과.
- blocker: 현재 Python 환경에 `ultralytics` package와 `yolo` CLI가 없어 1 epoch smoke train 미실행.
- blocker: 전체 dry-run 기준 라벨 10,025건은 현재 다운로드된 이미지 ZIP에서 대응 이미지를 찾지 못함. 예시는 `data/generated_aihub_yolo/dry_run_all_summary.json`의 `missing_image_examples`에 기록.
- blocker: `road_obstacle`은 다운로드된 현재 ZIP 안에서 객체 365개가 상한. 추가 장애물 원천 데이터 또는 augmentation 정책 필요.

### Live CCTV overlay

- 서버 `/api/v1/live-detections`는 stale 탐지에 대해 `fresh=false`, `detections=[]`, `status=ok_no_fresh_detections`, `held_previous_detections=false`를 반환하도록 테스트됨.
- `mobile_test/app.js`는 `payload.fresh === true`, payload age, detector age가 모두 `STALE_OVERLAY_MS` 이내일 때만 canvas overlay를 그림.
- 실제 카메라/브릿지 실화면 검증은 환경 미연결로 수행하지 않음.

### 최종 테스트

- `python3 -m unittest tests.test_aihub_converter tests.test_mock_api_server`: OK, 63 tests, 2 skipped.
- `python3 scripts/validate_mobile_artifacts.py`: PASS.
- `python3 scripts/validate_api_contract.py --input mobile_test/api/v1/road_hazard_events.sample.json`: PASS.
- `node --check mobile_test/app.js`: PASS.
- `python3 scripts/validate_yolo_dataset.py --dataset-yaml data/generated_aihub_yolo/road_hazard_sample/dataset.yaml --report-json data/generated_aihub_yolo/road_hazard_sample/validation_report.json`: PASS.
- `python3 scripts/validate_yolo_dataset.py --dataset-yaml data/generated_aihub_yolo/road_hazard_balanced_subset/dataset.yaml --report-json data/generated_aihub_yolo/road_hazard_balanced_subset/validation_report.json`: PASS.
