"""Video stabilization engine: GoPro Quik 2-pass HyperSmooth + libvidstab + deshake.

Provides three tiers of stabilization:
  1. 2-pass `libvidstab` (`vidstabdetect` → `vidstabtransform`) when compiled into ffmpeg.
  2. 2-pass **HyperSmooth Optical-Flow + Rotation + Adaptive Zoom** (`stabilize_video_hypersmooth`)
     using OpenCV (`goodFeaturesToTrack` + `calcOpticalFlowPyrLK` + RANSAC `estimateAffinePartial2D`)
     and Gaussian trajectory smoothing (`scipy.ndimage.gaussian_filter1d`). Works everywhere OpenCV
     is installed (including macOS Homebrew ffmpeg builds that lack `libvidstab`), smoothing both
     camera shake (dx, dy) AND horizon roll/tilt rotation with zero black-border artifacts.
  3. Built-in ffmpeg `deshake` fallback when neither `libvidstab` nor OpenCV is available.

Can also be invoked directly as a fast subprocess by the native Rust live-preview server:
    python -m aftermovie.render.stabilize <src> <out> --start 1.5 --dur 2.5 --mode quik --width 854 --height 480 --fps 30
"""
from __future__ import annotations

import argparse
import math
import os
import subprocess
import sys
import threading
from dataclasses import dataclass
from pathlib import Path

from aftermovie.ffmpeg_cmd import log

_LOCK = threading.Lock()
_HAS_VIDSTAB_CACHE: bool | None = None


@dataclass(frozen=True)
class StabilizePreset:
    name: str
    sigma_s: float        # Gaussian smoothing window in seconds (~0.35s gentle .. ~1.2s locked)
    max_crop_frac: float  # Max per-side zoom/crop margin (0.06..0.16) to hide wobble borders
    rot_strength: float   # Fraction of rotational roll/tilt jitter removed (0.0..1.0)
    vidstab_smoothing: int
    vidstab_zoom: int


STABILIZE_PRESETS: dict[str, StabilizePreset] = {
    "gentle": StabilizePreset(
        name="gentle",
        sigma_s=0.38,
        max_crop_frac=0.06,
        rot_strength=0.70,
        vidstab_smoothing=12,
        vidstab_zoom=4,
    ),
    "quik": StabilizePreset(
        name="quik",
        sigma_s=0.75,
        max_crop_frac=0.11,
        rot_strength=0.92,
        vidstab_smoothing=24,
        vidstab_zoom=6,
    ),
    "locked": StabilizePreset(
        name="locked",
        sigma_s=1.25,
        max_crop_frac=0.15,
        rot_strength=0.98,
        vidstab_smoothing=38,
        vidstab_zoom=8,
    ),
    "horizon": StabilizePreset(
        name="horizon",
        sigma_s=1.0,
        max_crop_frac=0.18,
        rot_strength=1.0,
        vidstab_smoothing=32,
        vidstab_zoom=10,
    ),
}


def normalize_stabilize_mode(raw: object) -> str:
    """Normalize bool/string stabilization settings to 'off'|'gentle'|'quik'|'locked'|'horizon'."""
    if raw is None or raw is False:
        return "off"
    if raw is True:
        return "quik"
    s = str(raw).strip().lower()
    if s in ("", "0", "false", "no", "off", "none"):
        return "off"
    if s in ("gentle", "low", "soft", "light"):
        return "gentle"
    if s in ("locked", "tripod", "max", "heavy", "ultra"):
        return "locked"
    if s in ("horizon", "horizon_lock", "horizon-lock", "level", "360"):
        return "horizon"
    if s in ("quik", "hypersmooth", "smooth", "strong", "medium", "on", "1", "true", "yes"):
        return "quik"
    return "off"


def ffmpeg_has_vidstab() -> bool:
    """Return True iff the active ffmpeg binary supports vidstabdetect + vidstabtransform."""
    global _HAS_VIDSTAB_CACHE
    with _LOCK:
        if _HAS_VIDSTAB_CACHE is not None:
            return _HAS_VIDSTAB_CACHE

    has_detect = False
    has_transform = False
    try:
        res = subprocess.run(
            ["ffmpeg", "-hide_banner", "-filters"],
            check=False,
            capture_output=True,
            text=True,
        )
        for line in (res.stdout or "").splitlines():
            parts = line.split()
            if len(parts) >= 2:
                if parts[1] == "vidstabdetect":
                    has_detect = True
                elif parts[1] == "vidstabtransform":
                    has_transform = True
    except (FileNotFoundError, OSError):
        pass

    avail = has_detect and has_transform
    with _LOCK:
        _HAS_VIDSTAB_CACHE = avail
    return avail


