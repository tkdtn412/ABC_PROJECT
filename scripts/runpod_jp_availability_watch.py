#!/usr/bin/env python3
"""Notify when affordable RunPod GPU capacity appears in Japan.

This script is intentionally notify-only. It never creates, starts, stops, or
terminates Pods.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


GRAPHQL_URL = "https://api.runpod.io/graphql"
DEFAULT_DATACENTER_ID = "AP-JP-1"
DEFAULT_MAX_USD_PER_HR = 2.0
DEFAULT_GPU_IDS = [
    "NVIDIA GeForce RTX 4090",
    "NVIDIA GeForce RTX 3090",
    "NVIDIA L40S",
    "NVIDIA L4",
    "NVIDIA RTX A5000",
    "NVIDIA RTX A4500",
    "NVIDIA RTX A4000",
    "NVIDIA A40",
]


QUERY = """
query RunpodJapanAvailability(
  $availabilityInput: GpuAvailabilityInput
  $gpuInput: GpuTypeFilter
  $lowestPriceInput: GpuLowestPriceInput
) {
  myself {
    datacenters {
      id
      name
      location
      gpuAvailability(input: $availabilityInput) {
        available
        stockStatus
        gpuTypeId
        gpuTypeDisplayName
        displayName
      }
    }
  }
  gpuTypes(input: $gpuInput) {
    id
    displayName
    memoryInGb
    secureCloud
    communityCloud
    securePrice
    communityPrice
    secureSpotPrice
    communitySpotPrice
    lowestPrice(input: $lowestPriceInput) {
      minimumBidPrice
      uninterruptablePrice
      stockStatus
      rentedCount
      totalCount
      maxUnreservedGpuCount
      availableGpuCounts
      minMemory
      minVcpu
      minDownload
      minUpload
      countryCode
    }
  }
}
"""


def parse_gpu_ids(raw: str | None) -> list[str]:
    if not raw:
        return DEFAULT_GPU_IDS
    return [item.strip() for item in raw.split(",") if item.strip()]


def kst_now() -> str:
    return datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")


def load_env_file(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip("'\""))


def graphql_request(api_key: str, variables: dict[str, Any]) -> dict[str, Any]:
    body = json.dumps({"query": QUERY, "variables": variables}).encode("utf-8")
    request = urllib.request.Request(
        GRAPHQL_URL,
        data=body,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": "Mozilla/5.0 runpod-jp-watch/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"RunPod API HTTP {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"RunPod API request failed: {exc}") from exc


def as_price(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def candidate_price(gpu: dict[str, Any], spot: bool) -> float | None:
    lowest = gpu.get("lowestPrice") or {}
    ordered = (
        [
            lowest.get("minimumBidPrice"),
            gpu.get("secureSpotPrice"),
            gpu.get("communitySpotPrice"),
            lowest.get("uninterruptablePrice"),
            gpu.get("securePrice"),
            gpu.get("communityPrice"),
        ]
        if spot
        else [
            lowest.get("uninterruptablePrice"),
            gpu.get("securePrice"),
            gpu.get("communityPrice"),
        ]
    )
    prices = [price for price in (as_price(item) for item in ordered) if price is not None and price > 0]
    return min(prices) if prices else None


def availability_index(payload: dict[str, Any], datacenter_id: str) -> dict[str, dict[str, Any]]:
    datacenters = (((payload.get("data") or {}).get("myself") or {}).get("datacenters") or [])
    for datacenter in datacenters:
        if datacenter.get("id") == datacenter_id:
            return {
                item.get("gpuTypeId"): item
                for item in datacenter.get("gpuAvailability") or []
                if item.get("gpuTypeId")
            }
    return {}


def collect_matches(payload: dict[str, Any], datacenter_id: str, max_price: float, spot: bool) -> list[dict[str, Any]]:
    availability = availability_index(payload, datacenter_id)
    matches: list[dict[str, Any]] = []
    for gpu in ((payload.get("data") or {}).get("gpuTypes") or []):
        item = availability.get(gpu.get("id"))
        if not item or not item.get("available"):
            continue
        price = candidate_price(gpu, spot=spot)
        if price is None or price > max_price:
            continue
        lowest = gpu.get("lowestPrice") or {}
        matches.append(
            {
                "gpu_id": gpu.get("id"),
                "name": gpu.get("displayName") or item.get("displayName") or item.get("gpuTypeDisplayName"),
                "memory_gb": gpu.get("memoryInGb"),
                "price": price,
                "stock": item.get("stockStatus") or lowest.get("stockStatus"),
                "secure_price": gpu.get("securePrice"),
                "secure_spot_price": gpu.get("secureSpotPrice"),
                "community_price": gpu.get("communityPrice"),
                "community_spot_price": gpu.get("communitySpotPrice"),
                "unreserved_gpu_count": lowest.get("maxUnreservedGpuCount"),
                "available_gpu_counts": lowest.get("availableGpuCounts"),
                "min_vcpu": lowest.get("minVcpu"),
                "min_memory": lowest.get("minMemory"),
                "min_download": lowest.get("minDownload"),
                "min_upload": lowest.get("minUpload"),
            }
        )
    return sorted(matches, key=lambda item: (item["price"], item["name"] or ""))


def format_message(matches: list[dict[str, Any]], datacenter_id: str, max_price: float) -> str:
    if not matches:
        return f"[{kst_now()}] RunPod {datacenter_id}: $0~${max_price:.2f}/hr 조건의 빈 GPU 없음"
    lines = [
        f"[{kst_now()}] RunPod {datacenter_id}: $0~${max_price:.2f}/hr 조건 빈 GPU 발견",
        "needs_user_action=true: 잡을 기종을 승인하면 그 다음 생성 단계 진행",
    ]
    for match in matches[:10]:
        spec = f"{match['name']} ({match['gpu_id']}, {match['memory_gb']}GB)"
        price = f"${match['price']:.3f}/hr"
        stock = match.get("stock") or "unknown"
        extra = f"stock={stock}, counts={match.get('available_gpu_counts')}, vCPU>={match.get('min_vcpu')}"
        lines.append(f"- {spec} | {price} | {extra}")
    return "\n".join(lines)


def notify(message: str, webhook_url: str | None, desktop: bool) -> None:
    print(message, flush=True)
    if webhook_url:
        data = json.dumps({"text": message}).encode("utf-8")
        request = urllib.request.Request(
            webhook_url,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=15) as response:
            response.read()
    if desktop:
        subprocess.run(
            ["notify-send", "RunPod JP GPU", message],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", default="~/.config/runpod-auto/env")
    parser.add_argument("--datacenter-id", default=os.environ.get("RUNPOD_DATACENTER", DEFAULT_DATACENTER_ID))
    parser.add_argument("--max-usd-per-hr", type=float, default=float(os.environ.get("RUNPOD_MAX_USD_PER_HR", DEFAULT_MAX_USD_PER_HR)))
    parser.add_argument("--gpu-ids", default=os.environ.get("RUNPOD_GPU_IDS"))
    parser.add_argument("--secure-cloud", action=argparse.BooleanOptionalAction, default=os.environ.get("RUNPOD_SECURE_CLOUD", "true").lower() != "false")
    parser.add_argument("--spot", action=argparse.BooleanOptionalAction, default=os.environ.get("RUNPOD_SPOT", "true").lower() != "false")
    parser.add_argument("--min-vcpu", type=int, default=int(os.environ.get("RUNPOD_MIN_VCPU", "2")))
    parser.add_argument("--min-memory-gb", type=int, default=int(os.environ.get("RUNPOD_MIN_MEMORY_GB", "8")))
    parser.add_argument("--min-disk-gb", type=int, default=int(os.environ.get("RUNPOD_MIN_DISK_GB", "20")))
    parser.add_argument("--webhook-url", default=os.environ.get("RUNPOD_NOTIFY_WEBHOOK_URL"))
    parser.add_argument("--desktop", action="store_true", default=os.environ.get("RUNPOD_DESKTOP_NOTIFY", "false").lower() == "true")
    return parser.parse_args()


def main() -> int:
    load_env_file(Path(os.environ.get("RUNPOD_ENV_FILE", "~/.config/runpod-auto/env")).expanduser())
    args = parse_args()
    load_env_file(Path(args.env_file).expanduser())
    api_key = os.environ.get("RUNPOD_API_KEY")
    if not api_key:
        print("RUNPOD_API_KEY is missing. Put it in ~/.config/runpod-auto/env.", file=sys.stderr)
        return 2

    gpu_ids = parse_gpu_ids(args.gpu_ids or os.environ.get("RUNPOD_GPU_IDS"))
    variables = {
        "availabilityInput": {
            "gpuCount": 1,
            "minDisk": args.min_disk_gb,
            "minMemoryInGb": args.min_memory_gb,
            "minVcpuCount": args.min_vcpu,
            "secureCloud": args.secure_cloud,
            "includeAiApi": False,
        },
        "gpuInput": {"ids": gpu_ids},
        "lowestPriceInput": {
            "dataCenterId": args.datacenter_id,
            "gpuCount": 1,
            "minDisk": args.min_disk_gb,
            "minMemoryInGb": args.min_memory_gb,
            "minVcpuCount": args.min_vcpu,
            "secureCloud": args.secure_cloud,
            "includeAiApi": False,
        },
    }

    payload = graphql_request(api_key, variables)
    if payload.get("errors"):
        raise RuntimeError(json.dumps(payload["errors"], ensure_ascii=False))
    matches = collect_matches(payload, args.datacenter_id, args.max_usd_per_hr, spot=args.spot)
    message = format_message(matches, args.datacenter_id, args.max_usd_per_hr)
    notify(message, args.webhook_url or os.environ.get("RUNPOD_NOTIFY_WEBHOOK_URL"), args.desktop)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
