"""Tests for v0.5.0 Cinematic Visual Polish + Camera & Telemetry Intelligence pack.

Covers:
  - DJI `.SRT` drone telemetry parsing (modern & legacy formats, 3D speed, glitch clamping)
  - Face-prominence scoring (close-up centered vs distant edge face, legacy fallback)
  - Blurred vertical backdrop vs black pillarbox (`portrait_backdrop_filter`)
  - 2-pass `vidstab` stabilization with graceful `deshake` fallback
  - Per-theme finishing polish (`theme_polish_filters`, suppressed in preview / `--no-polish`)
  - Section-boundary `fadeblack` dip-to-black transitions
  - Auto trip title cards (`auto_trip_titles`, folder cleanup, EXIF date range, PIL subtitle/lower-third)
  - GoPro/DJI telemetry HUD pill rendering (`format_telemetry_label`, `render_telemetry_hud_png`)
  - Real ffmpeg integration: portrait blur + nostalgic polish + telemetry HUD + audio-peak spotlight
  - Multi-aspect export (`run_multi_aspect`: 16:9 + 9:16 from one scored plan)
  - CLI parsing, `effective_config.resolve`, and Select GUI `fadeblack` / render overrides
"""
from __future__ import annotations

import json
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

from aftermovie.analyze.faces import face_prominence
from aftermovie.cli import _cli_overrides_from, build_parser
from aftermovie.effective_config import resolve
from aftermovie.pipeline_runner import AutoOpts, run_multi_aspect
from aftermovie.render.encoder import X264_PREVIEW
from aftermovie.render.pipeline import _prerender_clip
from aftermovie.render.polish import portrait_backdrop_filter, theme_polish_filters
from aftermovie.render.stabilize import build_stabilize_filter
from aftermovie.render.telemetry_hud import format_telemetry_label, render_telemetry_hud_png
from aftermovie.render.titles import (
    _clean_folder_title,
    auto_trip_titles,
    format_date_range_subtitle,
    render_title_png,
    resolve_title_times,
)
from aftermovie.render.transitions import build_xfade_graph, decide_transitions
from aftermovie.score import components as sc
from aftermovie.score.scorer import score_window
from aftermovie.select.service import ALLOWED_RENDER_OVERRIDES, SelectionService
from aftermovie.telemetry.dji_srt import find_dji_srt, parse_dji_srt

FIXTURES = Path(__file__).parent / "fixtures"


# ---------------------------------------------------------------------------
# 1. DJI .SRT drone telemetry
# ---------------------------------------------------------------------------

def test_dji_srt_modern_format_computes_speed(tmp_path: Path) -> None:
    srt = tmp_path / "DJI_0042.SRT"
    # Move ~0.0001 deg north (~11.1 m) per second -> ~11.1 m/s
    srt.write_text(
        "1\n"
        "00:00:00,000 --> 00:00:01,000\n"
        "<font size=\"28\">SrtCnt : 1, DiffTime : 33ms\n"
        "2026-07-12 10:00:00.000\n"
        "[iso : 100] [latitude: 46.500000] [longitude: 11.350000] [rel_alt: 20.000 abs_alt: 1200.000]</font>\n\n"
        "2\n"
        "00:00:01,000 --> 00:00:02,000\n"
        "[latitude: 46.500100] [longitude: 11.350000] [rel_alt: 22.000 abs_alt: 1202.000]\n\n"
        "3\n"
        "00:00:02,000 --> 00:00:03,000\n"
        "[latitude: 46.500200] [longitude: 11.350000] [rel_alt: 24.000 abs_alt: 1204.000]\n\n"
    )
    video = tmp_path / "DJI_0042.MP4"
    video.write_bytes(b"")

    found = find_dji_srt(video)
    assert found == srt

    telem = parse_dji_srt(srt)
    assert telem is not None
    speeds = telem["gps_speed"]
    alts = telem["altitude"]
    assert len(speeds) >= 2
    assert 9.0 <= max(speeds) <= 14.0
    assert max(alts) == pytest.approx(24.0)


