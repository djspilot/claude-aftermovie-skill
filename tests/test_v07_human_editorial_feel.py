"""Tests for v0.7.0 Human Editorial Feel pack.

Covers:
  - Animated title cards (alpha fade-in/out + gentle drift-up) & real ffmpeg render
  - Opening breath (`fade_in_s` on first entry + 0.25s audio fade-in on sought songs)
  - Warm curved audio edges on voice/reaction cuts (real ffmpeg prerender)
  - Universal peak moment centering (`_reanchor_window_to_peak`: HiLight, audio_peak, accl_jump, face)
  - Ascending climax build + warm human outro selection (`_arrange_human_arc`)
  - Anti-slideshow still interleaving & people-vs-scenery breathing (`_smooth_human_rhythm`)
  - Voice/reaction breathing slot affinity (`_slot_human_fit`)
"""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from aftermovie.render.encoder import X264_PREVIEW
from aftermovie.render.pipeline import _final_mux, _prerender_clip
from aftermovie.render.titles import build_overlay_chain, render_title_png
from aftermovie.score.scorer import (
    _arrange_human_arc,
    _reanchor_window_to_peak,
    _slot_human_fit,
    _smooth_human_rhythm,
    build_plan,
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
# 1. Animated title overlay chain + real ffmpeg test
# ---------------------------------------------------------------------------

def test_animated_title_overlay_chain_has_alpha_fades_and_drift() -> None:
    chain = build_overlay_chain(
        "v_base",
        [(2, {"kind": "intro", "text": "Iceland", "start_s": 0.0, "duration_s": 2.5})],
        out_label="v_out",
    )
    assert "format=rgba" in chain
    assert "fade=t=in:st=0.000:d=0.350:alpha=1" in chain
    assert "fade=t=out:st=2.050:d=0.450:alpha=1" in chain
    assert "y='10*pow(max(0,1-(t-0.000)/0.350),2)'" in chain
    assert ":shortest=1[v_out]" in chain


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
def test_animated_title_and_opening_breath_real_ffmpeg(tmp_path: Path) -> None:
    src = tmp_path / "clip.mp4"
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", "testsrc2=s=320x180:d=2.5:r=24",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=2.5:sample_rate=48000",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest",
            str(src),
        ],
        check=True,
    )
    cut = tmp_path / "cut_0.mp4"
    _prerender_clip(
        entry={
            "source": str(src),
            "start_s": 0.0,
            "end_s": 2.0,
            "out_duration_s": 2.0,
            "source_width": 320,
            "source_height": 180,
            "fade_in_s": 0.35,
            "fade_out_s": 0.5,
            "audio_interest": 0.85,
            "reasons": ["audio_peak"],
        },
        out_clip=cut,
        aspect="16:9",
        target_res="320x180",
        target_fps=24,
        lut=None,
        keep_audio=True,
        encoder=X264_PREVIEW,
        enable_reframe=False,
    )
    assert cut.is_file() and cut.stat().st_size > 1000

    # Render animated title overlay directly on the prerendered clip
    png = tmp_path / "title.png"
    render_title_png("Dolomites", "cinematic", 320, 180, png, subtitle="JUL 12–15, 2026")
    fc = build_overlay_chain(
        "0:v",
        [(1, {"kind": "intro", "text": "Dolomites", "start_s": 0.0, "duration_s": 2.0})],
        out_label="v_out",
    )
    titled = tmp_path / "titled.mp4"
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-i", str(cut), "-loop", "1", "-i", str(png),
            "-filter_complex", fc,
            "-map", "[v_out]", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-t", "2.0",
            str(titled),
        ],
        check=True,
    )
    assert titled.is_file() and titled.stat().st_size > 1000


def test_final_mux_adds_audio_fade_in_when_song_sought(tmp_path: Path, monkeypatch) -> None:
    from aftermovie.render import pipeline as pl

    captured: dict = {}
    monkeypatch.setattr(
        pl, "_run_assemble_with_progress",
        lambda cmd, *a, **k: captured.__setitem__("cmd", cmd),
    )
    # Mock ffprobe duration > 0.6s
    class _FakeRun:
        stdout = "10.0\n"
    monkeypatch.setattr(pl.subprocess, "run", lambda *a, **k: _FakeRun())

    plan = {"song": str(tmp_path / "song.mp3"), "music_db": -9, "song_start_s": 12.0}
    _final_mux(
        tmp_path / "missing.mp4", plan, tmp_path / "out.mp4",
        audio_mix="music_only", keep_audio=False,
    )
    fc = captured["cmd"][captured["cmd"].index("-filter_complex") + 1]
    assert "afade=t=in:st=0:d=0.250:curve=qsin" in fc
    assert "afade=t=out:" in fc


# ---------------------------------------------------------------------------
# 2. Universal peak moment centering
# ---------------------------------------------------------------------------

