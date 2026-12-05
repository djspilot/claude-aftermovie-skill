"""Tests for v0.4.0 features: HDR->SDR tone-mapping and smart song drop start."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest


# ---- Feature 1: HDR -> SDR tone-mapping ------------------------------------


def test_is_hdr_stream_detection():
    from aftermovie.render.hdr import is_hdr_stream

    assert is_hdr_stream({"color_transfer": "arib-std-b67", "pix_fmt": "yuv420p10le"}) is True
    assert is_hdr_stream({"color_transfer": "smpte2084", "pix_fmt": "yuv420p10le"}) is True
    assert is_hdr_stream({"color_primaries": "bt2020", "pix_fmt": "p010le"}) is True
    assert is_hdr_stream({
        "color_transfer": "bt709",
        "side_data_list": [{"side_data_type": "DOVI configuration record"}],
    }) is True

    # Standard SDR clips must return False
    assert is_hdr_stream({"color_transfer": "bt709", "color_primaries": "bt709", "pix_fmt": "yuv420p"}) is False
    assert is_hdr_stream({}) is False


def test_build_tonemap_chain_fallbacks():
    from aftermovie.render.hdr import build_tonemap_chain

    full = build_tonemap_chain(algorithm="hable", has_zscale=True, has_tonemap=True)
    assert full is not None
    assert "zscale=t=linear" in full
    assert "tonemap=tonemap=hable" in full
    assert "zscale=t=bt709" in full

    partial = build_tonemap_chain(algorithm="mobius", has_zscale=False, has_tonemap=True)
    assert partial is not None
    assert "zscale" not in partial
    assert "tonemap=tonemap=mobius" in partial

    none = build_tonemap_chain(has_zscale=False, has_tonemap=False)
    assert none is None


def test_prerender_cache_key_includes_tonemap_flag(tmp_path: Path):
    from aftermovie.render.encoder import X264
    from aftermovie.render.prerender_cache import PrerenderCache, PrerenderOpts

    src = tmp_path / "clip.mp4"
    src.write_bytes(b"fake")
    entry = {"source": str(src), "start_s": 0.0, "end_s": 2.0, "speed": 1.0}

    cache = PrerenderCache(root=tmp_path / "cache")
    k_on = cache.key_for(entry, PrerenderOpts(
        aspect="16:9", target_res="1280x720", fps=30, lut=None,
        encoder=X264, keep_audio=False, audio_interest_threshold=0.35,
        enable_tonemap=True,
    ))
    k_off = cache.key_for(entry, PrerenderOpts(
        aspect="16:9", target_res="1280x720", fps=30, lut=None,
        encoder=X264, keep_audio=False, audio_interest_threshold=0.35,
        enable_tonemap=False,
    ))
    assert k_on != k_off


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not on PATH")
def test_hdr_clip_probed_and_tonemapped_to_sdr(tmp_path: Path):
    from aftermovie.render import hdr
    from aftermovie.render.encoder import X264
    from aftermovie.render.pipeline import _prerender_clip

    hdr.clear_caches()
    hdr_clip = tmp_path / "hdr_hlg.mp4"
    # Synthesize a 1-second 10-bit HLG (arib-std-b67 / bt2020) clip
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=24:duration=1.2",
            "-c:v", "libx264", "-pix_fmt", "yuv420p10le",
            "-x264-params", "colorprim=bt2020:transfer=arib-std-b67:colormatrix=bt2020nc",
            str(hdr_clip),
        ],
        check=True,
    )

    meta = hdr.probe_hdr_metadata(hdr_clip)
    assert meta["is_hdr"] is True
    assert meta["color_transfer"] == "arib-std-b67"

    out_clip = tmp_path / "sdr_out.mp4"
    ok = _prerender_clip(
        {
            "source": str(hdr_clip),
            "start_s": 0.0,
            "end_s": 1.0,
            "out_duration_s": 1.0,
            "speed": 1.0,
            "source_width": 320,
            "source_height": 180,
        },
        out_clip,
        aspect="16:9",
        target_res="320x180",
        target_fps=24,
        lut=None,
        keep_audio=False,
        encoder=X264,
        enable_tonemap=True,
    )
    assert ok is True
    assert out_clip.is_file() and out_clip.stat().st_size > 0
    out_meta = hdr.probe_hdr_metadata(out_clip)
    assert out_meta["is_hdr"] is False


# ---- Feature 2: Smart song drop / hook start --------------------------------


def test_choose_drop_start_prefers_build_into_drop_and_snaps_to_beat():
    from aftermovie.score.song import choose_drop_start

    song = {
        "duration_s": 120.0,
        "intro_end_s": 8.0,
        "beats": [float(i) * 0.5 for i in range(240)],
        "energy_per_s": [0.2] * 30 + [0.4, 0.5, 0.6, 0.7, 0.8] + [0.95] * 30 + [0.5] * 55,
        "sections": [
            {"kind": "intro", "start_s": 0.0, "end_s": 8.0, "intensity": 0.2},
            {"kind": "verse", "start_s": 8.0, "end_s": 30.0, "intensity": 0.4},
            {"kind": "build", "start_s": 30.0, "end_s": 35.0, "intensity": 0.8},
            {"kind": "drop", "start_s": 35.0, "end_s": 65.0, "intensity": 1.0},
            {"kind": "outro", "start_s": 65.0, "end_s": 120.0, "intensity": 0.3},
        ],
    }

    # For a 30s Reel, should lead in ~4s before the drop (35 - 4 = 31.0s)
    start_30 = choose_drop_start(song, target_len=30.0)
    assert start_30 == pytest.approx(31.0, abs=0.6)

    # For full-song (120s), cannot skip past max_start=0 -> stays at intro_end_s
    start_full = choose_drop_start(song, target_len=120.0)
    assert start_full == pytest.approx(8.0, abs=0.1)


def test_choose_drop_start_energy_fallback_when_no_drop_section():
    from aftermovie.score.song import choose_drop_start

    # Quiet first 40s, loud chorus at 40..80s, quiet tail
    energy = [0.1] * 40 + [0.9] * 40 + [0.1] * 20
    song = {
        "duration_s": 100.0,
        "intro_end_s": 4.0,
        "beats": [float(i) for i in range(100)],
        "energy_per_s": energy,
        "sections": [{"kind": "verse", "start_s": 0.0, "end_s": 100.0, "intensity": 0.9}],
    }
    start = choose_drop_start(song, target_len=30.0)
    assert 38.0 <= start <= 52.0


def test_select_cut_points_respects_explicit_start_s():
    from aftermovie.score.scorer import select_cut_points

    song = {
        "duration_s": 100.0,
        "intro_end_s": 5.0,
        "beats": [float(i) for i in range(100)],
        "energy_per_s": [0.7] * 100,
        "onset_peaks": [],
    }
    cuts = select_cut_points(song, target_len=20.0, pace="medium", start_s=40.0)
    assert cuts[0] >= 40.0
    assert cuts[-1] == pytest.approx(60.0)
    assert all(40.0 <= c <= 60.0 for c in cuts)


def test_cli_and_effective_config_wire_tonemap_and_start_at_drop(tmp_path: Path):
    from aftermovie.cli import build_parser
    from aftermovie.effective_config import resolve

    parser = build_parser()
    args = parser.parse_args([
        "auto", "--clips", str(tmp_path), "--song", str(tmp_path / "s.mp3"),
        "--no-tonemap", "--start-at-drop",
    ])
    assert args.no_tonemap is True
    assert args.start_at_drop is True

    eff = resolve(
        cli_overrides={"no_tonemap": True, "start_at_drop": True},
        env_file=tmp_path / "missing.env",
    )
    assert eff.no_tonemap is True
    assert eff.start_at_drop is True

    # Env file fallback works too
    env_file = tmp_path / "aftermovie.env"
    env_file.write_text("AFTERMOVIE_NO_TONEMAP=true\nAFTERMOVIE_START_AT_DROP=true\n")
    eff_env = resolve(cli_overrides={}, env_file=env_file)
    assert eff_env.no_tonemap is True
    assert eff_env.start_at_drop is True


def test_cmd_score_stamps_start_at_drop_and_tonemap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import argparse

    from aftermovie.score import scorer

    fake_song = {
        "duration_s": 90.0,
        "tempo_bpm": 120.0,
        "intro_end_s": 6.0,
        "beats": [float(i) * 0.5 for i in range(180)],
        "downbeats": [float(i) * 2.0 for i in range(45)],
        "energy_per_s": [0.2] * 30 + [0.9] * 40 + [0.2] * 20,
        "onset_peaks": [],
        "sections": [
            {"kind": "intro", "start_s": 0.0, "end_s": 6.0, "intensity": 0.2},
            {"kind": "verse", "start_s": 6.0, "end_s": 28.0, "intensity": 0.3},
            {"kind": "build", "start_s": 28.0, "end_s": 32.0, "intensity": 0.7},
            {"kind": "drop", "start_s": 32.0, "end_s": 68.0, "intensity": 1.0},
            {"kind": "outro", "start_s": 68.0, "end_s": 90.0, "intensity": 0.2},
        ],
    }
    monkeypatch.setattr(scorer, "analyze_song", lambda _p: fake_song)

    clip_file = tmp_path / "c1.mp4"
    clip_file.write_bytes(b"fake")
    catalog_path = tmp_path / "catalog.json"
    catalog_path.write_text(json.dumps({
        "clips": [{
            "path": str(clip_file),
            "duration_s": 10.0,
            "fps": 30.0,
            "width": 1920,
            "height": 1080,
            "motion_per_s": [0.8] * 10,
            "audio_per_s": [0.5] * 10,
            "hilights_s": [],
            "accl_per_s": [],
            "gyro_per_s": [],
            "gps_speed_per_s": [],
        }],
    }))
    song_path = tmp_path / "song.mp3"
    song_path.write_bytes(b"ID3")
    out_plan = tmp_path / "plan.json"

    scorer.cmd_score(argparse.Namespace(
        catalog=str(catalog_path),
        song=str(song_path),
        out=str(out_plan),
        max_length=25.0,
        aspect="9:16",
        res="1080x1920",
        fps=30,
        lut=None,
        music_db=-8.0,
        clip_db=-18.0,
        no_speed_ramp=False,
        audio_mix="ducked",
        pace="medium",
        transitions="soft",
        titles=None,
        title_text=None,
        no_reframe=False,
        no_tonemap=True,
        start_at_drop=True,
        source_cap=3,
        chronological=True,
        strict_chronological=False,
        burst_window_s=3.0,
        visual_dup_threshold=0,
        moments_per_source=3,
        stabilize=False,
        preview=False,
    ))

    plan = json.loads(out_plan.read_text())
    assert plan["start_at_drop"] is True
    assert plan["tonemap"] is False
    # Build (28..32) -> drop (32) with 4s lead-in starts at ~28.0s
    assert plan["song_start_s"] == pytest.approx(28.0, abs=0.6)
    assert len(plan["entries"]) >= 1
    assert plan["entries"][0]["beat_time_s"] >= 0.0
