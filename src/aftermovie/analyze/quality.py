"""Per-second sharpness + exposure metrics for video clips.

Both signals run on frames sampled at 1 Hz via OpenCV (cv2). When cv2 is not
importable both functions short-circuit to an empty list and we log a single
warning the first time we're called — the scorer treats missing data as
"neutral" and skips the corresponding penalties.

Sharpness uses the variance of the Laplacian on a grayscale frame: textured /
in-focus frames produce wide gradient distributions, motion-blurred or
defocused frames produce narrow ones. The raw values span several orders of
magnitude across cameras and exposures, so we min-max normalize the result
WITHIN each clip into [0, 1] before handing it to the scorer.

Exposure is the mean luminance of the frame, in [0, 1]. Pitch-black frames
sit at 0; pure-white blown-out frames sit at 1; well-exposed mid-tones land
near 0.5. The scorer's job is to penalize the extremes (`< 0.25` or
`> 0.85`); the analyzer just reports the raw signal.
"""
from __future__ import annotations

from pathlib import Path

from aftermovie.optional_dep import optional_import

_CV2 = optional_import(
    "cv2",
    warning="! cv2 not installed — sharpness/exposure skipped "
            "(pip install opencv-python-headless)",
)


def available() -> bool:
    """True iff cv2 imported. Sibling analyzers use the same pattern."""
    return _CV2.available


def _sampled_grayscale_frames(path: Path, duration: float, fps: float):
    """Yield (sec_idx, grayscale_frame) pairs at ~1 Hz from `path`.

    Picks one frame per integer second by stepping `fps` frames at a time
    rather than re-seeking — VideoCapture seek on H.264 hops to the nearest
    keyframe and would skew sharpness toward the I-frames.
    """
    cv2 = _CV2.module
    cap = cv2.VideoCapture(str(path))
    if not cap.isOpened():
        return
    try:
        n_sec = max(1, int(duration))
        step = max(1, int(round(fps)))
        next_target = 0  # frame index we want next
        cur = 0
        emitted = 0
        while emitted < n_sec:
            ok, frame = cap.read()
            if not ok:
                break
            if cur == next_target:
                if frame.ndim == 3:
                    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
                else:
                    gray = frame
                yield emitted, gray
                emitted += 1
                next_target += step
            cur += 1
    finally:
        cap.release()


def sharpness_per_second(path: Path, duration: float, fps: float) -> list[float]:
    """Per-second sharpness in [0, 1], min-max normalized within the clip.

    Returns [] if cv2 is unavailable or the file can't be opened.
    """
    cv2 = _CV2.require()
    if cv2 is None:
        return []
    raw: list[float] = []
    for _, gray in _sampled_grayscale_frames(path, duration, fps):
        lap = cv2.Laplacian(gray, cv2.CV_64F)
        raw.append(float(lap.var()))
    if not raw:
        return []
    lo = min(raw)
    hi = max(raw)
    if hi - lo < 1e-9:
        # Flat distribution — every second equally (un)sharp. Mid-value keeps
        # the scorer from flagging the whole clip as blurry.
        return [0.5] * len(raw)
    return [(v - lo) / (hi - lo) for v in raw]


def exposure_per_second(path: Path, duration: float, fps: float) -> list[float]:
    """Per-second mean luminance in [0, 1]. 0 = pitch black, 1 = blown white.

    Returns [] if cv2 is unavailable or the file can't be opened.
    """
    if _CV2.require() is None:
        return []
    out: list[float] = []
    for _, gray in _sampled_grayscale_frames(path, duration, fps):
        out.append(float(gray.mean()) / 255.0)
    return out


def color_stats_per_second(
    path: Path, duration: float, fps: float,
) -> tuple[list[float], list[float]]:
    """Per-second `(saturation_per_s, contrast_per_s)` in `[0, 1]` via OpenCV.

    Used by the planner to gently harmonize mixed-camera clips (iPhone vs GoPro
    vs flat DJI drone profiles) toward the folder's median saturation and
    contrast without flattening deliberate stylistic looks. Returns `([], [])`
    when cv2 is unavailable.
    """
    cv2 = _CV2.require()
    if cv2 is None:
        return [], []
    cap = cv2.VideoCapture(str(path))
    if not cap.isOpened():
        return [], []
    sats: list[float] = []
    conts: list[float] = []
    try:
        n_sec = max(1, int(duration))
        step = max(1, int(round(fps)))
        next_target = 0
        cur = 0
        emitted = 0
        while emitted < n_sec:
            ok, frame = cap.read()
            if not ok:
                break
            if cur == next_target:
                if frame.ndim == 3:
                    hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
                    sats.append(round(float(hsv[:, :, 1].mean()) / 255.0, 4))
                    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
                else:
                    sats.append(0.0)
                    gray = frame
                conts.append(round(min(1.0, float(gray.std()) / 80.0), 4))
                emitted += 1
                next_target += step
            cur += 1
    finally:
        cap.release()
    return sats, conts


def _load_grayscale_image(path: Path):
    """Load `path` as a 2D uint8 grayscale numpy array, supporting HEIC/HEIF via PIL."""
    cv2 = _CV2.require()
    if cv2 is None:
        return None
    if path.suffix.lower() not in (".heic", ".heif"):
        img = cv2.imread(str(path), cv2.IMREAD_GRAYSCALE)
        if img is not None:
            return img
    # Fallback via PIL + pillow_heif (handles HEIC/HEIF and non-ASCII paths).
    try:
        import numpy as np
        from PIL import Image, ImageOps
        try:
            import pillow_heif  # type: ignore[import-not-found]
            pillow_heif.register_heif_opener()
        except ImportError:
            pass
        with Image.open(path) as im:
            im = ImageOps.exif_transpose(im).convert("L")
            return np.asarray(im, dtype=np.uint8)
    except Exception:
        return None


def sharpness_for_image(path: Path) -> float | None:
    """Single sharpness value for a still image, scaled into [0, 1].

    Stills don't have per-clip context to normalize against, so we map raw
    Laplacian variance through a saturating curve: most photos land between
    50 (soft) and 1500 (tack sharp). Returns None if cv2 is unavailable.
    """
    cv2 = _CV2.require()
    if cv2 is None:
        return None
    img = _load_grayscale_image(path)
    if img is None:
        return None
    var = float(cv2.Laplacian(img, cv2.CV_64F).var())
    # Saturating map: 0 → 0, 500 → 0.5, ∞ → 1. Avoids per-clip normalization.
    return var / (var + 500.0)


def exposure_for_image(path: Path) -> float | None:
    """Single mean-luminance value for a still image in [0, 1]. None if cv2 missing."""
    img = _load_grayscale_image(path)
    if img is None:
        return None
    return float(img.mean()) / 255.0
