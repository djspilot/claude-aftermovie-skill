"""Final-mux audio filtergraphs, outdoor wind cleanup & 2-pass linear loudnorm.

Mode meanings:
    music_only — original behavior; drop clip audio, keep music at music_db.
    clip_only  — drop music, keep clip audio normalized.
    ducked     — mix music + clip audio; sidechain-compress music when the
                 clip-audio voice band is loud, so voices remain audible.

Audio craft (v0.6.0):
    - `clean_audio=True` (default): inserts a transparent vocal-preserving
      outdoor wind-rumble cleanup chain (`highpass=f=95:poles=2,lowpass=f=16000`)
      on clip audio before mixing/ducking so GoPro/DJI/iPhone wind thump never
      muddies voices or false-triggers sidechain compression.
    - 2-pass linear `loudnorm`: measures the pre-fade mix loudness (`-14 LUFS`,
      `-1.5 dBTP`, `LRA 11`) in a fast audio-only pass (`-vn`) and applies linear
      gain correction on the final mux so quiet intros/outros never pump.
"""
from __future__ import annotations

import json
import math
import re
import subprocess
from pathlib import Path

LOUDNORM_TARGET_I = -14.0
LOUDNORM_TARGET_TP = -1.5
LOUDNORM_TARGET_LRA = 11.0

# Vocal-safe outdoor wind-rumble & ultrasonic-hiss filter chain for clip audio.
# Cuts 20-95 Hz wind thump while leaving speech fundamentals (100 Hz - 8 kHz) intact.
WIND_CLEANUP_FILTER = "highpass=f=95:poles=2,lowpass=f=16000"

_LOUDNORM_KEYS = (
    "input_i",
    "input_tp",
    "input_lra",
    "input_thresh",
    "target_offset",
)


def filtergraph(
    mode: str,
    music_db: float,
    clip_db: float | None = None,
    *,
    clean_audio: bool = True,
) -> str:
    """Return the -filter_complex string for the final mux step.

    Inputs assumed in the order: [0:a] = concatenated clip audio, [1:a] = music.
    Output label is [a_out].

    `clip_db` adjusts clip-audio gain in `ducked` and `clip_only` modes when
    set to a non-default override (default `-18.0` keeps the tuned 0.7 mix
    weight so existing presets stay balanced; explicit overrides shift gain
    relative to that baseline).
    """
    # Normalize music to 48 kHz stereo float so sidechaincompress / amix never
    # hit sample-rate or channel-layout mismatches against 48 kHz clip audio.
    music_norm = "aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo"
    # Relative gain tweak when caller explicitly changed clip_db from -18 dB.
    clip_gain_db = 0.0 if clip_db is None else (float(clip_db) - (-18.0))
    clip_vol = f",volume={clip_gain_db:+.2f}dB" if abs(clip_gain_db) >= 0.05 else ""
    wind_clean = f",{WIND_CLEANUP_FILTER}" if clean_audio else ""

    if mode == "music_only":
        return f"[1:a]{music_norm},volume={music_db}dB[a_out]"

    if mode == "clip_only":
        return f"[0:a]aresample=48000:async=1000{wind_clean}{clip_vol}[a_out]"

    if mode == "ducked":
        # Smoothed, low-pumping duck:
        #   - optional wind cleanup strips 20-95 Hz outdoor rumble before mix & trigger
        #   - dynaudnorm flattens trigger so brief silences don't pump the music
        #   - longer attack/release so the duck glides instead of slamming
        #   - amix normalize=0 keeps the music_db level deterministic
        #   - final dynaudnorm evens overall loudness across cuts
        return (
            f"[0:a]aresample=48000:async=1000,asetpts=N/SR/TB{wind_clean}{clip_vol}[clip];"
            "[clip]asplit=2[clip_out][clip_key];"
            "[clip_key]highpass=f=200,lowpass=f=3000,"
            "dynaudnorm=f=200:g=15:p=0.7,"
            "acompressor=threshold=-30dB:ratio=4:attack=20:release=400[trigger];"
            f"[1:a]{music_norm},volume={music_db}dB[m];"
            "[m][trigger]sidechaincompress=threshold=-26dB:ratio=3:"
            "attack=60:release=1200:makeup=1[m_ducked];"
            "[m_ducked][clip_out]amix=inputs=2:duration=first:normalize=0:"
            "weights='1 0.7'[a_mix];"
            "[a_mix]dynaudnorm=f=250:g=15:p=0.85[a_out]"
        )

    raise ValueError(f"unknown audio_mix mode: {mode}")


