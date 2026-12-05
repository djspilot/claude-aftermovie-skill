"""Tests for v0.8.0 Cinematic Storytelling & Camera Harmony pack.

Covers:
  1. Hero Spotlight Audio Dip (`music_spotlight_dip_filter`) + Audio J-cuts
     (`mark_audio_storytelling`, `build_jcut_preroll_graph`, real ffmpeg J-cut & dip mux)
  2. Face-aware Ken Burns on stills (`_build_still_filter(..., focus=...)`)
     + Reframe deadzone & 1:1 reframing (`_apply_deadzone`, `crop_x_expr_for_entry`)
  3. Multi-day auto chapter titles (`auto_chapter_titles`) + chapter `fadeblack` breath
  4. Mixed-camera color & contrast harmony (`sat_mult`, `contrast_mult`, combined `eq=...`)
  5. Establishing-shot opener right after hook + anti-whiplash & luma-jump softening
"""
from __future__ import annotations

import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

from aftermovie.analyze.still_filters import _build_still_filter
from aftermovie.render.audio_mix import (
    build_jcut_preroll_graph,
    filtergraph,
    music_spotlight_dip_filter,
)
from aftermovie.render.encoder import X264_PREVIEW
from aftermovie.render.pipeline import (
    _extract_jcut_audio,
    _final_mux,
    _prerender_clip,
    _render_filter_complex,
)
from aftermovie.render.reframe import _apply_deadzone, crop_x_expr_for_entry
from aftermovie.render.titles import auto_chapter_titles
from aftermovie.render.transitions import decide_transitions
from aftermovie.score.scorer import (
    _arrange_human_arc,
    build_plan,
    mark_audio_storytelling,
)
from aftermovie.types import Candidate


def _cand(
    source: str,
    score: float,
    reasons: list[str] | None = None,
    start_s: float = 0.0,
    end_s: float = 2.0,
) -> Candidate:
    return Candidate(
        source=source,
        start_s=start_s,
        end_s=end_s,
        score=score,
        reasons=list(reasons or []),
        components={},
    )


# ---------------------------------------------------------------------------
# 1. Hero spotlight audio dip + Audio J-cuts
# ---------------------------------------------------------------------------

def test_mark_audio_storytelling_and_spotlight_dip_filter() -> None:
    entries = [
        {"beat_time_s": 0.0, "out_duration_s": 2.0, "start_s": 1.0, "score": 3.0,
         "reasons": [], "audio_interest": 0.2},
        {"beat_time_s": 2.0, "out_duration_s": 2.0, "start_s": 1.0, "score": 5.0,
         "reasons": ["audio_peak"], "audio_interest": 0.85},  # spotlight #1 + J-cut
        {"beat_time_s": 5.0, "out_duration_s": 2.0, "start_s": 1.0, "score": 4.5,
         "reasons": ["audio_peak"], "audio_interest": 0.70},  # too close (<12s) for spotlight #2, prev was peak -> no J-cut
        {"beat_time_s": 16.0, "out_duration_s": 2.0, "start_s": 1.0, "score": 4.8,
         "reasons": ["audio_peak"], "audio_interest": 0.75},  # spotlight #2 (spaced >=12s) + J-cut
    ]
    n_spot, n_jc = mark_audio_storytelling(entries)
    assert n_spot == 2
    assert n_jc == 1  # idx 1 gets J-cut; idx 2 skipped because idx 1 was audio_peak; idx 3 skipped because idx 2 was audio_peak!
    assert entries[1].get("audio_spotlight") is True
    assert entries[1].get("j_cut_s") == pytest.approx(0.25)
    assert entries[3].get("audio_spotlight") is True

    dip = music_spotlight_dip_filter(entries)
    assert "volume=" in dip and ":eval=frame" in dip
    assert "between(t," in dip

    fg = filtergraph("ducked", -9.0, spotlight_entries=entries)
    assert dip in fg

    jc_fg = build_jcut_preroll_graph("a_base", [(4, 1.75, 0.25)], out_label="a_out")
    assert "adelay=1750|1750" in jc_fg
    assert "amix=inputs=2:duration=first:normalize=0[a_out]" in jc_fg


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
def test_jcut_and_spotlight_dip_real_ffmpeg(tmp_path: Path) -> None:
    clip1 = tmp_path / "c1.mp4"
    clip2 = tmp_path / "c2.mp4"
    song = tmp_path / "song.wav"
    for p, color, freq in ((clip1, "navy", 330), (clip2, "firebrick", 550)):
        subprocess.run(
            [
                "ffmpeg", "-y", "-v", "error",
                "-f", "lavfi", "-i", f"color=c={color}:s=320x180:d=2.0:r=24",
                "-f", "lavfi", "-i", f"sine=frequency={freq}:duration=2.0:sample_rate=48000",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest",
                str(p),
            ],
            check=True,
        )
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", "sine=frequency=220:duration=3.5:sample_rate=48000",
            str(song),
        ],
        check=True,
    )

    wav = tmp_path / "jcut_1.wav"
    assert _extract_jcut_audio(clip2, 0.25, 0.25, wav) is True
    assert wav.is_file()

    inter = tmp_path / "inter.mp4"
    entries = [
        {"beat_time_s": 0.0, "out_duration_s": 1.5, "transition_in": {"kind": "cut", "duration_s": 0.0}},
        {"beat_time_s": 1.5, "out_duration_s": 1.5, "transition_in": {"kind": "cut", "duration_s": 0.0},
         "j_cut_s": 0.25, "audio_spotlight": True},
    ]
    _render_filter_complex(
        [clip1, clip2], [1.5, 1.5], entries,
        title_pngs=[], title_times=[],
        total_duration_s=3.0, target_fps=24, keep_audio=True,
        encoder=X264_PREVIEW, out=inter,
        jcut_clips=[(wav, 1.25, 0.25)],
    )
    assert inter.is_file() and inter.stat().st_size > 1000

    out = tmp_path / "final.mp4"
    plan = {"song": str(song), "music_db": -9.0, "song_start_s": 0.0, "entries": entries}
    _final_mux(inter, plan, out, audio_mix="ducked", keep_audio=True, target_fps=24, is_preview=True)
    assert out.is_file() and out.stat().st_size > 1000


