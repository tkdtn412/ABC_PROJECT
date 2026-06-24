from __future__ import annotations

"""CPU-safe detector facade for metadata fallback and optional YOLO11 inference.

The live CCTV path must keep video delivery first.  Real YOLO11 inference is
therefore optional, CPU-throttled, and designed to run in a background thread;
when dependencies/model are missing, APIs still expose an honest readiness state
instead of pretending detections are active.
"""

import io
import importlib.util
import os
import time
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Mapping


@dataclass(frozen=True)
class DetectionCandidate:
    should_emit: bool
    label: str
    confidence: float
    risk: str
    details: dict[str, Any]


@dataclass(frozen=True)
class DetectorConfig:
    """Config-driven detector settings for local CPU-first operation."""

    model_path: str | None = None
    confidence_threshold: float = 0.55
    target_fps: float = 1.0
    device: str = "cpu"
    max_detections: int = 12

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "DetectorConfig":
        values = env or os.environ
        threshold = _bounded_number(values.get("ABC_DETECTOR_CONFIDENCE_THRESHOLD"), default=0.55, minimum=0.0, maximum=1.0)
        # Store the requested detection cadence; the public video-safety policy caps CPU inference to <=2fps.
        fps = _bounded_number(values.get("ABC_DETECTOR_FPS"), default=1.0, minimum=0.2, maximum=60.0)
        model_path = str(values.get("ABC_DETECTOR_MODEL_PATH") or values.get("ABC_YOLO11_MODEL") or "").strip() or None
        device = str(values.get("ABC_DETECTOR_DEVICE") or "cpu").strip() or "cpu"
        max_detections = int(_bounded_number(values.get("ABC_DETECTOR_MAX_DETECTIONS"), default=12, minimum=1, maximum=50))
        return cls(
            model_path=model_path,
            confidence_threshold=threshold,
            target_fps=fps,
            device=device,
            max_detections=max_detections,
        )