def test_reanchor_window_centers_audio_peak_accl_and_face() -> None:
    # Audio peak at second 6 inside a 10s clip -> window re-anchors so 6.5s lands ~42% in
    clip_audio = {
        "duration_s": 10.0,
        "audio_energy": [0.1, 0.1, 0.1, 0.1, 0.2, 0.3, 0.95, 0.2, 0.1, 0.1],
    }
    pick_a = _cand("/a.mp4", 4.0, ["audio_peak"], start_s=5.0, end_s=7.0)
    _reanchor_window_to_peak(pick_a, clip_audio, src_time_needed=2.0)
    assert pick_a.start_s == pytest.approx(6.5 - 0.42 * 2.0, abs=0.05)

    # Accel jump at second 4 -> re-anchors so 4.5s lands ~45% in
    clip_accl = {
        "duration_s": 10.0,
        "accl_peaks": [9.8, 9.8, 10.0, 11.0, 22.0, 10.5, 9.8, 9.8, 9.8, 9.8],
    }
    pick_j = _cand("/j.mp4", 5.0, ["high_accel_jump"], start_s=3.0, end_s=5.0)
    _reanchor_window_to_peak(pick_j, clip_accl, src_time_needed=2.0)
    assert pick_j.start_s == pytest.approx(4.5 - 0.45 * 2.0, abs=0.05)

    # Face prominence peak at second 3 -> re-anchors so 3.5s lands ~45% in
    clip_face = {
        "duration_s": 10.0,
        "face_bboxes": [
            None, None,
            {"x": 0.1, "y": 0.1, "w": 0.1, "h": 0.1, "prominence": 0.2},
            {"x": 0.3, "y": 0.2, "w": 0.4, "h": 0.4, "prominence": 0.92},
            None, None, None, None, None, None,
        ],
    }
    pick_f = _cand("/f.mp4", 3.0, ["face_closeup"], start_s=2.0, end_s=4.0)
    _reanchor_window_to_peak(pick_f, clip_face, src_time_needed=2.0)
    assert pick_f.start_s == pytest.approx(3.5 - 0.45 * 2.0, abs=0.05)


# ---------------------------------------------------------------------------
# 3. Ascending climax + warm human outro + anti-slideshow / people rhythm
# ---------------------------------------------------------------------------

def test_arrange_human_arc_builds_ascending_climax_and_warm_outro() -> None:
    picks = [
        _cand("/c0.mp4", 2.0),
        _cand("/c1.mp4", 3.0),
        _cand("/c2.mp4", 9.0, ["hilight_tag"]),            # top score -> hook (idx 0)
        _cand("/c3.mp4", 2.5),
        _cand("/c4.mp4", 7.5, ["high_accel_jump"]),        # climax peak
        _cand("/c5.mp4", 6.0, ["speed_peak"]),             # climax build
        _cand("/c6.mp4", 4.5, ["face_closeup"]),           # warmest human closing shot!
        _cand("/c7.mp4", 2.2),
        _cand("/c8.mp4", 2.4),
        _cand("/c9.mp4", 5.2, ["motion"]),                 # climax build
        _cand("/c10.mp4", 2.1),
        _cand("/c11.mp4", 2.3),
    ]
    by_source = {p.source: {"motion_energy": [0.3, 0.3]} for p in picks}
    ordered = _arrange_human_arc(picks, by_source, hook=True, climax=True)

    assert len(ordered) == len(picks)
    assert ordered[0].source == "/c2.mp4"       # hook hoists best shot
    assert ordered[-1].source == "/c6.mp4"      # warm face_closeup lands on outro fade-to-black
    # Climax tail right before outro builds ASCENDING in score!
    assert ordered[-3].score < ordered[-2].score


def test_smooth_human_rhythm_breaks_still_chains_and_weaves_faces() -> None:
    # 4 stills in a row followed by a native video -> breaks up the 3rd still
    still_body = [
        _cand("/s1.mp4", 2.0),
        _cand("/s2.mp4", 2.0),
        _cand("/s3.mp4", 2.0),
        _cand("/s4.mp4", 2.0),
        _cand("/v1.mp4", 2.0),
    ]
    by_src = {
        "/s1.mp4": {"origin_still": "/s1.jpg"},
        "/s2.mp4": {"origin_still": "/s2.jpg"},
        "/s3.mp4": {"origin_still": "/s3.jpg"},
        "/s4.mp4": {"origin_still": "/s4.jpg"},
        "/v1.mp4": {},
    }
    smoothed = _smooth_human_rhythm(still_body, by_src)
    assert smoothed[2].source == "/v1.mp4"  # native video pulled in to break 3+ still chain

    # 4 non-face shots followed by a face shot -> face pulled in at index 3
    scenery_body = [
        _cand("/a.mp4", 2.0),
        _cand("/b.mp4", 2.0),
        _cand("/c.mp4", 2.0),
        _cand("/d.mp4", 2.0),
        _cand("/face.mp4", 2.0, ["face_closeup"]),
    ]
    smoothed2 = _smooth_human_rhythm(scenery_body, {p.source: {} for p in scenery_body})
    assert smoothed2[3].source == "/face.mp4"


def test_slot_human_fit_and_plan_fade_in_stamp() -> None:
    laugh = _cand("/laugh.mp4", 3.0, ["audio_peak"])
    action = _cand("/act.mp4", 3.0, ["motion"])
    assert _slot_human_fit(laugh, 1.8) > _slot_human_fit(action, 1.8)
    assert _slot_human_fit(laugh, 0.6) < _slot_human_fit(action, 0.6)

    # Full build_plan stamps opening breath `fade_in_s` on entry 0
    catalog = {
        "clips": [
            {
                "path": f"/clip_{i}.mp4",
                "duration_s": 5.0,
                "fps": 30.0,
                "width": 1920,
                "height": 1080,
                "motion_energy": [0.4] * 5,
                "audio_energy": [0.2] * 5,
                "voice_energy": [0.1] * 5,
                "captured_at": 1000.0 + i * 10,
            }
            for i in range(4)
        ]
    }
    song = {
        "duration_s": 10.0,
        "tempo_bpm": 120.0,
        "beats": [i * 0.5 for i in range(20)],
        "downbeats": [i * 2.0 for i in range(5)],
        "intro_end_s": 0.0,
    }
    plan = build_plan(catalog, song, target_len=8.0, no_speed_ramp=True, source_cap=1)
    assert plan[0]["fade_in_s"] > 0.05
    assert all("fade_in_s" not in e for e in plan[1:])
