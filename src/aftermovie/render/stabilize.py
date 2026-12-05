"""Video stabilization helper: 2-pass libvidstab with automatic deshake fallback.

When `--stabilize` is active on a gyro-shaky Entry, we prefer ffmpeg's two-pass
`vidstabdetect` → `vidstabtransform` pipeline (far smoother than single-pass
`deshake`, with adaptive zoom to hide border bounce). On minimal ffmpeg builds
compiled without `libvidstab`, we fall back seamlessly to `deshake`.
"""
from __future__ import annotations

import subprocess
import threading
from pathlib import Path

from aftermovie.ffmpeg_cmd import log

_LOCK = threading.Lock()
_HAS_VIDSTAB_CACHE: bool | None = None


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
) -> str:
    """Return an ffmpeg video filter string that stabilizes `src[start_s : start_s+duration_s]`.

    Uses 2-pass `vidstabdetect` → `vidstabtransform` when available; falls back
    to built-in single-pass `deshake` if `libvidstab` is missing or pass-1 fails.
    """
    if not ffmpeg_has_vidstab():
        return "deshake"

    work_dir.mkdir(parents=True, exist_ok=True)
    trf = work_dir / f"{tag}.trf"
    esc_trf = _escape_filter_val(trf)
    cmd = [
        "ffmpeg", "-y", "-v", "error",
        "-ss", f"{max(0.0, start_s):.3f}",
        "-t", f"{max(0.2, duration_s):.3f}",
        "-i", str(src),
        "-an",
        "-vf", f"vidstabdetect=shakiness=6:accuracy=9:result='{esc_trf}'",
        "-f", "null", "-",
    ]
    try:
        res = subprocess.run(cmd, check=False, capture_output=True, text=True)
        if res.returncode == 0 and trf.is_file() and trf.stat().st_size > 0:
            return (
                f"vidstabtransform=input='{esc_trf}':smoothing=15:zoom=4:"
                f"optzoom=1:interpol=bicubic,"
                f"unsharp=5:5:0.4:3:3:0.0"
            )
    except (FileNotFoundError, OSError) as exc:
        log(f"  ! vidstabdetect failed ({exc}), falling back to deshake")

    return "deshake"
