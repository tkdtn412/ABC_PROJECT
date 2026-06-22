from __future__ import annotations

"""CPU-safe placeholder detector for metadata-only local MVP events.

This module intentionally does not accept, decode, store, or return images/video.
It converts simple camera-side metadata into a deterministic event candidate so the
API/pipeline can be exercised before a real YOLO model is approved/configured.
"""

import os
from dataclasses import dataclass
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
    """Config-driven detector settings for the local metadata-only MVP.

    The wrapper intentionally avoids loading paid/GPU dependencies. A configured
    model path is reported as present/missing metadata only; frame inference can
    be added later behind the same contract after user approval.
    """

    model_path: str | None = None
    confidence_threshold: float = 0.55
    target_fps: float = 2.0

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "DetectorConfig":
        values = env or os.environ
        threshold = _bounded_number(values.get("ABC_DETECTOR_CONFIDENCE_THRESHOLD"), default=0.55, minimum=0.0, maximum=1.0)
        fps = max(1.0, _number(values.get("ABC_DETECTOR_FPS"), default=2.0))
        model_path = str(values.get("ABC_DETECTOR_MODEL_PATH") or "").strip() or None
        return cls(model_path=model_path, confidence_threshold=threshold, target_fps=fps)


class MetadataFallbackDetector:
    """CPU-safe detector facade with YOLO SKIP semantics and metadata fallback."""

    def __init__(self, config: DetectorConfig | None = None):
        self.config = config or DetectorConfig.from_env()

    def status(self) -> dict[str, Any]:
        model_path = self.config.model_path
        if not model_path:
            yolo_status = "skipped_no_model_path_configured"
            model_status = "not_configured"
            model_file_present = False
            configured_model_name = None
        else:
            path = Path(model_path)
            model_file_present = path.is_file()
            model_status = "present_not_enabled" if model_file_present else "missing"
            yolo_status = "model_present_yolo_loader_not_enabled" if model_file_present else "skipped_model_file_missing"
            configured_model_name = path.name
        readiness = model_readiness_summary(
            model_path_configured=bool(model_path),
            model_file_present=model_file_present,
            real_model_loader_enabled=False,
        )
        return {
            "mode": "mock_metadata_fallback",
            "current_mode": "mock_metadata_fallback",
            "backend_type": "metadata_fallback",
            "fallback_detector_active": True,
            "yolo_status": yolo_status,
            "model_status": model_status,
            "model_path_configured": bool(model_path),
            "model_file_present": model_file_present,
            "yolo_model_file_exists": model_file_present,
            "configured_model_name": configured_model_name,
            "real_model_inference_active": False,
            "real_model_ready": False,
            "inference_activation": "disabled_until_real_model_loader_is_added",
            "can_attempt_real_inference": readiness["can_attempt_real_inference"],
            "readiness_warning": readiness["readiness_warning"],
            "next_step": readiness["next_step"],
            "contract": self.contract_status(model_status=model_status, model_file_present=model_file_present),
            "config_source": "env",
            "safe_to_publish": True,
            "model_path_redacted": True,
            "confidence_threshold": self.config.confidence_threshold,
            "target_fps": self.config.target_fps,
            "privacy": "metadata_only_no_frame_storage",
        }

    def contract_status(self, *, model_status: str | None = None, model_file_present: bool | None = None) -> dict[str, Any]:
        """Return a stable detector contract for API/UI clients.

        The contract is intentionally metadata-only so it can be published on the
        dashboard without exposing model paths, frame paths, stream URLs, or any
        credential material.
        """
        if model_file_present is None:
            model_file_present = bool(self.config.model_path and Path(self.config.model_path).is_file())
        status = model_status or ("present_not_enabled" if model_file_present else "not_configured")
        return {
            "version": "metadata-fallback-v1",
            "accepted_input": "metadata_json_only",
            "accepted_metadata_fields": [
                "motion_score",
                "obstruction_score",
                "camera_available",
                "bbox",
                "sender_settings",
            ],
            "emitted_labels": ["road_obstacle", "camera_unavailable", "no_hazard"],
            "frame_bytes_allowed": False,
            "frame_paths_allowed": False,
            "camera_streams_allowed": False,
            "fallback_detector_active": True,
            "real_model_ready": False,
            "model_status": status,
            "real_model_enablement_requirements": [
                "local_model_file_configured_and_present",
                "real_yolo_loader_implemented",
                "cpu_or_user_approved_gpu_runtime_selected",
                "privacy_review_for_frame_handling_completed",
            ],
            "privacy": "metadata_only_no_frame_storage",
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


def build_detector_from_env(env: Mapping[str, str] | None = None) -> MetadataFallbackDetector:
    return MetadataFallbackDetector(DetectorConfig.from_env(env))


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
        }
    if not model_file_present:
        return {
            "can_attempt_real_inference": False,
            "readiness_warning": "configured_model_file_missing",
            "next_step": "place_model_file_at_configured_path_or_update_config",
        }
    if not real_model_loader_enabled:
        return {
            "can_attempt_real_inference": False,
            "readiness_warning": "real_model_loader_not_enabled",
            "next_step": "implement_and_enable_cpu_safe_real_model_loader",
        }
    return {
        "can_attempt_real_inference": True,
        "readiness_warning": None,
        "next_step": "run_cpu_smoke_inference",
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
    """Return a deterministic placeholder detection from non-image metadata.

    Supported optional inputs:
    - motion_score: 0.0..1.0 signal from a sender-side lightweight process
    - obstruction_score: 0.0..1.0 signal for suspected object/blocked road area
    - camera_available: bool, used to flag camera health rather than road hazard
    """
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
        "note": "YOLO/real-frame inference not enabled; deterministic local fallback only",
    }

    if camera_available is False:
        return DetectionCandidate(True, "camera_unavailable", 1.0, "medium", details)

    combined = max(obstruction_score, motion_score * 0.7)
    if combined >= 0.80:
        return DetectionCandidate(True, "road_obstacle", round(combined, 3), "high", details)
    if combined >= 0.55:
        return DetectionCandidate(True, "road_obstacle", round(combined, 3), "medium", details)

    return DetectionCandidate(False, "no_hazard", round(combined, 3), "none", details)