def _find_rust_stabilizer() -> Path | None:
    if os.environ.get("AFTERMOVIE_RUST_STABILIZE", "1") == "0":
        return None
    try:
        from aftermovie.select.server import find_rust_editor_binary

        return find_rust_editor_binary()
    except Exception:
        return None


def hypersmooth_available() -> bool:
    """Return True iff the native Rust stabilizer or OpenCV + NumPy is installed."""
    if _find_rust_stabilizer() is not None:
        return True
    try:
        import cv2  # noqa: F401
        import numpy  # noqa: F401
        return True
    except Exception:
        return False


def clear_cache() -> None:
    """Reset cached capability probe (for tests)."""
    global _HAS_VIDSTAB_CACHE
    with _LOCK:
        _HAS_VIDSTAB_CACHE = None


def _escape_filter_val(path: Path) -> str:
    return (
        path.as_posix()
        .replace("\\", "\\\\")
        .replace(":", "\\:")
        .replace("'", "\\'")
        .replace(",", "\\,")
    )


def build_stabilize_filter(
    src: Path,
    *,
    start_s: float,
    duration_s: float,
    work_dir: Path,
    tag: str = "stab",
    mode: str = "quik",
) -> str:
    """Return an ffmpeg video filter string that stabilizes `src[start_s : start_s+duration_s]`.

    Uses 2-pass `vidstabdetect` → `vidstabtransform` when available; falls back
    to built-in single-pass `deshake` if `libvidstab` is missing or pass-1 fails.
    """
    if not ffmpeg_has_vidstab():
        return "deshake"

    preset = STABILIZE_PRESETS.get(normalize_stabilize_mode(mode), STABILIZE_PRESETS["quik"])
    work_dir.mkdir(parents=True, exist_ok=True)
    trf = work_dir / f"{tag}.trf"
    esc_trf = _escape_filter_val(trf)
    cmd = [
        "ffmpeg", "-y", "-v", "error",
        "-ss", f"{max(0.0, start_s):.3f}",
        "-t", f"{max(0.2, duration_s):.3f}",
        "-i", str(src),
        "-an",
        "-vf", f"vidstabdetect=shakiness=8:accuracy=12:result='{esc_trf}'",
        "-f", "null", "-",
    ]
    try:
        res = subprocess.run(cmd, check=False, capture_output=True, text=True)
        if res.returncode == 0 and trf.is_file() and trf.stat().st_size > 0:
            return (
                f"vidstabtransform=input='{esc_trf}':smoothing={preset.vidstab_smoothing}:"
                f"zoom={preset.vidstab_zoom}:optzoom=2:interpol=bicubic,"
                f"unsharp=5:5:0.4:3:3:0.0"
            )
    except (FileNotFoundError, OSError) as exc:
        log(f"  ! vidstabdetect failed ({exc}), falling back to deshake")

    return "deshake"


def _gaussian_smooth_1d(arr: "object", sigma: float) -> "object":
    """Smooth a 1-D numpy trajectory with edge-safe Gaussian filtering."""
    import numpy as np

    if len(arr) <= 2 or sigma <= 0.25:
        return arr.copy()
    try:
        from scipy.ndimage import gaussian_filter1d
        return gaussian_filter1d(arr, sigma=sigma, mode="nearest")
    except Exception:
        # Pure-NumPy fallback if scipy is absent.
        radius = max(1, int(round(sigma * 3.0)))
        x = np.arange(-radius, radius + 1, dtype=np.float64)
        kernel = np.exp(-0.5 * (x / sigma) ** 2)
        kernel /= kernel.sum()
        padded = np.pad(arr, radius, mode="edge")
        return np.convolve(padded, kernel, mode="valid")


