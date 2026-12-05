"""GPMF telemetry — lightweight reader for ACCL, GYRO, GPS5."""
from __future__ import annotations

import os
import struct
import subprocess
import tempfile
from pathlib import Path

from aftermovie.ffmpeg_cmd import ffprobe_json, run


def extract_gpmf_track(path: Path) -> bytes | None:
    """
    Pull the GPMF telemetry track out of a GoPro MP4 using ffmpeg.
    Returns the raw GPMF bytes, or None if the file has no telemetry track.
    """
    try:
        info = ffprobe_json(path)
    except subprocess.CalledProcessError:
        return None
    gpmf_index = None
    for s in info.get("streams", []):
        codec = s.get("codec_tag_string", "").lower()
        if codec in ("gpmd", "meta") and s.get("codec_type") == "data":
            gpmf_index = s["index"]
            break
    if gpmf_index is None:
        return None
    with tempfile.NamedTemporaryFile(suffix=".bin", delete=False) as tmp:
        out_path = tmp.name
    try:
        res = run(
            [
                "ffmpeg", "-y", "-v", "error",
                "-i", str(path),
                "-map", f"0:{gpmf_index}",
                "-c", "copy", "-f", "data",
                out_path,
            ],
            check=False,
        )
        if res.returncode != 0:
            return None
        return Path(out_path).read_bytes()
    finally:
        try:
            os.unlink(out_path)
        except OSError:
            pass


_SCAL_FORMATS: dict[str, tuple[str, int]] = {
    "b": ("b", 1),
    "B": ("B", 1),
    "s": ("h", 2),
    "S": ("H", 2),
    "l": ("i", 4),
    "L": ("I", 4),
    "f": ("f", 4),
    "d": ("d", 8),
}


def _parse_gpmf_range(
    blob: bytes,
    start: int,
    end: int,
    result: dict[str, list[float]],
    inherited_scales: list[float],
) -> None:
    """Recursively walk GPMF KLV atoms in `blob[start:end]`.

    Nested containers (`type_char == '\\x00'`, e.g. DEVC / STRM) recurse into
    their payloads with a fresh per-STRM scale scope so `SCAL` atoms inside one
    stream never leak into sibling streams.
    """
    pos = start
    scales = list(inherited_scales)
    while pos + 8 <= end:
        try:
            key = blob[pos : pos + 4].decode("ascii", errors="replace")
            type_char = chr(blob[pos + 4])
            struct_size = blob[pos + 5]
            repeat = struct.unpack(">H", blob[pos + 6 : pos + 8])[0]
        except (UnicodeDecodeError, struct.error):
            break
        payload_size = struct_size * repeat
        aligned = (payload_size + 3) & ~3
        payload_start = pos + 8
        payload_end = min(end, payload_start + payload_size)
        next_pos = pos + 8 + aligned
        if next_pos <= pos:
            break
        pos = next_pos

        if type_char == "\x00":
            # Nested container (DEVC, STRM, etc.): recurse into child KLVs.
            # Each STRM starts with a clean default scale [1.0].
            child_scales = [1.0] if key == "STRM" else scales
            _parse_gpmf_range(blob, payload_start, payload_end, result, child_scales)
            continue

        payload = blob[payload_start:payload_end]
        if key == "SCAL" and type_char in _SCAL_FORMATS:
            code, elem_bytes = _SCAL_FORMATS[type_char]
            count = len(payload) // elem_bytes
            if count > 0:
                try:
                    vals = struct.unpack(f">{count}{code}", payload[: count * elem_bytes])
                    scales = [float(v) if v != 0 else 1.0 for v in vals]
                except struct.error:
                    pass
            continue

        if key == "ACCL" and type_char == "s":
            try:
                samples = struct.unpack(f">{repeat * (struct_size // 2)}h", payload)
            except struct.error:
                continue
            sx = scales[0] if len(scales) >= 1 else 1.0
            sy = scales[1] if len(scales) >= 2 else sx
            sz = scales[2] if len(scales) >= 3 else sx
            for i in range(0, len(samples) - 2, 3):
                x, y, z = (samples[i] / sx, samples[i + 1] / sy, samples[i + 2] / sz)
                result["accl_mag"].append((x * x + y * y + z * z) ** 0.5)
        elif key == "GYRO" and type_char == "s":
            try:
                samples = struct.unpack(f">{repeat * (struct_size // 2)}h", payload)
            except struct.error:
                continue
            sx = scales[0] if len(scales) >= 1 else 1.0
            sy = scales[1] if len(scales) >= 2 else sx
            sz = scales[2] if len(scales) >= 3 else sx
            for i in range(0, len(samples) - 2, 3):
                x, y, z = (samples[i] / sx, samples[i + 1] / sy, samples[i + 2] / sz)
                result["gyro_mag"].append((x * x + y * y + z * z) ** 0.5)
        elif key == "GPS5" and type_char == "l":
            try:
                ints = struct.unpack(f">{repeat * 5}i", payload)
            except struct.error:
                continue
            s_arr = scales if len(scales) >= 5 else [1.0] * 5
            speed_scale = s_arr[3] if s_arr[3] else 1.0
            for i in range(0, len(ints) - 4, 5):
                result["gps_speed"].append(ints[i + 3] / speed_scale)
        elif key == "GPS9" and struct_size >= 32:
            # GoPro HERO11/12/13 GPS9: 7x int32 (lat, lon, alt, speed2d,
            # speed3d, days, secs) + 2x uint16 (dop, fix) = 32 bytes/sample.
            speed_scale = scales[3] if len(scales) >= 4 and scales[3] else 1.0
            for idx in range(repeat):
                off = idx * struct_size
                if off + 16 > len(payload):
                    break
                try:
                    raw_speed_2d = struct.unpack(">i", payload[off + 12 : off + 16])[0]
                    result["gps_speed"].append(raw_speed_2d / speed_scale)
                except struct.error:
                    break


def parse_gpmf_motion(blob: bytes) -> dict[str, list[float]]:
    """
    Parse a GPMF blob and return motion sample summaries.

    GPMF is a nested KLV format: 4-byte FourCC key, 1 byte type, 1 byte
    structure size, 2 bytes repeat count, then payload (32-bit aligned).

    We extract:
      ACCL — 3-axis accelerometer (used for jump detection)
      GYRO — 3-axis gyroscope     (used for spin & stabilization detection)
      GPS5 / GPS9 — GPS 2D speed  (used for speed peaks)
    """
    result: dict[str, list[float]] = {"accl_mag": [], "gyro_mag": [], "gps_speed": []}
    if not blob:
        return result
    _parse_gpmf_range(blob, 0, len(blob), result, [1.0])
    return result
