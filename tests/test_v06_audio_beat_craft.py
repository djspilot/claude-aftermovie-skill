"""Tests for v0.6.0 Audio & Beat-Sync Craft pack.

Covers:
  - Outdoor wind-rumble cleanup (`WIND_CLEANUP_FILTER`, `clean_audio=True|False`)
  - 2-pass linear `loudnorm` parsing, filter builder, and real ffmpeg measurement + mux
  - Leading silence detection (`detect_leading_silence_s`), `choose_song_start`,
    and downbeat phrase-aligned ending snap (`snap_length_to_phrase`)
  - Drop-hit micro zoom-punch (`mark_drop_punches`, `drop_punch_filter`, real ffmpeg prerender)
  - CLI, `effective_config.resolve`, and Select GUI render override contracts
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from aftermovie.cli import _cli_overrides_from, build_parser
from aftermovie.effective_config import resolve
from aftermovie.render.audio_mix import (
    WIND_CLEANUP_FILTER,
    build_loudnorm_filter,
    filtergraph,
    measure_loudnorm,
    parse_loudnorm_stats,
)
from aftermovie.render.encoder import X264_PREVIEW
from aftermovie.render.pipeline import _final_mux, _prerender_clip
from aftermovie.render.polish import drop_punch_filter
from aftermovie.score.scorer import mark_drop_punches
from aftermovie.score.song import (
    choose_song_start,
    detect_leading_silence_s,
    snap_length_to_phrase,
)
from aftermovie.select.service import ALLOWED_RENDER_OVERRIDES


# ---------------------------------------------------------------------------
# 1. Wind-rumble cleanup & 2-pass loudnorm helpers
# ---------------------------------------------------------------------------

def test_wind_cleanup_applied_to_clip_audio_modes() -> None:
    fg_ducked = filtergraph("ducked", -9.0, clean_audio=True)
    assert WIND_CLEANUP_FILTER in fg_ducked
    # Cleanup sits before asplit so both audible mix and sidechain key benefit.
    assert fg_ducked.index(WIND_CLEANUP_FILTER) < fg_ducked.index("asplit=2")

    fg_ducked_raw = filtergraph("ducked", -9.0, clean_audio=False)
    assert WIND_CLEANUP_FILTER not in fg_ducked_raw

    fg_clip = filtergraph("clip_only", -9.0, clean_audio=True)
    assert WIND_CLEANUP_FILTER in fg_clip

    fg_music = filtergraph("music_only", -9.0, clean_audio=True)
    assert WIND_CLEANUP_FILTER not in fg_music


def test_parse_loudnorm_stats_and_filter_builder() -> None:
    sample_stderr = (
        "[Parsed_loudnorm_1 @ 0x1234]\n"
        "{\n"
        '  "input_i" : "-18.42",\n'
        '  "input_tp" : "-3.15",\n'
        '  "input_lra" : "6.80",\n'
        '  "input_thresh" : "-28.90",\n'
        '  "target_offset" : "0.35"\n'
        "}\n"
    )
    stats = parse_loudnorm_stats(sample_stderr)
    assert stats is not None
    assert stats["input_i"] == "-18.42"
    assert stats["input_tp"] == "-3.15"

    flt = build_loudnorm_filter(stats)
    assert "loudnorm=I=-14:TP=-1.5:LRA=11" in flt
    assert "measured_I=-18.42" in flt
    assert "linear=true" in flt
    assert flt.endswith("aresample=48000")

    # Fallback when stats is None
    fallback = build_loudnorm_filter(None)
    assert fallback == "loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000"

    # Rejects -inf silence or near-silence readings
    silent_stderr = (
        '{"input_i":"-inf","input_tp":"-inf","input_lra":"0.00",'
        '"input_thresh":"-inf","target_offset":"inf"}'
    )
    assert parse_loudnorm_stats(silent_stderr) is None
    too_quiet_stderr = (
        '{"input_i":"-72.00","input_tp":"-60.00","input_lra":"0.50",'
        '"input_thresh":"-80.00","target_offset":"1.00"}'
    )
    assert parse_loudnorm_stats(too_quiet_stderr) is None


# ---------------------------------------------------------------------------
# 2. Silent-intro trim & phrase-aligned ending snap
# ---------------------------------------------------------------------------

def test_detect_leading_silence_and_choose_song_start() -> None:
    # 2.0s of silence followed by full signal across 20s song
    rms_times = [i * 0.25 for i in range(80)]
    rms = [0.001 if t < 2.0 else 0.5 for t in rms_times]
    lead = detect_leading_silence_s(rms, rms_times, duration_s=20.0)
    assert 1.9 <= lead <= 2.0

    song = {
        "duration_s": 60.0,
        "intro_end_s": 0.2,
        "leading_silence_s": lead,
    }
    assert choose_song_start(song, trim_silence=True) == pytest.approx(lead)
    assert choose_song_start(song, trim_silence=False) == pytest.approx(0.2)


def test_snap_length_to_phrase_snaps_mid_song_to_downbeat() -> None:
    song = {
        "duration_s": 120.0,
        "downbeats": [2.0, 4.0, 6.0, 8.0, 10.0, 28.0, 30.8, 34.0, 60.0],
        "beats": [float(i) for i in range(120)],
    }
    # Target 30.0s from 0.0 -> nearest downbeat is 30.8s (+0.8s within ±2.0s)
    assert snap_length_to_phrase(song, 30.0, song_start_s=0.0) == pytest.approx(30.8)

    # Full-song edit near natural end -> unchanged
    assert snap_length_to_phrase(song, 119.5, song_start_s=0.0) == pytest.approx(119.5)

    # No downbeat within ±2.0s -> unchanged
    assert snap_length_to_phrase(song, 45.0, song_start_s=0.0) == pytest.approx(45.0)


# ---------------------------------------------------------------------------
# 3. Drop-hit micro zoom-punch
# ---------------------------------------------------------------------------

def test_mark_drop_punches_and_filter() -> None:
    entries = [
        {"beat_time_s": 0.0, "is_still": False},   # idx 0 never punched
        {"beat_time_s": 10.0, "is_still": False},  # drop start -> punch!
        {"beat_time_s": 11.5, "is_still": False},  # too close (<3.5s) -> skip
        {"beat_time_s": 14.0, "is_still": True},   # still -> skip
        {"beat_time_s": 16.0, "is_still": False},  # drop downbeat & spaced -> punch!
        {"beat_time_s": 25.0, "is_still": False},  # verse -> skip
    ]
    song_meta = {
        "sections": [
            {"kind": "intro", "start_s": 0.0, "end_s": 10.0},
            {"kind": "drop", "start_s": 10.0, "end_s": 20.0},
            {"kind": "verse", "start_s": 20.0, "end_s": 30.0},
        ],
        "downbeats": [10.0, 12.0, 14.0, 16.0, 18.0, 25.0],
        "onset_peaks": [10.0],
    }
    assert mark_drop_punches(entries, song_meta, enabled=False) == 0
    assert not any(e.get("drop_punch") for e in entries)

    count = mark_drop_punches(entries, song_meta, enabled=True)
    assert count == 2
    assert not entries[0].get("drop_punch")
    assert entries[1].get("drop_punch") is True
    assert not entries[2].get("drop_punch")
    assert not entries[3].get("drop_punch")
    assert entries[4].get("drop_punch") is True
    assert not entries[5].get("drop_punch")

    flt = drop_punch_filter(1920, 1080)
    assert "eval=frame" in flt
    assert "crop=1920:1080" in flt
    assert "setpts=PTS-STARTPTS" in flt


# ---------------------------------------------------------------------------
# 4. Real ffmpeg integration tests: drop-punch prerender & 2-pass loudnorm mux
# ---------------------------------------------------------------------------

def _make_media(video_path: Path, song_path: Path) -> None:
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", "testsrc2=s=320x180:d=2.0:r=24",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=2.0:sample_rate=48000",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest",
            str(video_path),
        ],
        check=True,
    )
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", "sine=frequency=220:duration=2.5:sample_rate=48000",
            str(song_path),
        ],
        check=True,
    )


def _probe_dims(path: Path) -> tuple[int, int]:
    out = subprocess.check_output(
        [
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=width,height", "-of", "json", str(path),
        ],
        text=True,
    )
    s = json.loads(out)["streams"][0]
    return int(s["width"]), int(s["height"])


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
def test_drop_punch_and_two_pass_loudnorm_real_ffmpeg(tmp_path: Path) -> None:
    src = tmp_path / "src.mp4"
    song = tmp_path / "song.wav"
    _make_media(src, song)

    # 1) Prerender with drop_punch=True
    cut = tmp_path / "cut.mp4"
    entry = {
        "source": str(src),
        "start_s": 0.0,
        "end_s": 1.5,
        "out_duration_s": 1.5,
        "source_width": 320,
        "source_height": 180,
        "drop_punch": True,
        "audio_interest": 0.8,
    }
    _prerender_clip(
        entry=entry,
        out_clip=cut,
        aspect="16:9",
        target_res="320x180",
        target_fps=24,
        lut=None,
        keep_audio=True,
        encoder=X264_PREVIEW,
        enable_reframe=False,
        is_preview=False,
    )
    assert cut.is_file() and cut.stat().st_size > 1000
    assert _probe_dims(cut) == (320, 180)

    # 2) Pass-1 loudnorm measurement returns finite stats on real audio
    base_fc = filtergraph("ducked", -9.0, clean_audio=True)
    stats = measure_loudnorm(cut, ["-i", str(song)], base_fc, duration_s=1.5)
    assert stats is not None
    assert -50.0 < float(stats["input_i"]) < 0.0

    # 3) Full _final_mux with 2-pass linear loudnorm + wind cleanup succeeds
    out_mp4 = tmp_path / "mastered.mp4"
    plan = {"song": str(song), "music_db": -9.0, "song_start_s": 0.0}
    _final_mux(
        cut, plan, out_mp4,
        audio_mix="ducked", keep_audio=True, target_fps=24,
        is_preview=False, clean_audio=True, two_pass_loudnorm=True,
    )
    assert out_mp4.is_file() and out_mp4.stat().st_size > 1000


# ---------------------------------------------------------------------------
# 5. CLI, effective_config & Select GUI contracts
# ---------------------------------------------------------------------------

def test_cli_effective_config_and_select_overrides_v06() -> None:
    parser = build_parser()
    args = parser.parse_args([
        "auto",
        "--clips", "/tmp/c",
        "--song", "/tmp/s.mp3",
        "--no-clean-audio",
        "--no-loudnorm-two-pass",
        "--no-trim-silence",
        "--no-phrase-snap",
        "--drop-punch",
    ])
    cfg = resolve(cli_overrides=_cli_overrides_from(args), theme="cinematic")
    assert cfg.no_clean_audio is True
    assert cfg.no_loudnorm_two_pass is True
    assert cfg.no_trim_silence is True
    assert cfg.no_phrase_snap is True
    assert cfg.drop_punch is True

    args_off = parser.parse_args([
        "auto", "--clips", "/tmp/c", "--song", "/tmp/s.mp3", "--no-drop-punch",
    ])
    cfg_off = resolve(cli_overrides=_cli_overrides_from(args_off), theme="punchy")
    assert cfg_off.drop_punch is False

    for key in (
        "no_clean_audio",
        "no_loudnorm_two_pass",
        "no_trim_silence",
        "no_phrase_snap",
        "drop_punch",
    ):
        assert key in ALLOWED_RENDER_OVERRIDES