def test_dji_srt_legacy_format_and_glitch_clamp(tmp_path: Path) -> None:
    srt = tmp_path / "DJI_0001.srt"
    srt.write_text(
        "1\n"
        "00:00:00,000 --> 00:00:01,000\n"
        "HOME(11.3500,46.5000) 2026.07.12 10:00:00\n"
        "GPS (11.3500, 46.5000, 15) BAROMETER:50.0\n\n"
        "2\n"
        "00:00:01,000 --> 00:00:02,000\n"
        "GPS (11.3501, 46.5000, 15) BAROMETER:50.0\n\n"
        "3\n"
        "00:00:02,000 --> 00:00:03,000\n"
        "GPS (12.5000, 48.0000, 15) BAROMETER:50.0\n\n"  # huge GPS jump glitch > 60 m/s
    )
    telem = parse_dji_srt(srt)
    assert telem is not None
    assert max(telem["gps_speed"]) <= 60.0
    assert any(s > 5.0 for s in telem["gps_speed"])


# ---------------------------------------------------------------------------
# 2. Face-prominence scoring
# ---------------------------------------------------------------------------

def test_face_prominence_scales_closeup_over_distant() -> None:
    closeup = {"x": 0.30, "y": 0.20, "w": 0.40, "h": 0.45}  # centered, large
    distant = {"x": 0.02, "y": 0.02, "w": 0.06, "h": 0.08}  # corner, tiny
    legacy_px = {"x": 10, "y": 10, "w": 80, "h": 80}         # unnormalized pixels

    p_close = face_prominence(closeup)
    p_dist = face_prominence(distant)
    p_legacy = face_prominence(legacy_px)

    assert p_close is not None and p_dist is not None
    assert p_close > 0.75
    assert p_dist < 0.25
    assert p_legacy is None

    clip_close = {
        "duration_s": 5.0,
        "motion_energy": [0.2] * 5,
        "audio_energy": [0.1] * 5,
        "face_bboxes": [None, {**closeup, "prominence": p_close}, None, None, None],
    }
    clip_dist = {
        "duration_s": 5.0,
        "motion_energy": [0.2] * 5,
        "audio_energy": [0.1] * 5,
        "face_bboxes": [None, {**distant, "prominence": p_dist}, None, None, None],
    }
    s_close, r_close, c_close = score_window(clip_close, 0, 2)
    s_dist, r_dist, c_dist = score_window(clip_dist, 0, 2)

    assert c_close[sc.FACE.name] > c_dist[sc.FACE.name] + 0.5
    assert "face_closeup" in r_close
    assert "face_closeup" not in r_dist
    assert s_close > s_dist


# ---------------------------------------------------------------------------
# 3. Polish, portrait backdrop, stabilization & section dip-to-black
# ---------------------------------------------------------------------------

def test_portrait_backdrop_and_theme_polish() -> None:
    blur_f = portrait_backdrop_filter(1920, 1080, mode="blur")
    assert "split=2[pbg][pfg]" in blur_f
    assert "gblur=sigma=24" in blur_f
    assert "overlay=(W-w)/2:(H-h)/2" in blur_f

    black_f = portrait_backdrop_filter(1920, 1080, mode="black")
    assert "pad=1920:1080" in black_f
    assert "gblur" not in black_f

    assert theme_polish_filters("cinematic") == ["vignette=PI/6"]
    assert theme_polish_filters("nostalgic") == ["vignette=PI/5", "noise=alls=4:allf=t+u"]
    assert theme_polish_filters("punchy") == ["vignette=PI/7"]
    assert theme_polish_filters("chill") == []
    assert theme_polish_filters("nostalgic", is_preview=True) == []
    assert theme_polish_filters("nostalgic", enabled=False) == []


def test_build_stabilize_filter_falls_back_to_deshake(tmp_path: Path) -> None:
    dummy = tmp_path / "clip.mp4"
    dummy.write_bytes(b"")
    with patch("aftermovie.render.stabilize.ffmpeg_has_vidstab", return_value=False):
        flt = build_stabilize_filter(
            dummy, start_s=0.0, duration_s=2.0, work_dir=tmp_path, tag="clip_0",
        )
    assert flt == "deshake"