class MetadataFallbackDetector:
    """Detector facade with YOLO11 readiness and metadata fallback."""

    def __init__(self, config: DetectorConfig | None = None):
        self.config = config or DetectorConfig.from_env()
        self._model: Any | None = None
        self._load_error: str | None = None
        self._last_attempt_at = 0.0

    def _dependency_error(self) -> str | None:
        for import_name in ("ultralytics", "torch", "cv2", "numpy", "PIL"):
            if importlib.util.find_spec(import_name) is None:
                return f"ModuleNotFoundError: {import_name}"
        return None

    def _dependency_status(self) -> dict[str, Any]:
        packages = {
            "ultralytics": importlib.util.find_spec("ultralytics") is not None,
            "torch": importlib.util.find_spec("torch") is not None,
            "opencv_cv2": importlib.util.find_spec("cv2") is not None,
            "numpy": importlib.util.find_spec("numpy") is not None,
            "PIL": importlib.util.find_spec("PIL") is not None,
        }
        missing = [name for name, present in packages.items() if not present]
        return {
            "backend": "python_optional_cpu",
            "packages": packages,
            "required_imports": {
                "ultralytics": "ultralytics",
                "torch": "torch",
                "opencv_cv2": "cv2",
                "numpy": "numpy",
                "PIL": "PIL",
            },
            "missing": missing,
            "all_present": not missing,
            "operator_state_ko": "의존성 준비됨" if not missing else "의존성 누락",
            "next_step_ko": (
                "CPU smoke 추론과 카메라 게이트를 확인하세요."
                if not missing
                else "유료 GPU/자동 다운로드 없이 필요한 CPU 패키지만 설치한 뒤 다시 확인하세요."
            ),
        }

    def _load_model(self) -> Any | None:
        if self._model is not None:
            return self._model
        dep_error = self._dependency_error()
        if dep_error:
            self._load_error = dep_error
            return None
        if not self.config.model_path:
            self._load_error = "model_path_not_configured"
            return None
        path = Path(self.config.model_path)
        # Avoid an implicit network download on the hot path.  The manager can
        # place yolo11*.pt locally and point ABC_DETECTOR_MODEL_PATH at it.
        if not path.is_file():
            self._load_error = "configured_model_file_missing"
            return None
        try:
            from ultralytics import YOLO  # type: ignore[import-not-found]

            self._model = YOLO(str(path))
            self._load_error = None
            return self._model
        except Exception as exc:  # pragma: no cover - depends on optional deps/model
            self._load_error = f"{exc.__class__.__name__}: {exc}"
            return None

    def status(self) -> dict[str, Any]:
        model_path = self.config.model_path
        dependency_status = self._dependency_status()
        dep_error = self._dependency_error()
        model_file_present = bool(model_path and Path(model_path).is_file())
        if not model_path:
            yolo_status = "waiting_for_model_path"
            model_status = "not_configured"
            readiness_warning = "model_path_not_configured"
        elif not model_file_present:
            yolo_status = "model_missing"
            model_status = "missing"
            readiness_warning = "configured_model_file_missing"
        elif dep_error:
            yolo_status = "dependency_missing"
            model_status = "dependency_missing"
            readiness_warning = "install_ultralytics_torch_opencv_numpy_for_cpu_yolo11"
        else:
            yolo_status = "ready" if self._load_error is None else "error"
            model_status = "present"
            readiness_warning = self._load_error
        can_attempt_real_inference = bool(model_path and model_file_present and dep_error is None and self._load_error is None)
        real_ready = self._model is not None
        readiness = model_readiness_summary(
            model_path_configured=bool(model_path),
            model_file_present=model_file_present,
            real_model_loader_enabled=real_ready,
        )
        operator_checklist = [
            {
                "key": "model_path",
                "label_ko": "모델 경로 설정",
                "ok": bool(model_path),
                "state_ko": "설정됨" if model_path else "미설정",
                "next_step_ko": "모델 파일 위치만 env/config로 지정" if not model_path else "모델 파일 존재 여부 확인",
            },
            {
                "key": "model_file",
                "label_ko": "모델 파일 존재",
                "ok": model_file_present,
                "state_ko": "있음" if model_file_present else "없음",
                "next_step_ko": "대형 모델 자동 다운로드 금지, 로컬 파일만 사용" if not model_file_present else "의존성/CPU 로더 상태 확인",
            },
            {
                "key": "real_inference",
                "label_ko": "실제 YOLO 추론",
                "ok": real_ready,
                "state_ko": "활성" if real_ready else "비활성",
                "next_step_ko": "fallback 이벤트 경로 유지" if not real_ready else "프레임 기반 smoke와 카메라 게이트 확인",
            },
            {
                "key": "camera_gate",
                "label_ko": "카메라 품질 게이트",
                "ok": False,
                "state_ko": "미통과/별도 확인",
                "next_step_ko": "display FPS, frame_id 단조 증가, duplicate 0, latency 실측 필요",
            },
        ]
        return {
            "mode": "yolo11_optional_cpu_with_metadata_fallback",
            "current_mode": "yolo11_optional_cpu_with_metadata_fallback",
            "backend_type": "yolo11_cpu_optional" if real_ready else "metadata_fallback",
            "fallback_detector_active": not real_ready,
            "yolo_status": yolo_status,
            "model_family": "YOLO11",
            "model_status": model_status,
            "model_path_configured": bool(model_path),
            "model_file_present": model_file_present,
            "yolo_model_file_exists": model_file_present,
            "configured_model_name": Path(model_path).name if model_path else None,
            "real_model_inference_active": real_ready,
            "real_model_ready": real_ready,
            "real_inference_active": real_ready,
            "real_inference_claim_allowed": real_ready,
            "camera_gate_passed": False,
            "camera_gate_note_ko": "카메라 게이트는 display FPS/frame_id/duplicate/latency 실측 전까지 미통과로 표시합니다.",
            "operator_status_ko": readiness["operator_status_ko"],
            "operator_next_step_ko": readiness["operator_next_step_ko"],
            "public_state": readiness["public_state"],
            "model_operator_gate": {
                "all_clear": False,
                "operator_claim_ko": (
                    "실제 YOLO 추론은 활성이나 카메라 품질 게이트는 별도 실측 전입니다."
                    if real_ready
                    else "metadata fallback 이벤트 생성은 가능하지만 실제 YOLO 추론 완료로 주장하지 않습니다."
                ),
                "completion_requires": ["real_model_inference_active", "camera_gate_passed"],
            },
            "operator_gate_checklist": operator_checklist,
            "inference_activation": "background_cpu_throttled_non_blocking" if can_attempt_real_inference else "waiting_for_dependencies_or_model",
            "can_attempt_real_inference": can_attempt_real_inference,
            "readiness_warning": readiness_warning,
            "next_step": self._next_step(dep_error=dep_error, model_path=model_path, model_file_present=model_file_present),
            "dependency_status": dependency_status,
            "contract": self.contract_status(model_status=model_status, model_file_present=model_file_present),
            "config_source": "env",
            "safe_to_publish": True,
            "model_path_redacted": True,
            "confidence_threshold": self.config.confidence_threshold,
            "target_fps": self.config.target_fps,
            "device": self.config.device,
            "privacy": "latest_frame_in_memory_only_no_api_pixels",
            "detector_frame_policy": detector_frame_policy(self.config.target_fps),
        }

    def _next_step(self, *, dep_error: str | None, model_path: str | None, model_file_present: bool) -> str:
        if not model_path:
            return "set_ABC_DETECTOR_MODEL_PATH_to_local_yolo11_pt_file"
        if not model_file_present:
            return "place_model_file_at_configured_path_or_update_config"
        if dep_error:
            return "install_ultralytics_torch_opencv_numpy_for_cpu_yolo11"
        return "run_background_cpu_smoke_inference_and_quality_loop"

    def contract_status(self, *, model_status: str | None = None, model_file_present: bool | None = None) -> dict[str, Any]:
        if model_file_present is None:
            model_file_present = bool(self.config.model_path and Path(self.config.model_path).is_file())
        status = model_status or ("present" if model_file_present else "not_configured")
        return {
            "version": "yolo11-overlay-v1",
            "accepted_input": "latest_jpeg_frame_bytes_background_only",
            "accepted_metadata_fields": ["motion_score", "obstruction_score", "camera_available", "bbox", "sender_settings"],
            "emitted_labels": ["person", "car", "truck", "bus", "motorcycle", "bicycle", "road_obstacle", "camera_unavailable", "no_hazard"],
            "frame_bytes_allowed": True,
            "frame_paths_allowed": False,
            "camera_streams_allowed": False,
            "fallback_detector_active": self._model is None,
            "real_model_ready": self._model is not None,
            "model_status": status,
            "overlay_coordinates": "source_pixel_xyxy_scaled_to_display",
            "privacy": "api_returns_boxes_only_no_pixels_no_paths",
        }

    def detect_metadata(self, metadata: dict[str, Any] | None) -> DetectionCandidate:
        candidate = detect_from_metadata(metadata)
        if not candidate.should_emit or candidate.confidence >= self.config.confidence_threshold:
            return candidate
        details = dict(candidate.details)
        details["threshold"] = {
            "configured": self.config.confidence_threshold,
            "raw_confidence": candidate.confidence,
            "status": "below_threshold",
        }
        return DetectionCandidate(False, candidate.label, candidate.confidence, "none", details)

    def detect_frame_bytes(self, frame_bytes: bytes, *, frame_width: int | None = None, frame_height: int | None = None) -> dict[str, Any]:
        """Run YOLO11 on one JPEG frame when available; return public overlay boxes."""
        started = time.time()
        status = self.status()
        if not status["can_attempt_real_inference"]:
            return yolo11_empty_result(status=status, started=started, frame_width=frame_width, frame_height=frame_height)
        model = self._load_model()
        if model is None:
            failed = {**status, "yolo_status": "error", "readiness_warning": self._load_error}
            return yolo11_empty_result(status=failed, started=started, frame_width=frame_width, frame_height=frame_height)
        try:
            from PIL import Image

            image = Image.open(io.BytesIO(frame_bytes)).convert("RGB")
            width, height = image.size
            results = model.predict(
                image,
                conf=self.config.confidence_threshold,
                device=self.config.device,
                verbose=False,
                max_det=self.config.max_detections,
            )
            names = getattr(model, "names", {}) or {}
            detections: list[dict[str, Any]] = []
            for result in results:
                boxes = getattr(result, "boxes", None)
                if boxes is None:
                    continue
                for box in boxes:
                    xyxy_values = _tensor_values(box.xyxy[0]) if hasattr(box, "xyxy") else []
                    if len(xyxy_values) != 4:
                        continue
                    conf = float(_tensor_values(box.conf)[0]) if hasattr(box, "conf") else 0.0
                    cls_id = int(_tensor_values(box.cls)[0]) if hasattr(box, "cls") else -1
                    if conf < self.config.confidence_threshold:
                        continue
                    label = str(names.get(cls_id, cls_id)) if isinstance(names, dict) else str(cls_id)
                    if not yolo_overlay_detection_allowed(label):
                        continue
                    x1, y1, x2, y2 = [round(float(v), 2) for v in xyxy_values]
                    detections.append(
                        {
                            "label": label,
                            "label_ko": yolo_label_ko(label),
                            "confidence": round(conf, 4),
                            "bbox_xyxy": [x1, y1, x2, y2],
                            "bbox_normalized": [
                                round(x1 / max(1, width), 6),
                                round(y1 / max(1, height), 6),
                                round(x2 / max(1, width), 6),
                                round(y2 / max(1, height), 6),
                            ],
                            "risk": risk_for_label(label),
                        }
                    )
            return {
                "state": "ready",
                "model_family": "YOLO11",
                "model_status": "present",
                "model_name": Path(self.config.model_path).name if self.config.model_path else None,
                "backend_type": "yolo11_cpu_optional",
                "real_model_inference_active": True,
                "real_model_ready": True,
                "real_inference_active": True,
                "fallback_detector_active": False,
                "detections": detections[: self.config.max_detections],
                "detection_count": min(len(detections), self.config.max_detections),
                "frame": {"width": width, "height": height},
                "inference_ms": int((time.time() - started) * 1000),
                "generated_at_epoch": round(time.time(), 3),
                "detector_frame_policy": detector_frame_policy(self.config.target_fps),
                "privacy": "boxes_only_no_pixels_no_paths",
            }
        except Exception as exc:  # pragma: no cover - depends on optional runtime
            failed = {**status, "yolo_status": "error", "readiness_warning": f"{exc.__class__.__name__}: {exc}"}
            return yolo11_empty_result(status=failed, started=started, frame_width=frame_width, frame_height=frame_height)


