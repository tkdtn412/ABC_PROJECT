# AI Hub 선택 다운로드 선별안 - 2026-06-15

목적: ABC_PROJECT 도로 장애물/노면 파손/야생동물 탐지 실험용 최소 데이터만 다운로드한다.

현재 저장공간:
- WSL 루트 `/`: 약 931GB 여유
- Windows C: `/mnt/c`: 약 344GB 여유
- 사용자 요청 기준: 약 300GB 여유 고려

전략:
- 전체 1TB+ 다운로드 금지
- 이미지/원천데이터와 라벨링데이터를 반드시 쌍으로 다운로드
- 우선 압축 기준 약 35GB 내외만 다운로드
- 압축 해제까지 고려해도 300GB 안에 들어오는 조합으로 시작

---

## 1순위: 도로장애물/표면 인지 영상 - 수도권

Dataset:
- datasetkey: `179`
- 이름: `도로장애물/표면 인지 영상(수도권)`

선정 이유:
- 프로젝트의 핵심인 도로 장애물/표면 인지와 가장 직접적으로 맞음
- Highway 파일 중 작은 단위가 있어 빠른 실험 가능
- 이미지와 라벨 filekey 쌍이 명확함

### Training Highway 소형 조합

| 구분 | 파일 | 용량 | filekey |
|---|---|---:|---:|
| 이미지 | 2.Highway_A01.zip | 19 MB | 36860 |
| 라벨 | 2.Highway_A01.zip | 16 KB | 36941 |
| 이미지 | 2.Highway_G01.zip | 155 MB | 36862 |
| 라벨 | 2.Highway_G01.zip | 116 KB | 36943 |
| 이미지 | 2.Highway_H01.zip | 142 MB | 36863 |
| 라벨 | 2.Highway_H01.zip | 101 KB | 36944 |
| 이미지 | 2.Highway_V01.zip | 29 MB | 36867 |
| 라벨 | 2.Highway_V01.zip | 20 KB | 36948 |
| 이미지 | 2.Highway_Y01.zip | 199 MB | 36868 |
| 라벨 | 2.Highway_Y01.zip | 172 KB | 36949 |
| 이미지 | 2.Highway_E01.zip | 889 MB | 36861 |
| 라벨 | 2.Highway_E01.zip | 619 KB | 36942 |

압축 합계 대략: 1.43GB + 라벨 1MB 미만

### Validation Highway 소형 조합

| 구분 | 파일 | 용량 | filekey |
|---|---|---:|---:|
| 이미지 | C_Highway_B01.zip | 28 MB | 36674 |
| 라벨 | C_Highway_B01.zip | 31 KB | 36721 |
| 이미지 | 2.Highway_F01.zip | 4 MB | 36738 |
| 라벨 | 2.Highway_F01.zip | 3 KB | 36727 |

추천 filekey:
```text
36860,36941,36862,36943,36863,36944,36867,36948,36868,36949,36861,36942,36674,36721,36738,36727
```

---

## 2순위: 야생동물 활동 영상 데이터

Dataset:
- datasetkey: `645`
- 이름: `야생동물 활동 영상 데이터`

선정 이유:
- 현재 COCO YOLO는 사슴/고라니를 `cow`, `dog`, `cat`, `giraffe` 등으로 부정확하게 잡음
- 한국 도로 환경에서 중요한 고라니/멧돼지 데이터를 따로 확보할 필요 있음
- 처음에는 Validation부터 받아 라벨 구조와 변환 가능성을 확인하는 것이 효율적

### Validation 고라니/멧돼지

| 구분 | 파일 | 용량 | filekey |
|---|---|---:|---:|
| 이미지/영상 | VS_01.고라니.zip | 3 GB | 56783 |
| 라벨 | VL_01.고라니.zip | 5 MB | 56771 |
| 이미지/영상 | VS_02.멧돼지.zip | 3 GB | 56784 |
| 라벨 | VL_02.멧돼지.zip | 4 MB | 56772 |

추천 filekey:
```text
56783,56771,56784,56772
```

---

## 3순위: 지자체 도로부속시설물 파손 데이터

Dataset:
- datasetkey: `71306`
- 이름: `지자체 도로부속시설물 파손 데이터`

선정 이유:
- 도로부속시설 파손 탐지에 직접적
- 원천데이터 zip이 4~6GB 단위로 비교적 쪼개져 있음
- 라벨 zip이 8~12MB로 작아 이미지+라벨 쌍 실험에 적합

### 최소 train/validation 쌍

| 구분 | 파일 | 용량 | filekey |
|---|---|---:|---:|
| Training 이미지 | TS_AM_AM_sedan_1.zip | 5 GB | 497107 |
| Training 라벨 | TL_AM_AM_sedan_1.zip | 12 MB | 497142 |
| Validation 이미지 | VS_AM_AM_sedan_1.zip | 4 GB | 497177 |
| Validation 라벨 | VL_AM_AM_sedan_1.zip | 8 MB | 497183 |

추천 filekey:
```text
497107,497142,497177,497183
```

---