def test_section_boundary_fadeblack_in_soft_transitions_and_xfade_graph() -> None:
    entries = [
        {"beat_time_s": 0.0, "reasons": [], "out_duration_s": 2.0, "is_still": False},
        {"beat_time_s": 2.0, "reasons": [], "out_duration_s": 2.0, "is_still": False},
        {"beat_time_s": 4.0, "reasons": [], "out_duration_s": 2.0, "is_still": False},
        {"beat_time_s": 6.0, "reasons": [], "out_duration_s": 2.0, "is_still": False},
    ]
    song_meta = {
        "bpm": 120.0,
        "sections": [
            {"kind": "intro", "start_s": 0.0, "end_s": 2.0},
            {"kind": "drop", "start_s": 2.0, "end_s": 6.0},
            {"kind": "outro", "start_s": 6.0, "end_s": 8.0},
        ],
    }
    decide_transitions(entries, mode="soft", song_meta=song_meta)
    assert entries[0]["transition_in"]["kind"] == "cut"
    assert entries[1]["transition_in"]["kind"] == "fadeblack"   # intro -> drop boundary
    assert entries[2]["transition_in"]["kind"] == "crossfade"   # drop -> drop stays smooth crossfade
    assert entries[3]["transition_in"]["kind"] == "fadeblack"   # drop -> outro boundary

    fg, v_out = build_xfade_graph(
        n_inputs=4,
        durations=[2.0, 2.0, 2.0, 2.0],
        entries=entries,
    )
    assert "transition=fadeblack:" in fg
    assert "transition=fade:" in fg
    assert v_out


# ---------------------------------------------------------------------------
# 4. Auto trip titles & telemetry HUD
# ---------------------------------------------------------------------------

def test_auto_trip_titles_folder_cleanup_and_date_ranges(tmp_path: Path) -> None:
    assert _clean_folder_title("2026-07-12_Iceland_Trip") == "Iceland Trip"
    assert _clean_folder_title("dolomites-2026") == "Dolomites 2026"

    t1 = datetime(2026, 7, 12, 9, 0, tzinfo=timezone.utc).timestamp()
    t2 = datetime(2026, 7, 15, 18, 0, tzinfo=timezone.utc).timestamp()
    t3 = datetime(2026, 8, 2, 12, 0, tzinfo=timezone.utc).timestamp()
    t4 = datetime(2027, 1, 3, 12, 0, tzinfo=timezone.utc).timestamp()

    assert format_date_range_subtitle([t1]) == "JUL 12, 2026"
    assert format_date_range_subtitle([t1, t2]) == "JUL 12–15, 2026"
    assert format_date_range_subtitle([t1, t3]) == "JUL 12 – AUG 2, 2026"
    assert format_date_range_subtitle([t1, t4]) == "JUL 12, 2026 – JAN 3, 2027"

    clips_dir = tmp_path / "2026-07-12_Dolomites_Bike"
    clips_dir.mkdir()
    catalog = {
        "clips": [
            {"captured_at": t1},
            {"captured_at": t2},
        ]
    }
    cards = auto_trip_titles(catalog, clips_dir)
    assert len(cards) == 1
    assert cards[0]["text"] == "Dolomites Bike"
    assert cards[0]["subtitle"] == "JUL 12–15, 2026"

    resolved = resolve_title_times(cards, total_duration_s=30.0)
    assert resolved[0]["subtitle"] == "JUL 12–15, 2026"
    assert resolved[0]["layout"] in ("center", "lower_third")

    out_png = tmp_path / "title.png"
    render_title_png(
        cards[0]["text"], "cinematic", 640, 360, out_png,
        subtitle=cards[0]["subtitle"], layout="lower_third",
    )
    assert out_png.is_file() and out_png.stat().st_size > 200


def test_telemetry_hud_formatting_and_png(tmp_path: Path) -> None:
    # Calm clip -> no HUD
    assert format_telemetry_label({"peak_speed_mps": 1.0, "peak_accl_mps2": 9.8}) is None

    # Action peak in km/h + G-force
    entry = {"peak_speed_mps": 12.5, "peak_accl_mps2": 21.58}
    label_kmh = format_telemetry_label(entry, unit="kmh")
    assert label_kmh == "45 KM/H  ·  2.2 G"

    label_mph = format_telemetry_label(entry, unit="mph")
    assert label_mph == "28 MPH  ·  2.2 G"

    out_png = tmp_path / "hud.png"
    rendered = render_telemetry_hud_png(entry, 640, 360, out_png, unit="kmh")
    assert rendered == out_png
    assert out_png.is_file() and out_png.stat().st_size > 200


# ---------------------------------------------------------------------------
# 5. Real ffmpeg integration: blurred portrait + HUD + polish + audio peak
# ---------------------------------------------------------------------------

