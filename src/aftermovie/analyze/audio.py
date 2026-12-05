"""Per-second audio RMS via ffmpeg astats."""
from __future__ import annotations

import re
from pathlib import Path

from aftermovie.ffmpeg_cmd import run


def _rms_per_second(path: Path, duration: float, prefilter: str = "") -> list[float]:
    """Per-second normalized RMS [0,1] of `path`, optionally bandpass-filtered.

    `prefilter` is an ffmpeg audio filter chain inserted before astats — e.g.
    `highpass=f=200,lowpass=f=3000` to isolate the voice band.
    """
    af = (prefilter + "," if prefilter else "") + \
        "astats=metadata=1:reset=1," \
        "ametadata=print:key=lavfi.astats.Overall.RMS_level:file=-"
    cmd = [
        "ffmpeg", "-v", "error", "-i", str(path),
        "-vn",
        "-af", af,
        "-f", "null", "-",
    ]
    try:
        res = run(cmd, capture=True, check=False)
        text = res.stdout + res.stderr
    except Exception:
        return [0.0] * max(1, int(duration))
    # Match numeric dB levels AND digital silence (`-inf` / `-infinity`).
    # Dropping `-inf` frames would compress the timeline and shift later loud
    # events earlier in the clip.
    pattern = re.compile(r"RMS_level=(-?[\d.]+|-inf(?:inity)?)", re.IGNORECASE)
    normed: list[float] = []
    for m in pattern.finditer(text):
        raw = m.group(1).lower()
        if raw.startswith("-inf"):
            normed.append(0.0)
        else:
            lvl = float(raw)
            normed.append(max(0.0, min(1.0, (lvl + 60.0) / 54.0)))
    n_sec = max(1, int(duration))
    if not normed:
        return [0.0] * n_sec
    out: list[float] = []
    step = len(normed) / n_sec
    for i in range(n_sec):
        lo = int(i * step)
        hi = max(lo + 1, int((i + 1) * step))
        chunk = normed[lo:hi]
        out.append(sum(chunk) / len(chunk) if chunk else 0.0)
    return out


def measure_audio_energy(path: Path, duration: float) -> list[float]:
    """Per-second broadband RMS (full spectrum)."""
    return _rms_per_second(path, duration)


def measure_voice_energy(path: Path, duration: float) -> list[float]:
    """Per-second RMS limited to the 200–3000 Hz voice band.

    Wind / motor rumble lives below 200 Hz; cymbal hiss above 3000 Hz. The
    in-band energy approximates speech, laughter and sharp impacts — the
    sounds we usually want to surface over the music.
    """
    return _rms_per_second(path, duration, prefilter="highpass=f=200,lowpass=f=3000")