def _tensor_values(value: Any) -> list[float]:
    if hasattr(value, "detach"):
        value = value.detach()
    if hasattr(value, "cpu"):
        value = value.cpu()
    if hasattr(value, "tolist"):
        raw = value.tolist()
    else:
        raw = value
    if isinstance(raw, (int, float)):
        return [float(raw)]
    return [float(v) for v in raw]


def detector_frame_policy(target_fps: float = 1.0) -> dict[str, Any]:
    return {
        "video_stream_priority": True,
        "non_blocking_background_inference": True,
        "max_cpu_detection_fps": max(0.2, min(2.0, float(target_fps or 1.0))),
        "drop_detection_frames_when_busy": True,
        "never_block_mjpeg_stream_for_detection": True,
        "overlay_coordinates": "source_pixel_xyxy_scaled_to_display",
        "quality_loop_owner": "background_server_manager",
    }


def manager_quality_loop_summary() -> dict[str, Any]:
    return {
        "goal": "continuous_overlay_accuracy_improvement",
        "owner": "background_server_manager",
        "loop": [
            "background_test_live_state_and_stream",
            "compare_detection_boxes_to_latest_frame",
            "request_threshold_roi_model_adjustment_when_quality_low",
            "preserve_1920x1080_30fps_video_gate_before_detection_fps",
        ],
        "user_rule_ko": "탐지 FPS보다 영상 송출 목표 품질을 우선하고, 매니저가 백그라운드 테스트/수정요청/품질상향 루프를 지속합니다.",
    }