def _make_video(path: Path, width: int, height: int, dur: float = 2.0, color: str = "blue") -> None:
    cmd = [
        "ffmpeg", "-y", "-v", "error",
        "-f", "lavfi", "-i", f"color=c={color}:s={width}x{height}:d={dur}:r=24",
        "-f", "lavfi", "-i", f"sine=frequency=440:duration={dur}:sample_rate=48000",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest",
        str(path),
    ]
    subprocess.run(cmd, check=True)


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
def test_prerender_portrait_blur_hud_polish_and_audio_peak_real_ffmpeg(tmp_path: Path) -> None:
    src = tmp_path / "vertical.mp4"
    _make_video(src, 180, 320, dur=2.0, color="royalblue")

    out_clip = tmp_path / "cut_000.mp4"
    entry = {
        "source": str(src),
        "start_s": 0.0,
        "end_s": 1.5,
        "out_duration_s": 1.5,
        "source_width": 180,
        "source_height": 320,
        "reasons": ["audio_peak", "gps_speed"],
        "peak_speed_mps": 14.0,
        "peak_accl_mps2": 20.0,
        "audio_interest": 0.9,
    }
    _prerender_clip(
        entry=entry,
        out_clip=out_clip,
        aspect="16:9",
        target_res="320x180",
        target_fps=24,
        lut=None,
        keep_audio=True,
        encoder=X264_PREVIEW,
        enable_reframe=False,
        portrait_bg="blur",
        theme="nostalgic",
        enable_polish=True,
        is_preview=False,
        telemetry_hud=True,
        telemetry_unit="kmh",
    )
    assert out_clip.is_file() and out_clip.stat().st_size > 1000
    assert _probe_dims(out_clip) == (320, 180)
    # Temporary HUD PNG must be cleaned up
    assert not (tmp_path / "cut_000_hud.png").exists()


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
def test_run_multi_aspect_exports_16x9_and_9x16(tmp_path: Path) -> None:
    clips_dir = tmp_path / "Trip_Clips"
    clips_dir.mkdir()
    for name in ("clip_a.mp4", "clip_b.mp4", "clip_c.mp4"):
        shutil.copy2(FIXTURES / name, clips_dir / name)

    song = FIXTURES / "tone.wav"
    base_out = tmp_path / "trip.mp4"
    opts = AutoOpts(
        max_length=4.0,
        fps=24,
        res="320x180",
        transitions="cut",
        audio_mix="music_only",
        no_speed_ramp=True,
        no_reframe=True,
        no_stills=True,
        burst_window_s=0.0,
        visual_dup_threshold=0,
        preview=True,
        reveal=False,
        theme_resolved=True,
    )
    outputs = run_multi_aspect(clips_dir, song, base_out, opts, ["16:9", "9:16"])
    assert len(outputs) == 2
    assert outputs[0].name == "trip-16x9.mp4"
    assert outputs[1].name == "trip-9x16.mp4"
    assert outputs[0].is_file() and outputs[1].is_file()
    w0, h0 = _probe_dims(outputs[0])
    w1, h1 = _probe_dims(outputs[1])
    assert w0 > h0  # landscape 16:9
    assert h1 > w1  # portrait 9:16


# ---------------------------------------------------------------------------
# 6. CLI, effective_config & Select GUI contracts
# ---------------------------------------------------------------------------

def test_cli_and_effective_config_v05_flags() -> None:
    parser = build_parser()
    args = parser.parse_args([
        "auto",
        "--clips", "/tmp/c",
        "--song", "/tmp/s.mp3",
        "--portrait-bg", "black",
        "--no-polish",
        "--telemetry-hud",
        "--telemetry-unit", "mph",
        "--titles", "auto",
        "--aspects", "16:9,9:16",
    ])
    overrides = _cli_overrides_from(args)
    cfg = resolve(cli_overrides=overrides, theme="cinematic")
    assert cfg.portrait_bg == "black"
    assert cfg.no_polish is True
    assert cfg.telemetry_hud is True
    assert cfg.telemetry_unit == "mph"
    assert args.titles == "auto"
    assert args.aspects == "16:9,9:16"


def test_select_service_allows_v05_overrides_and_fadeblack(tmp_path: Path) -> None:
    for key in ("portrait_bg", "no_polish", "telemetry_hud", "telemetry_unit"):
        assert key in ALLOWED_RENDER_OVERRIDES

    svc = SelectionService(tmp_path)
    svc._active_plan = {
        "entries": [
            {"source": str(tmp_path / "a.mp4"), "out_duration_s": 1.5, "beat_time_s": 0.0},
            {"source": str(tmp_path / "b.mp4"), "out_duration_s": 1.5, "beat_time_s": 1.5},
        ],
        "target_length_s": 3.0,
    }
    updated = svc.edit_plan([{"op": "set_transition", "index": 1, "kind": "fadeblack", "duration_s": 0.45}])
    assert updated["entries"][1]["transition_in"] == {"kind": "fadeblack", "duration_s": 0.45}