# ---------------------------------------------------------------------------
# 2. Face-aware Ken Burns + Deadzone & 1:1 reframing
# ---------------------------------------------------------------------------

def test_face_aware_ken_burns_and_reframe_deadzone() -> None:
    default_spec = _build_still_filter("push", seed=1, n=60, fps=30, w=640, h=360)
    assert "iw/2-(iw/zoom/2)" in default_spec.chain

    face_spec = _build_still_filter("push", seed=1, n=60, fps=30, w=640, h=360, focus=(0.72, 0.30))
    assert "0.720*iw-(iw/zoom/2)" in face_spec.chain
    assert "0.300*ih-(ih/zoom/2)" in face_spec.chain

    # Deadzone holds steady on small <4% jitter, moves on real >4% pan
    jittery = [0.50, 0.515, 0.49, 0.51, 0.72, 0.73]
    stabilized = _apply_deadzone(jittery, threshold=0.04)
    assert stabilized[:4] == [0.50, 0.50, 0.50, 0.50]
    assert stabilized[4] == pytest.approx(0.72)
    assert stabilized[5] == pytest.approx(0.72)

    # 1:1 square output also reframes a 16:9 landscape clip to follow faces!
    entry = {"face_bboxes": [{"cx": 0.75, "cy": 0.4}, {"cx": 0.76, "cy": 0.4}]}
    expr_sq = crop_x_expr_for_entry(entry, 1920, 1080, 1080, 1080)
    assert expr_sq is not None and expr_sq.startswith("crop=1080:1080:")


# ---------------------------------------------------------------------------
# 3. Multi-day auto chapter titles & chapter fadeblack transitions
# ---------------------------------------------------------------------------

def test_auto_chapter_titles_multi_day_and_transition_breath() -> None:
    day1 = datetime(2026, 7, 12, 10, 0, tzinfo=timezone.utc).timestamp()
    day2 = datetime(2026, 7, 13, 11, 0, tzinfo=timezone.utc).timestamp()
    entries = [
        {"beat_time_s": 0.0, "out_duration_s": 2.0, "captured_at": day1, "score": 3.0},
        {"beat_time_s": 3.0, "out_duration_s": 2.0, "captured_at": day1 + 3600, "score": 3.0},
        {"beat_time_s": 8.0, "out_duration_s": 2.0, "captured_at": day2, "score": 3.0},
        {"beat_time_s": 10.0, "out_duration_s": 2.0, "captured_at": day2 + 1800, "score": 3.0},
    ]
    cards = auto_chapter_titles(entries)
    assert len(cards) == 2
    assert cards[0]["text"] == "DAY 1" and cards[0]["layout"] == "lower_third"
    assert cards[1]["text"] == "DAY 2" and cards[1]["at_s"] == pytest.approx(8.0)
    assert entries[2].get("chapter_start") is True
    assert not entries[0].get("chapter_start")

    decide_transitions(entries, {"tempo_bpm": 120.0}, mode="auto")
    assert entries[2]["transition_in"]["kind"] == "fadeblack"

    # Single-day folder -> returns []
    single_day = [
        {"beat_time_s": 0.0, "out_duration_s": 2.0, "captured_at": day1},
        {"beat_time_s": 8.0, "out_duration_s": 2.0, "captured_at": day1 + 7200},
    ]
    assert auto_chapter_titles(single_day) == []


# ---------------------------------------------------------------------------
# 4. Camera color/contrast harmony
# ---------------------------------------------------------------------------

