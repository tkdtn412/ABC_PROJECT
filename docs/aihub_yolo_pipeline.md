# AI Hub YOLO 데이터 변환 파이프라인

`scripts/convert_aihub_to_yolo.py`는 내려받은 AI Hub ZIP을 전체 압축 해제하지 않고 JSON 라벨과 필요한 이미지만 샘플링해 YOLO 학습 구조로 변환한다.

## 기본 명령

```bash
python3 scripts/convert_aihub_to_yolo.py --dry-run --max-images 40
python3 scripts/convert_aihub_to_yolo.py --clean --max-images 80
```

생성 위치는 기본적으로 `data/generated_aihub_yolo/road_hazard_sample`이다. 이 경로는 git에 커밋하지 않는 생성 산출물로 사용한다.

## 권장 샘플 변환/검증 명령

ZIP 전체를 풀지 않고 같은 dataset 키의 이미지 ZIP을 우선 매칭한다. AI Hub Training/Validation 폴더 기준을 그대로 쓰려면 `--train-ratio`를 생략하고, 재현 가능한 무작위 train/val 분할이 필요하면 아래처럼 seed와 ratio를 명시한다.

원본 ZIP 구조만 먼저 확인하려면 다음 인벤토리 명령을 사용한다. 이 명령은 ZIP을 압축 해제하지 않는다.

```bash
python3 scripts/inspect_aihub_zip_inventory.py \
  --input-root data/aihub_downloads \
  --report-json data/generated_aihub_yolo/aihub_zip_inventory_20260616.json
```

```bash
python3 scripts/convert_aihub_to_yolo.py \
  --dry-run \
  --max-images 60 \
  --train-ratio 0.8 \
  --seed 20260616 \
  --summary-json /tmp/aihub_dry_summary.json

python3 scripts/convert_aihub_to_yolo.py \
  --clean \
  --max-images 60 \
  --train-ratio 0.8 \
  --seed 20260616 \
  --summary-json data/generated_aihub_yolo/road_hazard_sample/summary.json

python3 scripts/validate_yolo_dataset.py \
  --dataset-yaml data/generated_aihub_yolo/road_hazard_sample/dataset.yaml \
  --report-json data/generated_aihub_yolo/road_hazard_sample/validation_report.json
```

추가 옵션:

- `--output-root`: 생성 데이터셋 위치 변경
- `--per-source-quota dataset_...=N`: 특정 AI Hub 묶음의 샘플 상한 지정
- `--include-class pothole,crack`: 지정한 통합 클래스만 포함
- `--exclude-class traffic_safety_facility`: 지정한 통합 클래스 제외
- `--train-ratio 0.8 --seed 20260616`: 경로 해시 기반 deterministic split
- `--summary-json PATH`: 변환 summary JSON 저장 위치 지정

기본 동작은 source별 균등 quota로 먼저 샘플링한 뒤, 목표 이미지 수가 남으면 작은 source의 부족분을 큰 source에서 자동 보충한다. 특정 source를 반드시 고정 상한으로 제한해야 할 때만 `--per-source-quota`를 사용한다.

`summary.json`에는 원본 category 빈도, 통합 class 매핑 빈도, split/source/class 분포, 누락 이미지 예시가 기록된다. `missing_images`가 높으면 라벨 ZIP과 이미지 ZIP의 dataset 키 또는 AI Hub 세부 묶음이 서로 다른 경우가 많으므로 `missing_image_examples`를 먼저 확인한다. `inspect_aihub_zip_inventory.py`의 `member_stem_matching`은 dataset별 라벨 stem/image stem 교집합과 차집합 예시를 기록하므로, 원본 ZIP 누락인지 매칭 로직 문제인지 먼저 구분할 때 사용한다.

## 10,000장 샘플 재현 명령

```bash
python3 scripts/convert_aihub_to_yolo.py \
  --input-root data/aihub_downloads \
  --output-root data/generated_aihub_yolo/road_hazard_sample \
  --max-images 10000 \
  --clean \
  --train-ratio 0.82 \
  --summary-json data/generated_aihub_yolo/road_hazard_sample/conversion_summary.json

python3 scripts/validate_yolo_dataset.py \
  --dataset-yaml data/generated_aihub_yolo/road_hazard_sample/dataset.yaml \
  --report-json data/generated_aihub_yolo/road_hazard_sample/validation_report.json
```

2026-06-16 현재 다운로드된 ZIP 기준 결과는 10,000 images / 21,366 objects이며, empty/missing/orphan label과 bbox 범위 오류는 0이다. 전체 dry-run 상한은 57,021 images / 100,119 objects로 확인했다. `dataset_179_road_obstacle_surface_balanced_extra`는 라벨 stem 12,418개, 이미지 stem 2,419개, 교집합 2,393개라 현재 다운로드된 ZIP만으로는 라벨 10,025개가 이미지와 매칭되지 않는다.

## 지원 클래스

```text
crack
pothole
road_obstacle
wildlife_gorani
wildlife_boar
manhole
barrier
traffic_safety_facility
road_facility_damage
```

## YOLO 학습 스모크 명령

먼저 학습을 시작하지 않는 준비 점검을 실행한다.

```bash
python3 scripts/check_yolo_training_readiness.py \
  --dataset-yaml data/generated_aihub_yolo/road_hazard_sample/dataset.yaml \
  --report-json data/generated_aihub_yolo/road_hazard_sample/training_readiness.json
```

현재 환경에 `ultralytics` 또는 `yolo` CLI가 없으면 이 스크립트는 blocker와 설치 명령을 출력한다. 전역 설치 대신 로컬 가상환경을 사용한다.

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install ultralytics opencv-python
```

Ultralytics가 설치된 로컬 가상환경에서만 짧은 학습 smoke를 실행한다. 긴 GPU 학습은 하지 않는다.

```bash
yolo detect train model=yolo11n.pt data=data/generated_aihub_yolo/road_hazard_sample/dataset.yaml epochs=1 imgsz=640 batch=2 workers=0
```

현재 저장소에는 `.pt/.onnx` 모델이 git ignore 대상이다. 학습 산출물과 AI Hub 원본/생성 데이터는 커밋하지 않는다.
