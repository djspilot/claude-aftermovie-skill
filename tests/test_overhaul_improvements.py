"""Regression tests for the quality, reliability, and UX overhaul."""
from __future__ import annotations

import json
import struct
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from unittest import mock

import pytest


# ---- Telemetry: nested GPMF & streaming HMMT --------------------------------


def _klv(key: str, type_char: str, struct_size: int, repeat: int, payload: bytes) -> bytes:
    pad = (4 - (len(payload) % 4)) % 4
    return (
        key.encode("ascii")
        + type_char.encode("latin1")
        + struct.pack(">BH", struct_size, repeat)
        + payload
        + (b"\x00" * pad)
    )


def test_gpmf_parses_nested_devc_strm_and_scopes_scal_and_gps9():
    from aftermovie.telemetry.gpmf import parse_gpmf_motion

    # Stream 1: ACCL with SCAL=100 (should yield mag=10.0 m/s^2 for [1000, 0, 0])
    accl_payload = struct.pack(">hhh", 1000, 0, 0)
    accl_inner = _klv("SCAL", "s", 2, 1, struct.pack(">h", 100)) + _klv("ACCL", "s", 6, 1, accl_payload)
    strm_accl = _klv("STRM", "\x00", 1, len(accl_inner), accl_inner)

    # Stream 2: GYRO with SCAL=10 (SCAL=100 from sibling STRM must NOT leak!)
    gyro_payload = struct.pack(">hhh", 0, 50, 0)
    gyro_inner = _klv("SCAL", "s", 2, 1, struct.pack(">h", 10)) + _klv("GYRO", "s", 6, 1, gyro_payload)
    strm_gyro = _klv("STRM", "\x00", 1, len(gyro_inner), gyro_inner)

    # Stream 3: GPS9 (HERO11-13) with 9-value SCAL, speed_2d=12.5 m/s
    gps9_scal = struct.pack(">9i", 10000000, 10000000, 1000, 1000, 100, 1, 1000, 100, 1)
    gps9_sample = struct.pack(">5i2i2H", 0, 0, 0, 12500, 1250, 1, 0, 100, 3)
    gps9_inner = _klv("SCAL", "l", 4, 9, gps9_scal) + _klv("GPS9", "?", 32, 1, gps9_sample)
    strm_gps9 = _klv("STRM", "\x00", 1, len(gps9_inner), gps9_inner)

    devc_inner = strm_accl + strm_gyro + strm_gps9
    blob = _klv("DEVC", "\x00", 1, len(devc_inner), devc_inner)

    parsed = parse_gpmf_motion(blob)
    assert len(parsed["accl_mag"]) == 1
    assert parsed["accl_mag"][0] == pytest.approx(10.0, rel=1e-3)
    assert len(parsed["gyro_mag"]) == 1
    assert parsed["gyro_mag"][0] == pytest.approx(5.0, rel=1e-3)
    assert len(parsed["gps_speed"]) == 1
    assert parsed["gps_speed"][0] == pytest.approx(12.5, rel=1e-3)


def test_hilight_streams_mp4_boxes_and_skips_mdat(tmp_path: Path):
    from aftermovie.telemetry.hilight import read_hilight_tags

    def box(fourcc: bytes, payload: bytes) -> bytes:
        return struct.pack(">I4s", 8 + len(payload), fourcc) + payload

    # Put fake 'HMMT' bytes inside mdat — streaming box walker must skip mdat!
    fake_mdat = box(b"mdat", b"\x00\x00\x00\x10HMMT" + struct.pack(">II", 1, 99999))
    real_hmmt = box(b"HMMT", struct.pack(">III", 2, 1500, 4200))
    moov = box(b"moov", box(b"udta", real_hmmt))
    ftyp = box(b"ftyp", b"isom\x00\x00\x02\x00")

    mp4 = tmp_path / "gopro.mp4"
    mp4.write_bytes(ftyp + fake_mdat + moov)

    assert read_hilight_tags(mp4) == [1500, 4200]


# ---- Analyze: audio silence preservation & EXIF sub-IFD ---------------------