def yolo_overlay_detection_allowed(label: str) -> bool:
    """Allow only road-relevant YOLO labels on the operator overlay."""
    normalized = str(label or "").strip().lower().replace("_", " ")
    allowed = {
        "person",
        "car",
        "truck",
        "bus",
        "motorcycle",
        "bicycle",
        "traffic light",
        "stop sign",
        "pothole",
        "road obstacle",
        "road facility damage",
        "camera unavailable",
    }
    return normalized in allowed


def yolo11_empty_result(*, status: dict[str, Any], started: float, frame_width: int | None, frame_height: int | None) -> dict[str, Any]:
    state_by_status = {
        "dependency_missing": "dependency_missing",
        "waiting_for_model_path": "waiting_for_model",
        "model_missing": "model_missing",
        "error": "error",
        "ready": "ready",
    }
    state = state_by_status.get(str(status.get("yolo_status") or ""), "waiting_for_model")
    return {
        "state": state,
        "model_family": "YOLO11",
        "detections": [],
        "detection_count": 0,
        "frame": {"width": frame_width, "height": frame_height},
        "inference_ms": int((time.time() - started) * 1000),
        "readiness_warning": status.get("readiness_warning"),
        "next_step": status.get("next_step"),
        "detector_frame_policy": status.get("detector_frame_policy") or detector_frame_policy(),
        "manager_quality_loop": manager_quality_loop_summary(),
        "privacy": "boxes_only_no_pixels_no_paths",
    }