def _probe_video_meta(src: Path) -> tuple[int, int, float]:
    """Return `(width, height, fps)` for `src` via ffprobe."""
    cmd = [
        "ffprobe", "-v", "error",
        "-select_streams", "v:0",
        "-show_entries", "stream=width,height,r_frame_rate",
        "-of", "csv=p=0",
        str(src),
    ]
    res = subprocess.run(cmd, check=False, capture_output=True, text=True)
    parts = [p.strip() for p in (res.stdout or "").strip().splitlines()[0].split(",")] if res.stdout.strip() else []
    w = int(parts[0]) if len(parts) >= 1 and parts[0].isdigit() else 1280
    h = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 720
    fps = 30.0
    if len(parts) >= 3 and parts[2]:
        if "/" in parts[2]:
            num, den = parts[2].split("/", 1)
            try:
                d = float(den)
                fps = float(num) / d if d > 0 else 30.0
            except ValueError:
                fps = 30.0
        else:
            try:
                fps = float(parts[2])
            except ValueError:
                fps = 30.0
    return w, h, max(12.0, min(120.0, fps))


def stabilize_video_hypersmooth(
    src: Path,
    out: Path,
    *,
    start_s: float,
    duration_s: float,
    mode: str = "quik",
    target_w: int | None = None,
    target_h: int | None = None,
    target_fps: int | None = None,
    keep_audio: bool = True,
    bitrate: str = "6M",
) -> bool:
    """2-pass GoPro Quik / HyperSmooth optical-flow + rotation stabilizer.

    Decodes only `[start_s : start_s + duration_s]` at target preview/render
    dimensions, tracks 2D similarity motion `(dx, dy, d_angle)` with RANSAC
    affine estimation on a fast 320px analysis pyramid, smooths the cumulative
    camera trajectory with an edge-safe Gaussian gimbal curve, applies minimal
    adaptive zoom to hide border bounce, and encodes with macOS VideoToolbox
    (falling back to `libx264`).

    Returns True iff `out` was written cleanly.
    """
    norm_mode = normalize_stabilize_mode(mode)
    if norm_mode == "off":
        return False

    src_w, src_h, src_fps = _probe_video_meta(src)

    # Compute clean even output dimensions preserving aspect ratio.
    if target_w and target_h:
        scale_f = min(target_w / max(1, src_w), target_h / max(1, src_h), 1.0)
        w = max(2, int(round(src_w * scale_f)) & ~1)
        h = max(2, int(round(src_h * scale_f)) & ~1)
    elif target_w:
        scale_f = min(target_w / max(1, src_w), 1.0)
        w = max(2, int(round(src_w * scale_f)) & ~1)
        h = max(2, int(round(src_h * scale_f)) & ~1)
    else:
        w = max(2, src_w & ~1)
        h = max(2, src_h & ~1)

    fps = float(target_fps) if target_fps else src_fps
    dur = max(0.2, float(duration_s))
    start = max(0.0, float(start_s))

    # Fast path: Pure-Rust 2-pass HyperSmooth (GPMF gyro first, optical-flow fallback)
    # — ~5-8x faster than Python/OpenCV and pixel-identical to the Rust live preview!
    rust_bin = _find_rust_stabilizer()
    if rust_bin is not None:
        cmd = [
            str(rust_bin),
            "stabilize",
            "--src", str(src),
            "--out", str(out),
            "--start", f"{start:.3f}",
            "--duration", f"{dur:.3f}",
            "--mode", norm_mode,
            "--width", str(w),
            "--height", str(h),
            "--fps", str(int(round(fps))),
            "--bitrate", str(bitrate),
        ]
        try:
            res = subprocess.run(cmd, capture_output=True, timeout=180)
            if res.returncode == 0 and out.is_file() and out.stat().st_size > 512:
                return True
        except Exception:
            pass

    if not hypersmooth_available():
        return False
    try:
        import cv2
        import numpy as np
    except Exception:
        return False

    preset = STABILIZE_PRESETS[norm_mode]

    # Decode cut frames directly from ffmpeg into BGR24 buffers (hardware-fast seek!).
    vf_in = f"scale={w}:{h}:flags=fast_bilinear"
    if target_fps:
        vf_in += f",fps={int(target_fps)}"
    dec_cmd = [
        "ffmpeg", "-v", "error",
        "-ss", f"{start:.3f}",
        "-i", str(src),
        "-t", f"{dur:.3f}",
        "-an",
        "-vf", vf_in,
        "-pix_fmt", "bgr24",
        "-f", "rawvideo", "pipe:1",
    ]
    dec = subprocess.Popen(dec_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    frame_bytes = w * h * 3
    frames: list[np.ndarray] = []
    assert dec.stdout is not None
    try:
        while True:
            buf = dec.stdout.read(frame_bytes)
            if len(buf) < frame_bytes:
                break
            frames.append(np.frombuffer(buf, dtype=np.uint8).reshape((h, w, 3)))
            # Safety cap so a malformed duration never exhausts RAM.
            if len(frames) >= 1800:
                break
    finally:
        dec.stdout.close()
        dec.wait()

    n = len(frames)
    if n < 3:
        return False

    # Pass 1: Track frame-to-frame similarity transform (dx, dy, da) on 320px gray.
    track_w = min(320, w)
    track_scale = track_w / float(w)
    track_h = max(16, int(round(h * track_scale)))
    inv_scale = float(w) / float(track_w)

    transforms = np.zeros((n - 1, 3), dtype=np.float64)
    prev_gray = cv2.cvtColor(
        cv2.resize(frames[0], (track_w, track_h), interpolation=cv2.INTER_AREA),
        cv2.COLOR_BGR2GRAY,
    )
    lk_params = dict(
        winSize=(19, 19),
        maxLevel=3,
        criteria=(cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 20, 0.03),
    )

    for i in range(1, n):
        curr_gray = cv2.cvtColor(
            cv2.resize(frames[i], (track_w, track_h), interpolation=cv2.INTER_AREA),
            cv2.COLOR_BGR2GRAY,
        )
        pts_prev = cv2.goodFeaturesToTrack(
            prev_gray, maxCorners=160, qualityLevel=0.015, minDistance=14, blockSize=5,
        )
        if pts_prev is not None and len(pts_prev) >= 8:
            pts_curr, status, _ = cv2.calcOpticalFlowPyrLK(
                prev_gray, curr_gray, pts_prev, None, **lk_params,
            )
            if pts_curr is not None and status is not None:
                good_mask = status.ravel() == 1
                p0 = pts_prev[good_mask]
                p1 = pts_curr[good_mask]
                if len(p0) >= 6:
                    m, _inliers = cv2.estimateAffinePartial2D(
                        p0, p1, method=cv2.RANSAC, ransacReprojThreshold=3.0,
                    )
                    if m is not None:
                        dx = float(m[0, 2]) * inv_scale
                        dy = float(m[1, 2]) * inv_scale
                        da = math.atan2(float(m[1, 0]), float(m[0, 0]))
                        # Reject extreme outlier spikes (e.g. abrupt occlusion).
                        if abs(dx) < w * 0.18 and abs(dy) < h * 0.18 and abs(da) < 0.25:
                            transforms[i - 1] = (dx, dy, da)
        prev_gray = curr_gray

    # Cumulative trajectory -> edge-safe Gaussian gimbal smoothing.
    traj = np.vstack([np.zeros((1, 3), dtype=np.float64), np.cumsum(transforms, axis=0)])
    sigma_frames = max(3.0, preset.sigma_s * fps)
    smooth_traj = np.column_stack([
        _gaussian_smooth_1d(traj[:, 0], sigma_frames),
        _gaussian_smooth_1d(traj[:, 1], sigma_frames),
        _gaussian_smooth_1d(traj[:, 2], sigma_frames),
    ])
    diff = smooth_traj - traj
    diff[:, 2] *= preset.rot_strength

    # Soft-limit corrections inside the crop budget using smooth tanh saturation
    # so big deliberate pans glide naturally without hitting a hard stop or exposing black borders.
    max_tx = w * preset.max_crop_frac * 0.68
    max_ty = h * preset.max_crop_frac * 0.68
    max_rot = math.radians(4.5 if norm_mode == "gentle" else (7.5 if norm_mode == "quik" else 10.5))

    corr_x = max_tx * np.tanh(diff[:, 0] / max(1.0, max_tx))
    corr_y = max_ty * np.tanh(diff[:, 1] / max(1.0, max_ty))
    corr_a = max_rot * np.tanh(diff[:, 2] / max(1e-4, max_rot))

    # Adaptive minimal zoom that covers the worst-case translation + rotation corner shift.
    peak_tx = float(np.max(np.abs(corr_x))) / float(w)
    peak_ty = float(np.max(np.abs(corr_y))) / float(h)
    peak_rot_margin = 0.5 * float(np.max(np.abs(corr_a))) * (w / float(h) + h / float(w)) * 0.5
    needed_margin = min(preset.max_crop_frac, max(0.025, max(peak_tx, peak_ty) * 1.18 + peak_rot_margin))
    zoom_scale = 1.0 / max(0.75, 1.0 - 2.0 * needed_margin)
    cx, cy = w * 0.5, h * 0.5

    # Pass 2: Warp frames & pipe directly into ffmpeg hardware encoder (+ original audio).
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = out.parent / f".{out.stem}.{id(frames)}.tmp.mp4"

    def _encode_frames(use_vt: bool) -> bool:
        enc_cmd = [
            "ffmpeg", "-y", "-v", "error",
            "-f", "rawvideo",
            "-pix_fmt", "bgr24",
            "-s", f"{w}x{h}",
            "-r", f"{fps:.4f}",
            "-i", "pipe:0",
        ]
        if keep_audio:
            enc_cmd.extend([
                "-ss", f"{start:.3f}",
                "-t", f"{dur:.3f}",
                "-i", str(src),
                "-map", "0:v:0",
                "-map", "1:a:0?",
            ])
        enc_cmd.extend(["-pix_fmt", "yuv420p"])
        if use_vt and sys.platform == "darwin":
            enc_cmd.extend(["-c:v", "h264_videotoolbox", "-b:v", bitrate, "-allow_sw", "1"])
        else:
            enc_cmd.extend(["-c:v", "libx264", "-preset", "ultrafast", "-crf", "22"])
        if keep_audio:
            enc_cmd.extend(["-c:a", "aac", "-b:a", "128k", "-ac", "2", "-shortest"])
        else:
            enc_cmd.append("-an")
        enc_cmd.extend(["-movflags", "+faststart", str(tmp_out)])

        proc = subprocess.Popen(enc_cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
        assert proc.stdin is not None
        try:
            for idx, frame in enumerate(frames):
                ang = float(corr_a[idx])
                ca = math.cos(ang) * zoom_scale
                sa = math.sin(ang) * zoom_scale
                tx = float(corr_x[idx])
                ty = float(corr_y[idx])
                # Affine matrix: rotate + zoom about frame center, then apply smoothed translation.
                m = np.array([
                    [ca, -sa, (1.0 - ca) * cx + sa * cy + tx],
                    [sa,  ca, -sa * cx + (1.0 - ca) * cy + ty],
                ], dtype=np.float64)
                warped = cv2.warpAffine(
                    frame, m, (w, h),
                    flags=cv2.INTER_LINEAR,
                    borderMode=cv2.BORDER_REFLECT_101,
                )
                proc.stdin.write(warped.tobytes())
        except BrokenPipeError:
            pass
        finally:
            try:
                proc.stdin.close()
            except Exception:
                pass
        rc = proc.wait()
        return rc == 0 and tmp_out.is_file() and tmp_out.stat().st_size > 256

    ok = _encode_frames(use_vt=True)
    if not ok:
        tmp_out.unlink(missing_ok=True)
        ok = _encode_frames(use_vt=False)
    if not ok:
        tmp_out.unlink(missing_ok=True)
        return False

    tmp_out.replace(out)
    return True


def _main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="2-pass GoPro Quik HyperSmooth stabilizer")
    ap.add_argument("src", type=Path)
    ap.add_argument("out", type=Path)
    ap.add_argument("--start", type=float, default=0.0)
    ap.add_argument("--dur", type=float, default=2.5)
    ap.add_argument("--mode", type=str, default="quik")
    ap.add_argument("--width", type=int, default=854)
    ap.add_argument("--height", type=int, default=480)
    ap.add_argument("--fps", type=int, default=30)
    ap.add_argument("--bitrate", type=str, default="2500k")
    ap.add_argument("--no-audio", action="store_true")
    args = ap.parse_args(argv)
    ok = stabilize_video_hypersmooth(
        args.src,
        args.out,
        start_s=args.start,
        duration_s=args.dur,
        mode=args.mode,
        target_w=args.width or None,
        target_h=args.height or None,
        target_fps=args.fps or None,
        keep_audio=not args.no_audio,
        bitrate=args.bitrate,
    )
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(_main())
