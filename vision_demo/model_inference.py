#!/usr/bin/env python3
"""Privacy-safe local model inference adapter for ABC_PROJECT.

The adapter is designed to use a local YOLOv8 ONNX model through OpenCV DNN when
one is configured. It deliberately keeps raw frames, boxes, model paths, and
class names out of public API event payloads; only aggregate road-hazard events
are returned.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

_AUTO_CV2 = object()

COCO_CLASS_NAMES = [
    "person", "bicycle", "car", "motorcycle", "airplane", "bus", "train", "truck", "boat", "traffic light",
    "fire hydrant", "stop sign", "parking meter", "bench", "bird", "cat", "dog", "horse", "sheep", "cow",
    "elephant", "bear", "zebra", "giraffe", "backpack", "umbrella", "handbag", "tie", "suitcase", "frisbee",
    "skis", "snowboard", "sports ball", "kite", "baseball bat", "baseball glove", "skateboard", "surfboard",
    "tennis racket", "bottle", "wine glass", "cup", "fork", "knife", "spoon", "bowl", "banana", "apple",
    "sandwich", "orange", "broccoli", "carrot", "hot dog", "pizza", "donut", "cake", "chair", "couch",
    "potted plant", "bed", "dining table", "toilet", "tv", "laptop", "mouse", "remote", "keyboard", "cell phone",
    "microwave", "oven", "toaster", "sink", "refrigerator", "book", "clock", "vase", "scissors", "teddy bear",
    "hair drier", "toothbrush",
]

COCO_TO_HAZARD = {
    "car": "stopped_vehicle",
    "motorcycle": "stopped_vehicle",
    "bus": "stopped_vehicle",
    "truck": "stopped_vehicle",
    "bicycle": "stopped_vehicle",
    "backpack": "fallen_object",
    "suitcase": "fallen_object",
    "sports ball": "fallen_object",
    "skateboard": "fallen_object",
    "chair": "fallen_object",
    "bottle": "fallen_object",
    "book": "fallen_object",
    "laptop": "fallen_object",
    "tv": "fallen_object",
    "mouse": "fallen_object",
    "keyboard": "fallen_object",
    "cell phone": "fallen_object",
    "remote": "fallen_object",
    "dog": "wild_animal",
    "cat": "wild_animal",
    "horse": "wild_animal",
    "sheep": "wild_animal",
    "cow": "wild_animal",
    "bear": "wild_animal",
}

TARGET_CLASS_TO_HAZARD = {
    **COCO_TO_HAZARD,
    "deer": "wild_animal",
    "elk": "wild_animal",
    "wild animal": "wild_animal",
    "animal": "wild_animal",
    "pothole": "pothole",
    "road damage": "road_damage",
    "road_damage": "road_damage",
    "crack": "road_damage",
    "trash": "trash",
    "debris": "fallen_object",
    "fallen object": "fallen_object",
    "fallen_object": "fallen_object",
}

HAZARD_LABEL_KO = {
    "stopped_vehicle": "정차 차량 후보",
    "fallen_object": "낙하물 후보",
    "wild_animal": "야생동물 후보",
    "object_candidate": "객체 후보",
    "pothole": "포트홀 후보",
    "road_damage": "도로 파손 후보",
    "trash": "쓰레기 후보",
}

LIGHT_DEBRIS_CLASSES = {"bottle", "book", "sports ball", "mouse", "keyboard", "cell phone", "remote"}
SOLID_OBSTACLE_CLASSES = {"backpack", "suitcase", "skateboard", "chair", "debris", "fallen object", "fallen_object"}
ANIMAL_CLASSES = {"dog", "cat", "horse", "sheep", "cow", "bear", "deer", "elk", "wild animal", "animal", "giraffe", "zebra"}

RISK_GROUP_LABEL_KO = {
    "animal_on_road": "도로 위 동물",
    "solid_obstacle": "회피 필요 장애물",
    "light_debris": "가벼운 잔해",
    "stopped_vehicle_on_road": "정차 차량",
    "road_surface_damage": "노면 손상",
    "unknown_obstacle": "확인 필요 객체",
}

ACTION_BY_HAZARD_SEVERITY = {
    ("stopped_vehicle", "low"): "caution",
    ("stopped_vehicle", "medium"): "caution",
    ("stopped_vehicle", "high"): "lane_change_alert",
    ("fallen_object", "low"): "caution",
    ("fallen_object", "medium"): "avoid_object",
    ("fallen_object", "high"): "avoid_object",
    ("trash", "low"): "caution",
    ("trash", "medium"): "avoid_object",
    ("trash", "high"): "avoid_object",
    ("wild_animal", "low"): "caution",
    ("wild_animal", "medium"): "caution",
    ("wild_animal", "high"): "avoid_object",
    ("object_candidate", "low"): "caution",
    ("object_candidate", "medium"): "caution",
    ("object_candidate", "high"): "avoid_object",
    ("pothole", "low"): "monitor",
    ("pothole", "medium"): "slow_down",
    ("pothole", "high"): "slow_down",
    ("road_damage", "low"): "monitor",
    ("road_damage", "medium"): "slow_down",
    ("road_damage", "high"): "slow_down",
}


@dataclass(frozen=True)
class ModelConfig:
    model_path: Path | None
    confidence_threshold: float = 0.60
    input_size: int = 640
    class_names: tuple[str, ...] | None = None


def _base_status(config: ModelConfig) -> dict[str, Any]:
    return {
        "schema_version": "model-inference-status.v1",
        "privacy": {
            "mode": "local_model_metadata_only",
            "contains_real_camera_pixels": False,
            "contains_private_paths": False,
            "contains_private_filenames": False,
            "contains_private_media_urls": False,
            "contains_commands": False,
            "publishes_frame_files": False,
            "publishable": True,
        },
        "checks": {
            "model_configured": config.model_path is not None,
            "model_path_redacted": True,
            "opencv_available": False,
            "opencv_dnn_available": False,
            "model_file_present": False,
            "model_loaded": False,
            "confidence_threshold": config.confidence_threshold,
            "input_size": config.input_size,
            "supported_output": "yolov8_onnx_opencv_dnn",
        },
        "status": "model_unconfigured" if config.model_path is None else "opencv_unavailable",
        "safe_next_action": "Configure a local ONNX model path to enable loopback-only inference.",
    }


def build_model_status_payload(config: ModelConfig, cv2_module: Any = _AUTO_CV2) -> dict[str, Any]:
    """Return redacted local model readiness without exposing filenames or paths."""
    payload = _base_status(config)
    if config.model_path is None:
        return payload

    if cv2_module is _AUTO_CV2:
        try:
            import cv2 as cv2_module  # type: ignore[import-not-found,no-redef]
        except ImportError:
            return payload
    elif cv2_module is None:
        return payload

    payload["checks"]["opencv_available"] = True
    payload["checks"]["opencv_version"] = str(getattr(cv2_module, "__version__", "unknown"))
    payload["checks"]["opencv_dnn_available"] = hasattr(cv2_module, "dnn")
    if not payload["checks"]["opencv_dnn_available"]:
        payload["status"] = "opencv_dnn_unavailable"
        payload["safe_next_action"] = "Install an OpenCV build with dnn support in the local virtual environment."
        return payload

    payload["checks"]["model_file_present"] = config.model_path.is_file()
    if not payload["checks"]["model_file_present"]:
        payload["status"] = "model_file_missing"
        payload["safe_next_action"] = "Download or place the ONNX model in a private ignored local model path."
        return payload

    try:
        cv2_module.dnn.readNetFromONNX(str(config.model_path))
    except Exception:  # noqa: BLE001 - status must be redacted and safe
        payload["status"] = "model_load_failed"
        payload["safe_next_action"] = "Verify the local ONNX file format; keep live inference disabled until load succeeds."
        return payload
    payload["checks"]["model_loaded"] = True
    payload["status"] = "model_ready_local_only"
    payload["safe_next_action"] = "Run loopback-only inference; do not expose real camera pixels publicly."
    return payload


def _to_rows(output: Any) -> list[list[float]]:
    """Normalize YOLOv8 output shapes [1,84,N] or [1,N,84] into N rows."""
    data = output[0] if isinstance(output, (list, tuple)) and len(output) == 1 else output
    if not isinstance(data, (list, tuple)) and hasattr(data, "tolist"):
        data = data.tolist()
    if isinstance(data, (list, tuple)) and len(data) == 1 and isinstance(data[0], (list, tuple)):
        data = data[0]
    if not data:
        return []
    if isinstance(data[0], (int, float)):
        return [list(map(float, data))]
    rows = [list(map(float, row)) for row in data]
    if len(rows) >= 5 and all(len(row) == len(rows[0]) for row in rows) and len(rows[0]) != len(COCO_CLASS_NAMES) + 4:
        return [list(col) for col in zip(*rows)]
    return rows


def severity_for(confidence: float) -> str:
    if confidence >= 0.82:
        return "high"
    if confidence >= 0.68:
        return "medium"
    return "low"


def action_centered_risk_metadata(hazard_type: str, model_class: str, confidence: float, box: list[float]) -> dict[str, Any]:
    """Group fine model classes into driver-action risk categories.

    Fine-grained class names stay available as debug metadata, but live warnings
    prioritize whether the driver should monitor, slow down, or avoid an object.
    """
    model_class_key = model_class.lower().strip()
    area = _box_area(box)
    if hazard_type == "wild_animal" or model_class_key in ANIMAL_CLASSES:
        return {
            "risk_group": "animal_on_road",
            "risk_label": RISK_GROUP_LABEL_KO["animal_on_road"],
            "recommended_action": "slow_down_watch",
            "fine_class_policy": "debug_only",
            "risk_reason": "움직일 수 있는 동물 후보이므로 정확한 종보다 감속/주의가 우선입니다.",
        }
    if hazard_type in {"pothole", "road_damage"}:
        return {
            "risk_group": "road_surface_damage",
            "risk_label": RISK_GROUP_LABEL_KO["road_surface_damage"],
            "recommended_action": "slow_down",
            "fine_class_policy": "debug_only",
            "risk_reason": "노면 손상 후보이므로 감속 안내가 우선입니다.",
        }
    if hazard_type == "stopped_vehicle":
        return {
            "risk_group": "stopped_vehicle_on_road",
            "risk_label": RISK_GROUP_LABEL_KO["stopped_vehicle_on_road"],
            "recommended_action": "lane_change_alert" if confidence >= 0.75 or area >= 0.08 else "caution",
            "fine_class_policy": "debug_only",
            "risk_reason": "차로 점유 가능성이 있는 차량 후보입니다.",
        }
    if model_class_key in LIGHT_DEBRIS_CLASSES or (hazard_type in {"fallen_object", "trash"} and area < 0.015):
        return {
            "risk_group": "light_debris",
            "risk_label": RISK_GROUP_LABEL_KO["light_debris"],
            "recommended_action": "monitor",
            "fine_class_policy": "debug_only",
            "risk_reason": "작거나 가벼운 잔해 후보이므로 즉시 회피보다 모니터링이 우선입니다.",
        }
    if hazard_type in {"fallen_object", "trash"} or model_class_key in SOLID_OBSTACLE_CLASSES:
        return {
            "risk_group": "solid_obstacle",
            "risk_label": RISK_GROUP_LABEL_KO["solid_obstacle"],
            "recommended_action": "avoid_object" if confidence >= 0.68 or area >= 0.04 else "caution",
            "fine_class_policy": "debug_only",
            "risk_reason": "차량이 밟거나 피해야 할 수 있는 고체 장애물 후보입니다.",
        }
    return {
        "risk_group": "unknown_obstacle",
        "risk_label": RISK_GROUP_LABEL_KO["unknown_obstacle"],
        "recommended_action": "caution",
        "fine_class_policy": "debug_only",
        "risk_reason": "세부 클래스보다 도로 위 미확인 장애물 여부가 중요합니다.",
    }


def action_centered_severity(default_severity: str, risk_group: str, recommended_action: str) -> str:
    if risk_group == "light_debris" and recommended_action == "monitor":
        return "low"
    if recommended_action in {"avoid_object", "lane_change_alert"}:
        return "high"
    if recommended_action in {"slow_down", "slow_down_watch"}:
        return "medium"
    return default_severity


def _clip01(value: float) -> float:
    return min(1.0, max(0.0, value))


def _box_area(box: list[float]) -> float:
    return max(0.0, box[2]) * max(0.0, box[3])


def _box_iou(left: list[float], right: list[float]) -> float:
    lx1, ly1, lw, lh = left
    rx1, ry1, rw, rh = right
    lx2, ly2 = lx1 + lw, ly1 + lh
    rx2, ry2 = rx1 + rw, ry1 + rh
    ix1, iy1 = max(lx1, rx1), max(ly1, ry1)
    ix2, iy2 = min(lx2, rx2), min(ly2, ry2)
    iw, ih = max(0.0, ix2 - ix1), max(0.0, iy2 - iy1)
    intersection = iw * ih
    union = _box_area(left) + _box_area(right) - intersection
    return 0.0 if union <= 0 else intersection / union


ALLOWED_ROAD_ROI_PRESETS = {"all", "lower_road", "center_lane"}


def validate_road_roi_preset(preset: str) -> str:
    """Validate a server-side ROI preset without echoing unsafe user input."""
    normalized = str(preset or "all").strip().lower()
    if normalized not in ALLOWED_ROAD_ROI_PRESETS:
        raise ValueError("road_roi preset is not supported")
    return normalized


def detection_matches_road_roi_preset(detection: dict[str, Any], road_roi: str) -> bool:
    """Filter live detections by coarse preset using bbox metadata locally only.

    The numeric thresholds are deliberately internal implementation details: public
    APIs expose only the allowlisted preset name and redacted counts, never the
    ROI geometry, masks, or raw calibration data.
    """
    preset = validate_road_roi_preset(road_roi)
    if preset == "all":
        return True
    bbox = detection.get("bbox_norm")
    if not isinstance(bbox, list) or len(bbox) != 4:
        return False
    try:
        x, y, w, h = [float(value) for value in bbox]
    except (TypeError, ValueError):
        return False
    center_x = _clip01(x + w / 2)
    bottom_y = _clip01(y + h)
    if preset == "lower_road":
        return bottom_y >= 0.58
    if preset == "center_lane":
        return 0.35 <= center_x <= 0.65 and bottom_y >= 0.55
    return False


def filter_detections_by_road_roi(detections: Iterable[dict[str, Any]], road_roi: str = "all") -> list[dict[str, Any]]:
    """Apply a local-only ROI preset before returning live overlay detections."""
    preset = validate_road_roi_preset(road_roi)
    return [detection for detection in detections if detection_matches_road_roi_preset(detection, preset)]


def _is_oversized_background_box(model_class: str, box: list[float]) -> bool:
    area = _box_area(box)
    if model_class in {"tv", "laptop"}:
        return area > 0.28 or (box[2] > 0.70 and box[3] > 0.45) or (box[2] > 0.90 and box[3] > 0.35)
    return False


def _non_max_suppressed(detections: list[dict[str, Any]], iou_threshold: float = 0.45) -> list[dict[str, Any]]:
    kept: list[dict[str, Any]] = []
    for detection in sorted(detections, key=lambda item: item["confidence"], reverse=True):
        if any(
            detection["hazard_type"] == existing["hazard_type"]
            and _box_iou(detection["bbox_norm"], existing["bbox_norm"]) >= iou_threshold
            for existing in kept
        ):
            continue
        kept.append(detection)
    return kept


def parse_yolov8_output(
    output: Any,
    frame_width: int,
    frame_height: int,
    confidence_threshold: float = 0.60,
    class_names: Iterable[str] | None = None,
) -> list[dict[str, Any]]:
    """Parse YOLOv8 ONNX output into internal detections with boxes kept local only."""
    detections: list[dict[str, Any]] = []
    names = list(class_names) if class_names is not None else COCO_CLASS_NAMES
    for row in _to_rows(output):
        if len(row) < 5:
            continue
        scores = row[4:]
        if not scores:
            continue
        class_id, confidence = max(enumerate(scores), key=lambda item: item[1])
        confidence = round(float(confidence), 3)
        if confidence < confidence_threshold or class_id >= len(names):
            continue
        model_class = names[class_id]
        hazard_type = TARGET_CLASS_TO_HAZARD.get(model_class.lower())
        if hazard_type is None and model_class != "person":
            hazard_type = "object_candidate"
        if hazard_type is None:
            continue
        cx, cy, w, h = row[:4]
        x = _clip01((cx - w / 2) / max(1, frame_width))
        y = _clip01((cy - h / 2) / max(1, frame_height))
        bw = _clip01(w / max(1, frame_width))
        bh = _clip01(h / max(1, frame_height))
        bbox_norm = [round(x, 3), round(y, 3), round(bw, 3), round(bh, 3)]
        if _box_area(bbox_norm) < 0.006:
            continue
        if confidence >= 0.999 and (bbox_norm[0] <= 0.005 or bbox_norm[1] <= 0.005):
            continue
        if _is_oversized_background_box(model_class, bbox_norm):
            continue
        risk_metadata = action_centered_risk_metadata(hazard_type, model_class, confidence, bbox_norm)
        severity = action_centered_severity(
            severity_for(confidence),
            str(risk_metadata["risk_group"]),
            str(risk_metadata["recommended_action"]),
        )
        detections.append({
            "hazard_type": hazard_type,
            "label": HAZARD_LABEL_KO[hazard_type],
            "severity": severity,
            "confidence": confidence,
            "model_class": model_class,
            "bbox_norm": bbox_norm,
            **risk_metadata,
        })
    return _non_max_suppressed(detections)


_NET_CACHE: dict[str, Any] = {}


def _load_net(config: ModelConfig, cv2_module: Any) -> Any:
    if config.model_path is None:
        raise ValueError("model path is not configured")
    cache_key = str(config.model_path)
    if cache_key not in _NET_CACHE:
        _NET_CACHE[cache_key] = cv2_module.dnn.readNetFromONNX(cache_key)
    return _NET_CACHE[cache_key]


def infer_detections_from_jpeg(
    jpeg_bytes: bytes,
    config: ModelConfig,
    cv2_module: Any = _AUTO_CV2,
    np_module: Any = None,
    road_roi: str = "all",
) -> list[dict[str, Any]]:
    """Run local YOLO inference on one JPEG frame and return ROI-filtered live overlay boxes."""
    if not jpeg_bytes:
        return []
    if cv2_module is _AUTO_CV2:
        import cv2 as cv2_module  # type: ignore[import-not-found,no-redef]
    if np_module is None:
        import numpy as np_module  # type: ignore[import-not-found]

    encoded = np_module.frombuffer(jpeg_bytes, dtype=np_module.uint8)
    frame = cv2_module.imdecode(encoded, getattr(cv2_module, "IMREAD_COLOR", 1))
    if frame is None:
        return []

    height, width = frame.shape[:2]
    net = _load_net(config, cv2_module)
    blob = cv2_module.dnn.blobFromImage(
        frame,
        1 / 255.0,
        (config.input_size, config.input_size),
        swapRB=True,
        crop=False,
    )
    net.setInput(blob)
    detections = parse_yolov8_output(
        net.forward(),
        frame_width=int(width),
        frame_height=int(height),
        confidence_threshold=config.confidence_threshold,
        class_names=config.class_names,
    )
    detections = filter_detections_by_road_roi(detections, road_roi)
    return sorted(detections, key=lambda item: item["confidence"], reverse=True)[:8]


def draw_detections_on_jpeg(
    jpeg_bytes: bytes,
    detections: Iterable[dict[str, Any]],
    cv2_module: Any = _AUTO_CV2,
    np_module: Any = None,
) -> bytes:
    """Draw local-only detection boxes directly into a JPEG frame for synchronized MJPEG display."""
    if not jpeg_bytes:
        return jpeg_bytes
    if cv2_module is _AUTO_CV2:
        import cv2 as cv2_module  # type: ignore[import-not-found,no-redef]
    if np_module is None:
        import numpy as np_module  # type: ignore[import-not-found]

    encoded = np_module.frombuffer(jpeg_bytes, dtype=np_module.uint8)
    frame = cv2_module.imdecode(encoded, getattr(cv2_module, "IMREAD_COLOR", 1))
    if frame is None:
        return jpeg_bytes
    height, width = frame.shape[:2]
    colors = {
        "stopped_vehicle": (129, 185, 16),
        "fallen_object": (11, 159, 245),
        "wild_animal": (250, 139, 167),
        "object_candidate": (250, 165, 96),
        "pothole": (112, 84, 255),
        "road_damage": (112, 84, 255),
        "trash": (11, 159, 245),
    }
    ascii_labels = {
        "stopped_vehicle": "vehicle",
        "fallen_object": "object",
        "wild_animal": "animal",
        "object_candidate": "candidate",
        "pothole": "pothole",
        "road_damage": "damage",
        "trash": "debris",
    }
    for detection in detections:
        bbox = detection.get("bbox_norm", [0.0, 0.0, 0.0, 0.0])
        if not isinstance(bbox, list) or len(bbox) != 4:
            continue
        x = int(_clip01(float(bbox[0])) * width)
        y = int(_clip01(float(bbox[1])) * height)
        w = int(_clip01(float(bbox[2])) * width)
        h = int(_clip01(float(bbox[3])) * height)
        if w <= 1 or h <= 1:
            continue
        hazard_type = str(detection.get("hazard_type", "object_candidate"))
        color = colors.get(hazard_type, (250, 165, 96))
        label = ascii_labels.get(hazard_type, "candidate")
        model_class = str(detection.get("model_class", "")).strip()
        if model_class and model_class.isascii():
            label = model_class[:18]
        confidence = int(round(float(detection.get("confidence", 0.0)) * 100))
        text = f"{label} {confidence}%"
        cv2_module.rectangle(frame, (x, y), (min(width - 1, x + w), min(height - 1, y + h)), color, 2)
        cv2_module.rectangle(frame, (x, max(0, y - 28)), (min(width - 1, x + max(160, len(text) * 12)), y), color, -1)
        cv2_module.putText(frame, text, (x + 5, max(18, y - 8)), cv2_module.FONT_HERSHEY_SIMPLEX, 0.55, (255, 255, 255), 2, cv2_module.LINE_AA)
    ok, output = cv2_module.imencode(".jpg", frame, [int(cv2_module.IMWRITE_JPEG_QUALITY), 85])
    return output.tobytes() if ok else jpeg_bytes


def infer_and_draw_detections_on_jpeg(jpeg_bytes: bytes, config: ModelConfig) -> tuple[bytes, list[dict[str, Any]]]:
    """Run inference and draw boxes into the same JPEG frame, avoiding browser/API frame drift."""
    detections = infer_detections_from_jpeg(jpeg_bytes, config)
    return draw_detections_on_jpeg(jpeg_bytes, detections), detections


def detections_to_contract_events(detections: Iterable[dict[str, Any]], road_segment_id: str = "redacted-segment-001") -> list[dict[str, Any]]:
    """Convert local detections into public-safe events, stripping boxes/classes."""
    events: list[dict[str, Any]] = []
    for idx, detection in enumerate(detections):
        hazard_type = str(detection["hazard_type"])
        confidence = round(float(detection["confidence"]), 3)
        severity = severity_for(confidence)
        events.append({
            "event_id": f"model-{idx:04d}",
            "road_segment_id": road_segment_id,
            "hazard_type": hazard_type,
            "severity": severity,
            "confidence": confidence,
            "timestamp_ms": idx * 1000,
            "source": "local_model_adapter",
            "action": ACTION_BY_HAZARD_SEVERITY[(hazard_type, severity)],
        })
    return events


def assert_public_events_safe(events: list[dict[str, Any]]) -> None:
    body = json.dumps(events, ensure_ascii=False)
    forbidden = ("/home/", "/mnt/", "ABC_PROJECT_PRIVATE", "C:\\Users", ".jpg", ".png", ".mp4", "bbox", "model_class")
    if any(token in body for token in forbidden):
        raise ValueError("model event payload contains private details")