def test_audio_rms_preserves_silent_inf_frames():
    from aftermovie.analyze import audio as audio_mod

    fake_stderr = (
        "lavfi.astats.Overall.RMS_level=-inf\n"
        "lavfi.astats.Overall.RMS_level=-infinity\n"
        "lavfi.astats.Overall.RMS_level=-20.0\n"
        "lavfi.astats.Overall.RMS_level=-10.0\n"
    )
    fake_proc = mock.MagicMock(stdout="", stderr=fake_stderr, returncode=0)
    with mock.patch.object(audio_mod, "run", return_value=fake_proc) as mocked_run:
        vals = audio_mod.measure_audio_energy(Path("/tmp/fake.mp4"), 4.0)

    # Must include -vn so video isn't decoded during audio analysis
    cmd = mocked_run.call_args[0][0]
    assert "-vn" in cmd
    assert len(vals) == 4
    # First two seconds were silent -> 0.0 (not shifted!)
    assert vals[0] == 0.0
    assert vals[1] == 0.0
    assert vals[2] > 0.0
    assert vals[3] > vals[2]


def test_capture_time_reads_exif_sub_ifd_datetime_original(tmp_path: Path):
    from PIL import Image

    from aftermovie.analyze.capture_time import captured_at_for

    img_path = tmp_path / "photo.jpg"
    img = Image.new("RGB", (16, 16), color=(120, 80, 40))
    exif = img.getexif()
    exif_ifd = exif.get_ifd(0x8769)
    exif_ifd[36867] = "2025:07:14 18:30:00"  # DateTimeOriginal
    exif_ifd[36881] = "+02:00"  # OffsetTimeOriginal
    img.save(img_path, exif=exif)

    from datetime import datetime, timezone

    res = captured_at_for(img_path)
    assert res is not None
    expected = datetime(2025, 7, 14, 16, 30, 0, tzinfo=timezone.utc).timestamp()
    assert res == pytest.approx(expected, abs=1.0)


# ---- Render: speed ramps, atempo, mixed transitions, preview & audio mix ----


def test_speed_ramp_setpts_is_strictly_monotonic_for_slow_to_normal():
    """Evaluate the analytical integral setpts formula on a 0.4 -> 1.0 ramp."""
    f0 = 1.0 / 0.4  # 2.5
    f1 = 1.0 / 1.0  # 1.0
    D = 2.0

    pts_out = []
    for step in range(21):
        u = D * (step / 20.0)
        out_t = (f0 + 0.5 * (f1 - f0) * (u / D)) * u
        pts_out.append(out_t)

    # Strictly increasing throughout the entire clip (previously reversed past u=1.67s!)
    for a, b in zip(pts_out, pts_out[1:]):
        assert b > a
    # End time equals average factor * D = ((2.5 + 1.0) / 2) * 2.0 = 3.5s
    assert pts_out[-1] == pytest.approx(3.5, rel=1e-6)


def test_atempo_chain_handles_out_of_range_speeds():
    from aftermovie.render.pipeline import _atempo_chain

    chain_slow = _atempo_chain(0.4)
    assert len(chain_slow) == 2
    assert chain_slow[0] == "atempo=0.5000"
    assert chain_slow[1] == "atempo=0.8000"

    chain_fast = _atempo_chain(4.0)
    assert len(chain_fast) == 2
    assert all(s == "atempo=2.0000" for s in chain_fast)

    assert _atempo_chain(1.0) == []


def test_resolve_lut_explicit_none_and_audio_mix_clip_db():
    from aftermovie.config import resolve_lut
    from aftermovie.render.audio_mix import filtergraph

    assert resolve_lut("none") is None
    assert resolve_lut("off") is None

    # Default clip_db (-18.0) adds 0 dB delta; clip_db=-12.0 adds +6.00 dB relative gain
    fc_default = filtergraph("ducked", music_db=-9.0, clip_db=-18.0)
    fc_boosted = filtergraph("ducked", music_db=-9.0, clip_db=-12.0)
    assert "volume=-9.0dB" in fc_default
    assert "aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo" in fc_default
    assert "volume=+6.00dB" in fc_boosted
    assert "volume=+6.00dB" not in fc_default