## 4순위: 지자체 도로 정비 AI 학습용 데이터

Dataset:
- datasetkey: `557`
- 이름: `지자체 도로 정비 AI 학습용 데이터`

선정 이유:
- 도로관리객체/도로 정비 영역과 관련 있음
- 다만 Training 원천데이터는 17GB부터 시작하므로 도로장애물/야생동물보다 후순위

### CASE2 도로관리객체 최소 쌍

| 구분 | 파일 | 용량 | filekey |
|---|---|---:|---:|
| Validation 이미지 | VS03_지자체도로정비AI데이터_CASE2(도로관리객체).zip | 2 GB | 62179 |
| Validation 라벨 | VL03_지자체도로정비AI데이터_CASE2(도로관리객체).zip | 7 MB | 34345 |
| Training 이미지 | TS06_지자체도로정비AI데이터_CASE2(도로관리객체).zip | 17 GB | 34308 |
| Training 라벨 | TL06_지자체도로정비AI데이터_CASE2(도로관리객체).zip | 60 MB | 34300 |

추천 filekey:
```text
62179,34345,34308,34300
```

---

## 전체 1차 추천 다운로드 세트

압축 기준 대략:
- dataset 179: 약 1.46GB
- dataset 645: 약 6.01GB
- dataset 71306: 약 9.02GB
- dataset 557: 약 19.07GB
- 총합: 약 35.6GB

압축 해제/중간 파일까지 2~3배 고려:
- 약 70~110GB 예상
- 300GB 여유공간 안에서 안전

---

## 실제 다운로드 결과

실행일: 2026-06-15

현재 실제로 받은 데이터는 AI Hub 승인 상태를 기준으로 dataset 179이다.

### 다운로드 성공

1. `dataset_179_road_obstacle_surface_highway_minimal`
   - datasetkey: `179`
   - 압축 크기: 약 1.433GB
   - zip: 16개
   - 이미지 zip: 8개
   - 라벨 zip: 8개
   - 이미지 수: 1,295장
   - JSON 라벨 수: 1,295개

2. `dataset_179_road_obstacle_surface_balanced_extra`
   - datasetkey: `179`
   - 압축 크기: 약 2.776GB
   - zip: 26개
   - 이미지 zip: 13개
   - 라벨 zip: 13개
   - 이미지 수: 2,500장
   - JSON 라벨 수: 12,499개

총 다운로드 크기:
- 약 4.209GB
- WSL 루트 여유공간: 약 927GB 남음

### 라벨 구조 확인

dataset 179 라벨은 다음 구조다.

```json
{
  "info": {...},
  "images": {
    "file_name": "...png",
    "height": 720,
    "width": 1280,
    "id": 1
  },
  "annotations": [
    {
      "bbox": [x, y, width, height],
      "category_id": 8,
      "area": ...,
      "is_crowd": 0
    }
  ],
  "categories": [...]
}
```

프로젝트에 바로 유용한 클래스:
- `Animals(Dolls)`
- `Person`
- `Garbage bag & sacks`
- `Construction signs & Parking prohibited board`
- `Traffic cone`
- `Box`
- `Stones on road`
- `Pothole on road`
- `Filled pothole`
- `Manhole`
- `Crack`

### 다운로드 실패/보류

다음 데이터셋은 AI Hub 웹사이트에서 데이터 승인 신청이 완료되어야 한다.

- dataset 645 `야생동물 활동 영상 데이터`: 승인 필요
- dataset 71306 `지자체 도로부속시설물 파손 데이터`: 승인 필요
- dataset 557 `지자체 도로 정비 AI 학습용 데이터`: 승인 필요

승인 완료 후 같은 스크립트로 이어서 받을 수 있다.

---

## 다운로드 실행 순서

처음에는 dataset 179만 먼저 다운로드하고 라벨 구조를 확인한다.
이후 야생동물 645, 도로부속시설 71306, 도로정비 557 순서로 진행한다.

1. dataset 179 도로장애물/표면 최소 세트
2. 압축 구조/라벨 JSON 확인
3. YOLO/segmentation 변환 가능성 평가
4. dataset 645 야생동물 Validation 세트
5. dataset 71306/557 추가

---

## 실행 명령

`AIHUB_APIKEY`를 환경변수로 설정한 뒤 아래처럼 실행한다.

```bash
scripts/download_aihub_selected_data.sh road-minimal
scripts/download_aihub_selected_data.sh road-balanced
scripts/download_aihub_selected_data.sh wildlife-val
scripts/download_aihub_selected_data.sh road-facility-minimal
scripts/download_aihub_selected_data.sh road-maintenance-case2
```

전체를 한 번에 받을 수도 있지만, 처음에는 `road-minimal`부터 권장한다.

```bash
scripts/download_aihub_selected_data.sh all-selected
```

주의:
- AI Hub 다운로드에는 `AIHUB_APIKEY`가 필수다.
- AI Hub 웹사이트에서 해당 데이터셋 승인 신청이 완료되어 있어야 한다.
- `data/aihub_downloads/`는 로컬 데이터 폴더이며 git 커밋 대상이 아니다.