@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
def test_camera_color_contrast_harmony_stamps_and_renders(tmp_path: Path) -> None:
    catalog = {
        "clips": [
            {
                "path": "/flat_drone.mp4", "duration_s": 5.0, "fps": 30.0,
                "width": 1920, "height": 1080,
                "motion_energy": [0.3] * 5, "audio_energy": [0.2] * 5, "voice_energy": [0.1] * 5,
                "exposure_per_s": [0.5] * 5,
                "saturation_per_s": [0.25] * 5,
                "contrast_per_s": [0.30] * 5,
                "captured_at": 1000.0,
            },
            {
                "path": "/mid_iphone.mp4", "duration_s": 5.0, "fps": 30.0,
                "width": 1920, "height": 1080,
                "motion_energy": [0.3] * 5, "audio_energy": [0.2] * 5, "voice_energy": [0.1] * 5,
                "exposure_per_s": [0.5] * 5,
                "saturation_per_s": [0.50] * 5,
                "contrast_per_s": [0.55] * 5,
                "captured_at": 1010.0,
            },
            {
                "path": "/vivid_gopro.mp4", "duration_s": 5.0, "fps": 30.0,
                "width": 1920, "height": 1080,
                "motion_energy": [0.3] * 5, "audio_energy": [0.2] * 5, "voice_energy": [0.1] * 5,
                "exposure_per_s": [0.5] * 5,
                "saturation_per_s": [0.80] * 5,
                "contrast_per_s": [0.80] * 5,
                "captured_at": 1020.0,
            },
        ]
    }
    song = {
        "duration_s": 8.0, "tempo_bpm": 120.0,
        "beats": [i * 0.5 for i in range(16)],
        "downbeats": [i * 2.0 for i in range(4)],
        "intro_end_s": 0.0,
    }
    plan = build_plan(catalog, song, target_len=6.0, no_speed_ramp=True, source_cap=1)
    by_src = {e["source"]: e for e in plan}
    assert by_src["/flat_drone.mp4"]["sat_mult"] > 1.04
    assert by_src["/vivid_gopro.mp4"]["sat_mult"] < 0.96
    assert by_src["/flat_drone.mp4"]["contrast_mult"] > 1.03
    assert by_src["/vivid_gopro.mp4"]["contrast_mult"] < 0.97

    # Real ffmpeg prerender with combined brightness + contrast + saturation eq
    src = tmp_path / "src.mp4"
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", "testsrc2=s=320x180:d=1.5:r=24",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", str(src),
        ],
        check=True,
    )
    out_cut = tmp_path / "eq_cut.mp4"
    _prerender_clip(
        entry={
            "source": str(src), "start_s": 0.0, "end_s": 1.0, "out_duration_s": 1.0,
            "source_width": 320, "source_height": 180,
            "luma_offset": 0.04, "contrast_mult": 1.06, "sat_mult": 1.08,
        },
        out_clip=out_cut, aspect="16:9", target_res="320x180", target_fps=24,
        lut=None, keep_audio=False, encoder=X264_PREVIEW, enable_reframe=False,
    )
    assert out_cut.is_file() and out_cut.stat().st_size > 500


# ---------------------------------------------------------------------------
# 5. Establishing-shot opener & anti-whiplash / luma-jump softening
# ---------------------------------------------------------------------------

def test_establishing_shot_opener_and_anti_whiplash_transitions() -> None:
    picks = [
        _cand("/shaky_close.mp4", 3.0, ["face_closeup"]),   # NOT establishing
        _cand("/wide_drone.mp4", 2.8, ["motion"]),          # calm wide establishing!
        _cand("/hook.mp4", 9.5, ["hilight_tag"]),           # top score -> idx 0 hook
        _cand("/c3.mp4", 2.5),
        _cand("/c4.mp4", 2.6),
        _cand("/c5.mp4", 6.5),
        _cand("/c6.mp4", 7.2),
        _cand("/c7.mp4", 4.5, ["face_closeup"]),
        _cand("/c8.mp4", 2.4),
    ]
    by_src = {p.source: {"motion_energy": [0.25, 0.25]} for p in picks}
    by_src["/shaky_close.mp4"]["motion_energy"] = [0.85, 0.85]
    ordered = _arrange_human_arc(picks, by_src, hook=True, climax=True)
    assert ordered[0].source == "/hook.mp4"
    assert ordered[1].source == "/wide_drone.mp4"  # hoisted as establishing opener!

    # Anti-whiplash: adjacent block peaks (idx 7 and idx 8) never get 2 consecutive whips,
    # and extreme luma jump softens hard cut to crossfade.
    tr_entries = [
        {"beat_time_s": i * 1.5, "out_duration_s": 1.5, "score": 1.0, "luma_offset": 0.0}
        for i in range(16)
    ]
    tr_entries[7]["score"] = 9.0
    tr_entries[8]["score"] = 9.0
    tr_entries[2]["luma_offset"] = -0.08
    tr_entries[3]["luma_offset"] = 0.08  # delta = 0.16 >= 0.12 -> soften cut
    decide_transitions(tr_entries, {"tempo_bpm": 120.0}, mode="auto")
    assert tr_entries[7]["transition_in"]["kind"] == "whip"
    assert tr_entries[8]["transition_in"]["kind"] == "crossfade"  # anti-whiplash!
    assert tr_entries[3]["transition_in"]["kind"] == "crossfade"  # luma jump softened!
