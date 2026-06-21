#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

AIHUBSHELL="${AIHUBSHELL:-$ROOT/tools/aihubshell}"
OUT_DIR="${AIHUB_OUT_DIR:-$ROOT/data/aihub_downloads}"
PHASE="${1:-road-minimal}"

if [[ ! -x "$AIHUBSHELL" ]]; then
  echo "aihubshell not found: $AIHUBSHELL" >&2
  echo "Install with: curl -fsSL -o tools/aihubshell https://api.aihub.or.kr/api/aihubshell.do && chmod +x tools/aihubshell" >&2
  exit 1
fi

run_download() {
  if [[ -z "${AIHUB_APIKEY:-}" ]]; then
    echo "AIHUB_APIKEY is required but not set." >&2
    echo "Do not paste the key into chat logs. Run one of:" >&2
    echo "  export AIHUB_APIKEY='***'" >&2
    echo "  AIHUB_APIKEY='***' $0 road-minimal" >&2
    exit 2
  fi
  local datasetkey="$1"
  local filekeys="$2"
  local name="$3"
  local target_dir="$OUT_DIR/dataset_${datasetkey}_${name}"
  mkdir -p "$OUT_DIR"
  mkdir -p "$target_dir"
  cd "$target_dir"
  echo "=== Download dataset=$datasetkey name=$name ==="
  echo "filekeys=$filekeys"
  "$AIHUBSHELL" -mode d -datasetkey "$datasetkey" -filekey "$filekeys" -aihubapikey "$AIHUB_APIKEY"
  cd "$OUT_DIR"
}

case "$PHASE" in
  road-minimal)
    # Dataset 179: 도로장애물/표면 인지 영상(수도권), Highway 소형 train+validation 이미지/라벨 쌍
    run_download 179 "36860,36941,36862,36943,36863,36944,36867,36948,36868,36949,36861,36942,36674,36721,36738,36727" "road_obstacle_surface_highway_minimal"
    ;;
  road-balanced)
    # Dataset 179: 승인된 도로장애물/표면 데이터 안에서 도로 유형을 넓힌 추가 세트.
    # Highway, Mainroad, Kidzone, Frontback, Industrialroads와 TOA/CRACK을 섞어 약 2.8GB를 추가한다.
    run_download 179 "36791,36872,36799,36837,36675,36722,36719,36672,36787,36836,36769,36972,36845,36918,36865,36946,36864,36945,36866,36947,36809,36888,36747,36828,36814,36895" "road_obstacle_surface_balanced_extra"
    ;;
  wildlife-val)
    # Dataset 645: 야생동물 활동 영상 데이터, Validation 고라니+멧돼지 이미지/라벨 쌍
    run_download 645 "56783,56771,56784,56772" "wildlife_gorani_boar_validation"
    ;;
  road-facility-minimal)
    # Dataset 71306: 지자체 도로부속시설물 파손 데이터, sedan train+validation 최소 쌍
    run_download 71306 "497107,497142,497177,497183" "road_facility_damage_minimal"
    ;;
  road-maintenance-case2)
    # Dataset 557: 지자체 도로 정비 AI 데이터, CASE2 도로관리객체 validation+training 최소 쌍
    run_download 557 "62179,34345,34308,34300" "road_maintenance_case2_minimal"
    ;;
  all-selected)
    "$0" road-minimal
    "$0" road-balanced
    "$0" wildlife-val
    "$0" road-facility-minimal
    "$0" road-maintenance-case2
    ;;
  list)
    cat <<'EOL'
Available phases:
  road-minimal              dataset 179, ~1.46GB compressed
  road-balanced             dataset 179, ~2.8GB compressed, extra road types
  wildlife-val              dataset 645, ~6.01GB compressed
  road-facility-minimal     dataset 71306, ~9.02GB compressed
  road-maintenance-case2    dataset 557, ~19.07GB compressed
  all-selected              all above, ~35.6GB compressed
EOL
    ;;
  *)
    echo "Unknown phase: $PHASE" >&2
    echo "Run: $0 list" >&2
    exit 1
    ;;
esac
