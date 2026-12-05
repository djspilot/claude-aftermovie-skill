"""Per-second face detection via MediaPipe Tasks FaceDetector.

We sample 1 frame/sec via ffmpeg image2pipe → MJPEG → PIL → numpy, then run
FaceDetector and store the top face's bbox for each second of the clip.

The whole feature is gated: if mediapipe is missing or fails to load the
model, faces is detected as unavailable() and analyze_clip skips it. The
reframe pipeline then falls back to a centered crop.
"""
from __future__ import annotations

import io
import math
import subprocess
from pathlib import Path
from typing import Any

from aftermovie.config import models_dir
from aftermovie.optional_dep import optional_import

_MODEL_NAME = "blaze_face_short_range.tflite"

_MEDIAPIPE = optional_import(
    "mediapipe",
    warning="  ! mediapipe not installed — face detection / smart reframe "
            "disabled (pip install mediapipe).",
)


def available() -> bool:
    """Cheap check for `mediapipe + model file`."""
    if not _MEDIAPIPE.available:
        return False
    return (models_dir() / _MODEL_NAME).is_file()


def _make_detector():
    from mediapipe.tasks.python import vision
    from mediapipe.tasks.python.core.base_options import BaseOptions

    model_path = models_dir() / _MODEL_NAME
    opts = vision.FaceDetectorOptions(
        base_options=BaseOptions(model_asset_path=str(model_path)),
        running_mode=vision.RunningMode.IMAGE,
        min_detection_confidence=0.5,
    )
    return vision.FaceDetector.create_from_options(opts)


def face_prominence(bbox: dict[str, Any]) -> float | None:
    """Compute a [0, 1] framing prominence score for a normalized face bbox.

    Combines face area (70% weight; a ~25%x25% close-up saturates at 1.0)
    with frame centrality (30% weight) so genuine close-up/centered human
    reactions outrank tiny distant background faces.

    Returns `None` for legacy/unnormalized boxes (w > 1 or h > 1) so callers
    can fall back gracefully to the flat legacy face weight.
    """
    try:
        w = float(bbox.get("w", 0.0))
        h = float(bbox.get("h", 0.0))
    except (TypeError, ValueError):
        return None
    if not (0.0 < w <= 1.0 and 0.0 < h <= 1.0):
        return None
    area = w * h
    area_score = min(1.0, area / 0.06)
    cx = float(bbox.get("cx", float(bbox.get("x", 0.5)) + w / 2.0))
    cy = float(bbox.get("cy", float(bbox.get("y", 0.5)) + h / 2.0))
    dist = math.hypot(cx - 0.5, cy - 0.5)
    center_score = max(0.0, 1.0 - dist / 0.6)
    return round(0.7 * area_score + 0.3 * center_score, 4)


def detect_per_second(path: Path, duration_s: float) -> list[dict[str, Any] | None]:
    """Return a list of length max(1, int(duration_s)) with the top face bbox
    per sampled second (or None if no face was found that second).

    Each bbox is a dict {x, y, w, h, score, cx, cy} where the coordinates
    are normalized to the source resolution.
    """
    if not available():
        return [None] * max(1, int(duration_s))

    import mediapipe as mp
    import numpy as np
    from PIL import Image

    detector = _make_detector()
    n_sec = max(1, int(duration_s))

    cmd = [
        "ffmpeg", "-v", "error", "-y",
        "-i", str(path),
        "-vf", "fps=1",
        "-f", "image2pipe", "-c:v", "mjpeg", "-q:v", "4",
        "-",
    ]
    proc = subprocess.run(cmd, capture_output=True, check=False)
    if proc.returncode != 0 or not proc.stdout:
        return [None] * n_sec

    # Split the MJPEG stream into individual JPEG frames.
    raw = proc.stdout
    soi = b"\xff\xd8"
    eoi = b"\xff\xd9"
    frames: list[bytes] = []
    i = 0
    while True:
        s = raw.find(soi, i)
        if s < 0:
            break
        e = raw.find(eoi, s)
        if e < 0:
            break
        frames.append(raw[s : e + 2])
        i = e + 2

    results: list[dict[str, Any] | None] = []
    for f in frames[:n_sec]:
        try:
            img = Image.open(io.BytesIO(f)).convert("RGB")
            arr = np.array(img)
            mp_image = mp.Image(image_format=mp.ImageFormat.SRGB, data=arr)
            det = detector.detect(mp_image)
        except Exception:
            results.append(None)
            continue
        if not det.detections:
            results.append(None)
            continue
        w_img, h_img = img.size
        candidates: list[dict[str, Any]] = []
        for d in det.detections:
            bbox = d.bounding_box
            nw = bbox.width / w_img
            nh = bbox.height / h_img
            cx = (bbox.origin_x + bbox.width / 2) / w_img
            cy = (bbox.origin_y + bbox.height / 2) / h_img
            score = float(d.categories[0].score) if d.categories else 0.0
            entry = {
                "x": bbox.origin_x / w_img,
                "y": bbox.origin_y / h_img,
                "w": nw,
                "h": nh,
                "score": score,
                "cx": cx,
                "cy": cy,
                "area": round(nw * nh, 5),
            }
            entry["prominence"] = face_prominence(entry) or 0.0
            candidates.append(entry)
        best_entry = max(candidates, key=lambda c: c["score"] * (0.5 + c["prominence"]))
        results.append(best_entry)

    # Pad if we got fewer frames than expected seconds.
    while len(results) < n_sec:
        results.append(None)
    return results