def test_render_filter_complex_uses_concat_audio_on_cut_boundaries(tmp_path: Path):
    from aftermovie.render import pipeline as pl
    from aftermovie.render.encoder import X264

    cuts = [tmp_path / "cut0.mp4", tmp_path / "cut1.mp4", tmp_path / "cut2.mp4"]
    for c in cuts:
        c.write_bytes(b"")
    entries = [
        {"duration_s": 2.0, "transition_in": None},
        {"duration_s": 2.0, "transition_in": {"kind": "cut", "duration_s": 0.0}},
        {"duration_s": 2.0, "transition_in": {"kind": "fade", "duration_s": 0.5}},
    ]
    out_path = tmp_path / "assembled.mp4"

    captured_cmd: list[str] = []

    def fake_run(cmd, **kwargs):
        captured_cmd.extend(cmd)

    with mock.patch.object(pl, "run", side_effect=fake_run):
        pl._render_filter_complex(
            clip_paths=cuts,
            durations=[2.0, 2.0, 2.0],
            entries=entries,
            title_pngs=[],
            title_times=[],
            total_duration_s=5.5,
            target_fps=30,
            keep_audio=True,
            encoder=X264,
            out=out_path,
        )

    fc = captured_cmd[captured_cmd.index("-filter_complex") + 1]
    # Cut boundary 0->1 must use concat (zero overlap), fade boundary 1->2 uses acrossfade
    assert "concat=n=2:v=0:a=1[axf1]" in fc
    assert "acrossfade=d=0.500:c1=tri:c2=tri[a_out]" in fc


def test_reframe_lerps_smoothly_and_avoids_portrait_stretch():
    from aftermovie.render.reframe import crop_x_expr_for_entry

    # Landscape 1920x1080 -> 9:16 portrait with moving face: should use smooth `(t-0)` lerp
    entry = {"face_bboxes": [{"cx": 0.2}, {"cx": 0.8}]}
    expr = crop_x_expr_for_entry(entry, 1920, 1080, 1080, 1920)
    assert expr is not None
    assert "*(t-0)" in expr

    # Already portrait source -> 9:16: must return None so it doesn't stretch
    assert crop_x_expr_for_entry(entry, 1080, 1920, 1080, 1920) is None


# ---- Config / Theme double-expansion fix & bench CLI ------------------------


def test_explicit_cli_default_overrides_theme_preset(tmp_path: Path):
    from aftermovie.effective_config import resolve
    from aftermovie.pipeline_runner import AutoOpts, _apply_theme

    # Explicit `--theme punchy --transitions cut` (where `cut` equals built-in default)
    eff = resolve(
        cli_overrides={"transitions": "cut"},
        theme="punchy",
        env_file=tmp_path / "missing.env",
    )
    assert eff.transitions == "cut"

    # When `theme_resolved=True`, `_apply_theme` must NOT clobber `cut` back to `auto`
    opts = AutoOpts(
        theme="punchy",
        transitions="cut",
        theme_resolved=True,
    )
    _apply_theme(opts)
    assert opts.transitions == "cut"


def test_cli_bench_subcommand_parses():
    from aftermovie.cli import build_parser

    parser = build_parser()
    args = parser.parse_args(["bench", "--plan", "plan.json"])
    assert args.cmd == "bench"
    assert args.plan == "plan.json"


# ---- Select Web GUI: security guards, plan API, cancel & range media --------


def _req(url: str, *, method: str = "GET", data: bytes | None = None, headers: dict | None = None):
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    return urllib.request.urlopen(req, timeout=5)