def parse_loudnorm_stats(stderr: str) -> dict[str, str] | None:
    """Extract and validate ffmpeg `loudnorm=...:print_format=json` stats from stderr.

    Returns `None` if no valid JSON block was emitted or any measured field is
    non-finite (e.g. `-inf` on pure-silence clips) so callers fall back cleanly
    to single-pass normalization.
    """
    if not stderr:
        return None
    matches = re.findall(r"\{[^{}]*\"input_i\"[^{}]*\}", stderr, flags=re.DOTALL)
    if not matches:
        return None
    try:
        data = json.loads(matches[-1])
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    out: dict[str, str] = {}
    for k in _LOUDNORM_KEYS:
        raw = data.get(k)
        if raw is None:
            return None
        try:
            val = float(raw)
        except (ValueError, TypeError):
            return None
        if not math.isfinite(val):
            return None
        out[k] = f"{val:.2f}"
    # Guard against absurd near-silence readings (<-65 LUFS) where linear boost
    # would amplify noise floor massively.
    if float(out["input_i"]) < -65.0:
        return None
    return out


def build_loudnorm_filter(
    stats: dict[str, str] | None = None,
    *,
    target_i: float = LOUDNORM_TARGET_I,
    target_tp: float = LOUDNORM_TARGET_TP,
    target_lra: float = LOUDNORM_TARGET_LRA,
) -> str:
    """Build the ffmpeg `loudnorm` + `aresample=48000` chain.

    Uses `linear=true` when pass-1 `stats` are supplied; falls back to standard
    single-pass `loudnorm` otherwise.
    """
    i_str = f"{target_i:g}"
    tp_str = f"{target_tp:g}"
    lra_str = f"{target_lra:g}"
    if stats:
        return (
            f"loudnorm=I={i_str}:TP={tp_str}:LRA={lra_str}"
            f":measured_I={stats['input_i']}"
            f":measured_LRA={stats['input_lra']}"
            f":measured_TP={stats['input_tp']}"
            f":measured_thresh={stats['input_thresh']}"
            f":offset={stats['target_offset']}"
            f":linear=true,aresample=48000"
        )
    return f"loudnorm=I={i_str}:TP={tp_str}:LRA={lra_str},aresample=48000"


def measure_loudnorm(
    intermediate: Path,
    song_inputs: list[str],
    a_filter_pre_norm: str,
    *,
    duration_s: float = 0.0,
    target_i: float = LOUDNORM_TARGET_I,
    target_tp: float = LOUDNORM_TARGET_TP,
    target_lra: float = LOUDNORM_TARGET_LRA,
) -> dict[str, str] | None:
    """Run a fast audio-only pass (`-vn -f null -`) to measure integrated loudness.

    Returns parsed stats dict for 2-pass linear `loudnorm`, or `None` on any
    probe/ffmpeg failure so rendering degrades gracefully to single-pass.
    """
    if not intermediate.is_file():
        return None
    i_str = f"{target_i:g}"
    tp_str = f"{target_tp:g}"
    lra_str = f"{target_lra:g}"
    measure_fc = (
        a_filter_pre_norm.replace("[a_out]", "[a_norm]")
        + f";[a_norm]loudnorm=I={i_str}:TP={tp_str}:LRA={lra_str}:print_format=json[a_m]"
    )
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-v", "info",
        "-i", str(intermediate),
        *song_inputs,
        "-filter_complex", measure_fc,
        "-map", "[a_m]",
        "-vn",
        "-shortest",
    ]
    if duration_s > 0.1:
        cmd += ["-t", f"{duration_s:.3f}"]
    cmd += ["-f", "null", "-"]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    except (FileNotFoundError, OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return parse_loudnorm_stats(proc.stderr)


def needs_clip_audio(mode: str) -> bool:
    """True if the per-cut pre-render must keep clip audio (not -an)."""
    return mode in ("ducked", "clip_only")
