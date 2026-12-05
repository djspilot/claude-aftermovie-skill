"""HDR → SDR tone-mapping detection and ffmpeg filter builder.

Detects HDR transfer characteristics (HLG `arib-std-b67`, PQ / Dolby Vision
`smpte2084`, 10-bit BT.2020, or DOVI/mastering-display side data) via `ffprobe`
so mixed iPhone Dolby Vision / GoPro 10-bit HLG + SDR timelines render with
consistent Rec.709 color before LUT grading instead of looking washed out.

SDR clips pay zero filter cost (`hdr_tonemap_filter` returns `None`).
"""
from __future__ import annotations

import json
import subprocess
import threading
from pathlib import Path
from typing import Any

from aftermovie.ffmpeg_cmd import log

HDR_TRANSFERS = frozenset({"smpte2084", "arib-std-b67"})
HDR_PRIMARIES = frozenset({"bt2020"})
HDR_COLOR_SPACES = frozenset({"bt2020nc", "bt2020c"})
_HDR_SIDE_DATA_TOKENS = (
    "dovi",
    "dolby vision",
    "mastering display",
    "content light level",
)
_SUPPORTED_ALGORITHMS = frozenset({"hable", "mobius", "reinhard", "bt2390", "clip", "linear", "gamma"})

_LOCK = threading.Lock()
_PROBE_CACHE: dict[tuple[str, int, int], dict[str, Any]] = {}
_FILTER_CAPS_CACHE: tuple[bool, bool] | None = None
_WARNED_NO_TONEMAP = False


def is_hdr_stream(stream: dict[str, Any]) -> bool:
    """Return True if an ffprobe video stream dict describes HDR footage."""
    transfer = str(stream.get("color_transfer") or "").strip().lower()
    if transfer in HDR_TRANSFERS:
        return True

    primaries = str(stream.get("color_primaries") or "").strip().lower()
    color_space = str(stream.get("color_space") or "").strip().lower()
    pix_fmt = str(stream.get("pix_fmt") or "").strip().lower()
    is_10bit = "10" in pix_fmt or "12" in pix_fmt or "p010" in pix_fmt
    if is_10bit and (primaries in HDR_PRIMARIES or color_space in HDR_COLOR_SPACES):
        return True

    for sd in stream.get("side_data_list") or []:
        if not isinstance(sd, dict):
            continue
        sd_type = str(sd.get("side_data_type") or "").lower()
        if any(tok in sd_type for tok in _HDR_SIDE_DATA_TOKENS):
            return True

    return False


def probe_hdr_metadata(path: Path) -> dict[str, Any]:
    """Probe `path` once (cached by path/mtime/size) for HDR color metadata."""
    default: dict[str, Any] = {
        "is_hdr": False,
        "color_transfer": "",
        "color_primaries": "",
        "color_space": "",
        "pix_fmt": "",
    }
    try:
        resolved = path.expanduser().resolve()
        st = resolved.stat()
        cache_key = (str(resolved), int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        return default

    with _LOCK:
        cached = _PROBE_CACHE.get(cache_key)
    if cached is not None:
        return dict(cached)

    try:
        res = subprocess.run(
            [
                "ffprobe", "-v", "error",
                "-select_streams", "v:0",
                "-show_entries",
                "stream=color_transfer,color_primaries,color_space,pix_fmt:stream_side_data=side_data_type",
                "-of", "json",
                str(resolved),
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        data = json.loads(res.stdout or "{}")
    except (FileNotFoundError, OSError, subprocess.CalledProcessError, ValueError):
        return default

    streams = data.get("streams") or []
    if not streams or not isinstance(streams[0], dict):
        result = default
    else:
        s0 = streams[0]
        result = {
            "is_hdr": is_hdr_stream(s0),
            "color_transfer": str(s0.get("color_transfer") or ""),
            "color_primaries": str(s0.get("color_primaries") or ""),
            "color_space": str(s0.get("color_space") or ""),
            "pix_fmt": str(s0.get("pix_fmt") or ""),
        }

    with _LOCK:
        _PROBE_CACHE[cache_key] = result
    return dict(result)


def ffmpeg_tonemap_capabilities() -> tuple[bool, bool]:
    """Return `(has_zscale, has_tonemap)` for the active ffmpeg binary (cached)."""
    global _FILTER_CAPS_CACHE
    with _LOCK:
        if _FILTER_CAPS_CACHE is not None:
            return _FILTER_CAPS_CACHE

    has_zscale = False
    has_tonemap = False
    try:
        res = subprocess.run(
            ["ffmpeg", "-hide_banner", "-filters"],
            check=False,
            capture_output=True,
            text=True,
        )
        text = res.stdout or ""
        for line in text.splitlines():
            parts = line.split()
            if len(parts) >= 2:
                if parts[1] == "zscale":
                    has_zscale = True
                elif parts[1] == "tonemap":
                    has_tonemap = True
    except (FileNotFoundError, OSError):
        pass

    with _LOCK:
        _FILTER_CAPS_CACHE = (has_zscale, has_tonemap)
    return (has_zscale, has_tonemap)


def clear_caches() -> None:
    """Reset in-process probe and capability caches (mainly for tests)."""
    global _FILTER_CAPS_CACHE, _WARNED_NO_TONEMAP
    with _LOCK:
        _PROBE_CACHE.clear()
        _FILTER_CAPS_CACHE = None
        _WARNED_NO_TONEMAP = False


def build_tonemap_chain(
    *,
    algorithm: str = "hable",
    has_zscale: bool = True,
    has_tonemap: bool = True,
    color_transfer: str = "",
) -> str | None:
    """Build the ffmpeg HDR→SDR filter fragment for the given filter capabilities."""
    alg = algorithm if algorithm in _SUPPORTED_ALGORITHMS else "hable"
    if has_zscale and has_tonemap:
        # When an HDR clip omits VUI transfer metadata (e.g. 10-bit bt2020nc),
        # supply HLG as default input transfer so zscale doesn't abort.
        tin = "" if color_transfer.strip().lower() in HDR_TRANSFERS else ":tin=arib-std-b67:pin=bt2020"
        return (
            f"zscale=t=linear:npl=100{tin},format=gbrpf32le,zscale=p=bt709,"
            f"tonemap=tonemap={alg}:desat=0,"
            f"zscale=t=bt709:m=bt709:r=tv,format=yuv420p,"
            f"setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709"
        )
    if has_tonemap:
        return (
            f"format=gbrpf32le,tonemap=tonemap={alg}:desat=0,format=yuv420p,"
            f"setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709"
        )
    return None


def hdr_tonemap_filter(
    path: Path,
    *,
    enabled: bool = True,
    algorithm: str = "hable",
) -> str | None:
    """Return an HDR→SDR tone-mapping filter string for `path`, or None for SDR."""
    global _WARNED_NO_TONEMAP
    if not enabled:
        return None
    meta = probe_hdr_metadata(path)
    if not meta.get("is_hdr"):
        return None
    has_zscale, has_tonemap = ffmpeg_tonemap_capabilities()
    chain = build_tonemap_chain(
        algorithm=algorithm,
        has_zscale=has_zscale,
        has_tonemap=has_tonemap,
        color_transfer=str(meta.get("color_transfer") or ""),
    )
    if chain is None and not _WARNED_NO_TONEMAP:
        _WARNED_NO_TONEMAP = True
        log("  ! HDR clip detected but ffmpeg lacks zscale/tonemap — skipping tone-mapping")
    return chain