def test_select_server_security_guards_and_range_and_plan_endpoints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    from aftermovie import config, state
    from aftermovie.repos import catalog_repo, plan_repo
    from aftermovie.select.server import SelectServer

    data_root = tmp_path / "_data"
    monkeypatch.setattr(config, "data_dir", lambda: data_root)
    monkeypatch.setattr(state, "data_dir", lambda: data_root)

    clips_dir = tmp_path / "clips"
    clips_dir.mkdir()
    song = clips_dir / "track.mp3"
    song.write_bytes(b"ID3" + b"\x00" * 1024)

    server = SelectServer(clips_dir, port=0, song=song)
    server.start()
    base = server.url
    try:
        # 1. Cross-origin POST is rejected with 403
        with pytest.raises(urllib.error.HTTPError) as exc:
            _req(
                f"{base}/api/preferences",
                method="POST",
                data=b'{"favorites": []}',
                headers={"Content-Type": "application/json", "Origin": "https://evil.example"},
            )
        assert exc.value.code == 403

        # 2. Malformed JSON returns 400 and does NOT wipe existing preferences
        fav_path = str((clips_dir / "keep.mp4").resolve())
        _req(
            f"{base}/api/preferences",
            method="POST",
            data=json.dumps({"favorited": [fav_path]}).encode(),
            headers={"Content-Type": "application/json"},
        )
        with pytest.raises(urllib.error.HTTPError) as exc:
            _req(
                f"{base}/api/preferences",
                method="POST",
                data=b"{not-valid-json",
                headers={"Content-Type": "application/json"},
            )
        assert exc.value.code == 400
        prefs = json.loads((clips_dir / ".aftermovie-preferences.json").read_text())
        assert prefs["favorited"] == [fav_path]

        # 3. Upload song with disallowed extension rejected pre-write with 400
        boundary = "----TestBoundary123"
        mp_body = (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="file"; filename="malware.sh"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n"
            "#!/bin/sh\necho nope\r\n"
            f"--{boundary}--\r\n"
        ).encode()
        with pytest.raises(urllib.error.HTTPError) as exc:
            _req(
                f"{base}/api/upload-song",
                method="POST",
                data=mp_body,
                headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            )
        assert exc.value.code == 400

        # 4. Song Range 206 streaming works
        with _req(
            f"{base}/api/media/song?path={urllib.parse.quote(str(song))}",
            headers={"Range": "bytes=0-15"},
        ) as r:
            assert r.status == 206
            body = r.read()
            assert len(body) == 16
            assert body.startswith(b"ID3")

        # 5. Plan edit endpoint supports reorder / remove_entry / pin_toggle / set_transition
        cid = catalog_repo.id_for(clips_dir)
        plan_repo.save_raw(
            "test-plan-1",
            {
                "song": str(song),
                "target_length_s": 6.0,
                "_aftermovie": {"catalog_id": cid, "plan_id": "test-plan-1"},
                "entries": [
                    {"source": "a.mp4", "start_s": 0.0, "end_s": 2.0, "out_duration_s": 2.0, "beat_time_s": 0.0},
                    {"source": "b.mp4", "start_s": 0.0, "end_s": 2.0, "out_duration_s": 2.0, "beat_time_s": 2.0},
                    {"source": "c.mp4", "start_s": 0.0, "end_s": 2.0, "out_duration_s": 2.0, "beat_time_s": 4.0},
                ],
            },
        )
        with _req(
            f"{base}/api/plan/edit",
            method="POST",
            data=json.dumps({"ops": [{"op": "reorder", "from_index": 0, "to_index": 2}]}).encode(),
            headers={"Content-Type": "application/json"},
        ) as r:
            res = json.loads(r.read())
        assert [e["source"] for e in res["entries"]] == ["b.mp4", "c.mp4", "a.mp4"]
        assert res["entries"][1]["beat_time_s"] == pytest.approx(2.0)

        with _req(
            f"{base}/api/plan/edit",
            method="POST",
            data=json.dumps({"ops": [{"op": "remove_entry", "index": 1}]}).encode(),
            headers={"Content-Type": "application/json"},
        ) as r:
            res2 = json.loads(r.read())
        assert [e["source"] for e in res2["entries"]] == ["b.mp4", "a.mp4"]

        with _req(
            f"{base}/api/plan/edit",
            method="POST",
            data=json.dumps({
                "ops": [
                    {"op": "pin_toggle", "index": 0},
                    {"op": "set_transition", "index": 1, "kind": "crossfade", "duration_s": 0.4},
                ],
            }).encode(),
            headers={"Content-Type": "application/json"},
        ) as r:
            res3 = json.loads(r.read())
        assert res3["entries"][0]["pinned"] is True
        assert res3["entries"][1]["transition_in"]["kind"] == "crossfade"

        # 6. Unknown cancel job returns {"cancelled": False}
        with _req(f"{base}/api/cancel/nonexistent", method="POST", data=b"{}") as r:
            cancel_res = json.loads(r.read())
        assert cancel_res["cancelled"] is False
    finally:
        server.stop()