@lru_cache(maxsize=4)
def _cached_detector(model_path: str | None, threshold: float, fps: float, device: str, max_detections: int) -> MetadataFallbackDetector:
    return MetadataFallbackDetector(DetectorConfig(model_path, threshold, fps, device, max_detections))


def build_detector_from_env(env: Mapping[str, str] | None = None) -> MetadataFallbackDetector:
    config = DetectorConfig.from_env(env)
    if env is not None:
        return MetadataFallbackDetector(config)
    return _cached_detector(config.model_path, config.confidence_threshold, config.target_fps, config.device, config.max_detections)


def model_readiness_summary(
    *,
    model_path_configured: bool,
    model_file_present: bool,
    real_model_loader_enabled: bool,
) -> dict[str, Any]:
    """Return safe operator guidance for the current model activation state."""
    if not model_path_configured:
        return {
            "can_attempt_real_inference": False,
            "readiness_warning": "model_path_not_configured",
            "next_step": "set_ABC_DETECTOR_MODEL_PATH_to_local_model_file",
            "public_state": "not_configured",
            "operator_status_ko": "모델 경로 미설정",
            "operator_next_step_ko": "유료 GPU나 대형 다운로드 없이 로컬 YOLO 모델 파일 경로를 설정하세요.",
        }
    if not model_file_present:
        return {
            "can_attempt_real_inference": False,
            "readiness_warning": "configured_model_file_missing",
            "next_step": "place_model_file_at_configured_path_or_update_config",
            "public_state": "model_missing",
            "operator_status_ko": "설정된 모델 파일 없음",
            "operator_next_step_ko": "설정된 위치에 모델 파일을 두거나 모델 경로 설정을 바꾸세요.",
        }
    if not real_model_loader_enabled:
        return {
            "can_attempt_real_inference": False,
            "readiness_warning": "real_model_loader_not_enabled",
            "next_step": "implement_and_enable_cpu_safe_real_model_loader",
            "public_state": "real_inference_disabled",
            "operator_status_ko": "실제 추론 비활성, metadata fallback 사용",
            "operator_next_step_ko": "metadata fallback 이벤트 경로를 유지하면서 CPU 안전 YOLO 로더를 점검하세요.",
        }
    return {
        "can_attempt_real_inference": True,
        "readiness_warning": None,
        "next_step": "run_cpu_smoke_inference",
        "public_state": "real_inference_active",
        "operator_status_ko": "실제 YOLO 추론 활성",
        "operator_next_step_ko": "카메라 품질 게이트와 이벤트 품질을 실측하세요.",
    }


def _number(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _bounded_number(value: Any, *, default: float, minimum: float, maximum: float) -> float:
    parsed = _number(value, default)
    if parsed < minimum or parsed > maximum:
        return default
    return parsed


def detect_from_metadata(metadata: dict[str, Any] | None) -> DetectionCandidate:
    """Return a deterministic placeholder detection from non-image metadata."""
    metadata = metadata or {}
    motion_score = max(0.0, min(1.0, _number(metadata.get("motion_score"))))
    obstruction_score = max(0.0, min(1.0, _number(metadata.get("obstruction_score"))))
    camera_available = metadata.get("camera_available", True)

    details = {
        "source": "cpu_placeholder_detector",
        "privacy": "metadata_only_no_frame_storage",
        "inputs": {
            "motion_score": motion_score,
            "obstruction_score": obstruction_score,
            "camera_available": bool(camera_available),
        },
        "note": "YOLO11 optional; deterministic local fallback only when real model/dependencies are unavailable",
    }

    if camera_available is False:
        return DetectionCandidate(True, "camera_unavailable", 1.0, "medium", details)

    combined = max(obstruction_score, motion_score * 0.7)
    if combined >= 0.80:
        return DetectionCandidate(True, "road_obstacle", round(combined, 3), "high", details)
    if combined >= 0.55:
        return DetectionCandidate(True, "road_obstacle", round(combined, 3), "medium", details)

    return DetectionCandidate(False, "no_hazard", round(combined, 3), "none", details)


def yolo_label_ko(label: str) -> str:
    return {
        "person": "사람",
        "car": "승용차",
        "truck": "트럭",
        "bus": "버스",
        "motorcycle": "오토바이",
        "bicycle": "자전거",
        "traffic light": "신호등",
        "stop sign": "정지 표지판",
    }.get(label, label)


def risk_for_label(label: str) -> str:
    label = label.lower()
    if label in {"person", "car", "truck", "bus", "motorcycle", "bicycle"}:
        return "medium"
    return "low"
