"""DJI Drone / Osmo `.SRT` telemetry sidecar parser.

DJI drones (Mavic, Mini, Air, Avata, Phantom) and Osmo Action cameras write
sibling `.SRT` files next to `.MP4`/`.MOV` clips containing per-frame GPS
coordinates and altitude, e.g.:

    [latitude: 64.146582] [longitude: -21.942635] [rel_alt: 42.300 abs_alt: 65.100]

Or legacy DJI format:

    GPS (-21.9426, 64.1466, 42)

We parse timestamps + coordinates, compute per-second 3D speed in m/s via
Haversine horizontal distance + altitude delta (filtering GPS glitch spikes),
and return `{"gps_speed": [...], "altitude": [...]}` so drone footage gets the
same `gps_speed` peak scoring and optional telemetry HUD badges as GoPro GPMF.
"""
from __future__ import annotations

import math
import re
from pathlib import Path

_TIME_RE = re.compile(
    r"(\d{2}):(\d{2}):(\d{2})[,.](\d{3})\s*-->\s*(\d{2}):(\d{2}):(\d{2})[,.](\d{3})"
)
_LAT_RE = re.compile(r"\[latitude\s*:\s*([+-]?\d+(?:\.\d+)?)\]", re.IGNORECASE)
_LON_RE = re.compile(r"\[longitude\s*:\s*([+-]?\d+(?:\.\d+)?)\]", re.IGNORECASE)
_REL_ALT_RE = re.compile(r"rel_alt\s*:\s*([+-]?\d+(?:\.\d+)?)", re.IGNORECASE)
_ABS_ALT_RE = re.compile(r"abs_alt\s*:\s*([+-]?\d+(?:\.\d+)?)", re.IGNORECASE)
_LEGACY_GPS_RE = re.compile(
    r"GPS\s*\(\s*([+-]?\d+(?:\.\d+)?)\s*,\s*([+-]?\d+(?:\.\d+)?)\s*(?:,\s*([+-]?\d+(?:\.\d+)?))?\s*\)",
    re.IGNORECASE,
)

_EARTH_RADIUS_M = 6_371_000.0
_MAX_PLAUSIBLE_SPEED_MPS = 60.0  # ~216 km/h cap to ignore GPS teleport glitches


def find_dji_srt(video_path: Path) -> Path | None:
    """Locate a sibling DJI `.SRT`/`.srt` telemetry sidecar next to `video_path`."""
    for ext in (".SRT", ".srt"):
        cand = video_path.with_suffix(ext)
        if cand.is_file():
            return cand
    return None


def _hms_ms_to_s(h: str, m: str, s: str, ms: str) -> float:
    return int(h) * 3600.0 + int(m) * 60.0 + int(s) + int(ms) / 1000.0


def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2.0) ** 2
    return 2.0 * _EARTH_RADIUS_M * math.asin(min(1.0, math.sqrt(a)))


def parse_dji_srt(srt_path: Path, duration_s: float = 0.0) -> dict[str, list[float]]:
    """Parse a DJI `.SRT` telemetry file into per-second `gps_speed` (m/s) & `altitude` (m)."""
    try:
        raw = srt_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {"gps_speed": [], "altitude": []}

    samples: list[tuple[float, float, float, float]] = []  # (t_s, lat, lon, alt)
    for block in re.split(r"\r?\n\r?\n+", raw):
        tm = _TIME_RE.search(block)
        if not tm:
            continue
        t_s = _hms_ms_to_s(tm.group(1), tm.group(2), tm.group(3), tm.group(4))
        lat_m = _LAT_RE.search(block)
        lon_m = _LON_RE.search(block)
        if lat_m and lon_m:
            lat = float(lat_m.group(1))
            lon = float(lon_m.group(1))
            alt_m = _REL_ALT_RE.search(block) or _ABS_ALT_RE.search(block)
            alt = float(alt_m.group(1)) if alt_m else 0.0
        else:
            leg = _LEGACY_GPS_RE.search(block)
            if not leg:
                continue
            # Legacy DJI format is GPS (lon, lat, alt)
            lon = float(leg.group(1))
            lat = float(leg.group(2))
            alt = float(leg.group(3)) if leg.group(3) else 0.0
        if abs(lat) < 1e-6 and abs(lon) < 1e-6:
            continue  # no GPS lock
        samples.append((t_s, lat, lon, alt))

    if len(samples) < 2:
        return {"gps_speed": [], "altitude": []}

    samples.sort(key=lambda item: item[0])
    # Bucket to 1 sample per second (last reading in each second) so frame-rate
    # GPS quantization jitter doesn't inflate speed.
    max_t = max(duration_s, samples[-1][0] + 1.0)
    n_sec = max(1, int(math.ceil(max_t)))
    sec_pos: list[tuple[float, float, float, float] | None] = [None] * n_sec
    for item in samples:
        idx = max(0, min(n_sec - 1, int(item[0])))
        sec_pos[idx] = item

    speeds = [0.0] * n_sec
    alts = [0.0] * n_sec
    prev: tuple[float, float, float, float] | None = None
    for idx, cur in enumerate(sec_pos):
        if cur is None:
            if prev is not None:
                alts[idx] = prev[3]
            continue
        alts[idx] = cur[3]
        if prev is not None:
            dt = cur[0] - prev[0]
            if dt >= 0.2:
                horiz = _haversine_m(prev[1], prev[2], cur[1], cur[2])
                dz = cur[3] - prev[3]
                spd = math.hypot(horiz, dz) / dt
                if 0.0 <= spd <= _MAX_PLAUSIBLE_SPEED_MPS:
                    speeds[idx] = round(spd, 3)
        prev = cur

    return {"gps_speed": speeds, "altitude": alts}
