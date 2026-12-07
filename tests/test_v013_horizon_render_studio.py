"""Tests for v0.13.0:
1. GoPro Hero 9+ CORI quaternion 360° Horizon Lock (`gpmf_gyro.rs` + `/api/preview/stabilize-curve`)
2. Pure-Rust parallel final render orchestrator (`aftermovie-editor render-plan` + `render_plan_rust_fastpath`)
3. Drag-to-trim 8-frame filmstrip handles + Beat-markers & Beat-snap on scrubber
4. Live Audio Ducking envelope + dual meters + One-click Export Presets
"""
from __future__ import annotations

import json
import math
import shutil
import struct
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import pytest


def _http_json(url: str, *, method: str = "GET", body: dict | None = None) -> tuple[int, dict | list]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if body is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw)
        except Exception:
            payload = {"raw": raw}
        return e.code, payload


def _make_sample_video(path: Path, dur_s: float = 2.0, freq: int = 440) -> None:
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", f"testsrc2=size=320x180:rate=25:duration={dur_s}",
            "-f", "lavfi", "-i", f"sine=frequency={freq}:duration={dur_s}",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-shortest",
            str(path),
        ],
        check=True,
    )


def _make_sample_song(path: Path, dur_s: float = 4.5) -> None:
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", f"sine=frequency=220:duration={dur_s}",
            "-c:a", "libmp3lame", "-q:a", "6",
            str(path),
        ],
        check=True,
    )


def _box(fourcc: bytes, body: bytes) -> bytes:
    return struct.pack(">I4s", 8 + len(body), fourcc) + body


def _klv(fourcc: bytes, typ: bytes, unit: int, count: int, payload: bytes) -> bytes:
    pad = (4 - (len(payload) % 4)) % 4
    return fourcc + typ + struct.pack(">BH", unit, count) + payload + (b"\x00" * pad)


def _write_synthetic_gopro_cori_mp4(path: Path, tilt_deg: float = 35.0) -> None:
    """Build a minimal MP4 with a GoPro `gpmd` track containing Hero 9+ `CORI` quaternions."""
    tilt_rad = math.radians(tilt_deg)
    qw = int(round(math.cos(tilt_rad * 0.5) * 32767.0))
    qz = int(round(math.sin(tilt_rad * 0.5) * 32767.0))

    samples: list[bytes] = []
    for _ in range(2):
        scal = _klv(b"SCAL", b"s", 2, 1, struct.pack(">h", 32767))
        cori_bytes = b"".join(struct.pack(">hhhh", qw, 0, 0, qz) for _ in range(30))
        cori = _klv(b"CORI", b"s", 8, 30, cori_bytes)
        strm = _klv(b"STRM", b"\x00", 1, len(scal) + len(cori), scal + cori)
        samples.append(_klv(b"DEVC", b"\x00", 1, len(strm), strm))

    ftyp = _box(b"ftyp", b"isom\x00\x00\x02\x00isommp41")
    mdat_payload = b"".join(samples)
    mdat_start = len(ftyp) + 8
    mdat = _box(b"mdat", mdat_payload)

    offsets = []
    cur = mdat_start
    for s in samples:
        offsets.append(cur)
        cur += len(s)

    mdhd = _box(b"mdhd", bytes(12) + struct.pack(">II", 1000, 2000) + bytes(4))
    hdlr = _box(b"hdlr", bytes(8) + b"meta" + bytes(12) + b"GoPro MET\x00")
    stsd = _box(b"stsd", struct.pack(">II", 0, 1) + _box(b"gpmd", bytes(8)))
    stts = _box(b"stts", struct.pack(">IIII", 0, 1, 2, 1000))
    stsc = _box(b"stsc", struct.pack(">IIIII", 0, 1, 1, 1, 1))
    stsz = _box(
        b"stsz",
        struct.pack(">III", 0, 0, len(samples)) + b"".join(struct.pack(">I", len(s)) for s in samples),
    )
    stco = _box(
        b"stco",
        struct.pack(">II", 0, len(offsets)) + b"".join(struct.pack(">I", o) for o in offsets),
    )
    stbl = _box(b"stbl", stsd + stts + stsc + stsz + stco)
    minf = _box(b"minf", stbl)
    mdia = _box(b"mdia", mdhd + hdlr + minf)
    trak = _box(b"trak", mdia)
    mvhd = _box(b"mvhd", bytes(12) + struct.pack(">II", 1000, 2000))
    moov = _box(b"moov", mvhd + trak)
    path.write_bytes(ftyp + mdat + moov)


# ---- 1. GoPro CORI 360° Horizon Lock ----------------------------------------

def test_normalize_stabilize_mode_supports_horizon_lock():
    from aftermovie.render.stabilize import STABILIZE_PRESETS, normalize_stabilize_mode

    assert "horizon" in STABILIZE_PRESETS
    assert normalize_stabilize_mode("horizon") == "horizon"
    assert normalize_stabilize_mode("horizon_lock") == "horizon"
    assert normalize_stabilize_mode("360") == "horizon"


def test_rust_server_cori_horizon_lock_curve_and_engine_flags(tmp_path: Path, monkeypatch):
    from aftermovie import config, state
    from aftermovie.select.server import HybridRustSelectServer, find_rust_editor_binary

    rust_bin = find_rust_editor_binary()
    if rust_bin is None:
        pytest.skip("aftermovie-editor binary not built")

    data_root = tmp_path / "data"
    monkeypatch.setattr(config, "data_dir", lambda: data_root)
    monkeypatch.setattr(state, "data_dir", lambda: data_root)

    clips_dir = tmp_path / "clips"
    clips_dir.mkdir()
    cori_mp4 = clips_dir / "GX010555.MP4"
    _write_synthetic_gopro_cori_mp4(cori_mp4, tilt_deg=35.0)

    with HybridRustSelectServer(clips_dir, port=0, rust_bin=rust_bin) as srv:
        base = srv.url.rstrip("/")
        code, eng = _http_json(f"{base}/api/engine")
        assert code == 200
        assert eng.get("horizon_lock") is True
        assert eng.get("rust_render_worker") is True

        q = urllib.parse.urlencode(
            {
                "path": str(cori_mp4.resolve()),
                "start": "0.0",
                "end": "1.8",
                "speed": "1.0",
                "stabilize": "horizon",
            }
        )
        code, curve = _http_json(f"{base}/api/preview/stabilize-curve?{q}")
        assert code == 200
        assert curve.get("source") == "gpmf_cori_horizon"
        assert curve.get("mode") == "horizon"
        frames = curve.get("frames") or []
        assert len(frames) >= 20
        mid_rad = float(frames[len(frames) // 2][2])
        assert mid_rad == pytest.approx(-math.radians(35.0), abs=0.1)


# ---- 2. Pure-Rust Parallel Final Render Worker ------------------------------

@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
def test_rust_render_plan_worker_and_python_fastpath(tmp_path: Path):
    from aftermovie.render.pipeline import ProgressEvent, render_plan_rust_fastpath
    from aftermovie.select.server import find_rust_editor_binary

    rust_bin = find_rust_editor_binary()
    if rust_bin is None:
        pytest.skip("aftermovie-editor binary not built")

    clip_a = tmp_path / "a.mp4"
    clip_b = tmp_path / "b.mp4"
    song = tmp_path / "song.mp3"
    _make_sample_video(clip_a, dur_s=1.8, freq=440)
    _make_sample_video(clip_b, dur_s=1.8, freq=660)
    _make_sample_song(song, dur_s=4.0)

    plan = {
        "song": str(song),
        "song_start_s": 0.0,
        "audio_mix": "ducked",
        "entries": [
            {
                "source": str(clip_a),
                "start_s": 0.0,
                "end_s": 1.3,
                "out_duration_s": 1.3,
                "beat_time_s": 0.0,
                "speed": 1.0,
                "stabilize_mode": "off",
                "transition_in": {"kind": "cut", "duration_s": 0.0},
                "audio_spotlight": False,
            },
            {
                "source": str(clip_b),
                "start_s": 0.0,
                "end_s": 1.3,
                "out_duration_s": 1.3,
                "beat_time_s": 1.3,
                "speed": 1.0,
                "stabilize_mode": "off",
                "transition_in": {"kind": "crossfade", "duration_s": 0.25},
                "audio_spotlight": True,
            },
        ],
    }
    plan_path = tmp_path / "plan.json"
    plan_path.write_text(json.dumps(plan), encoding="utf-8")
    out_mp4 = tmp_path / "out_rust.mp4"

    events: list[ProgressEvent] = []
    ok = render_plan_rust_fastpath(
        plan_path,
        plan,
        out_mp4,
        lut=None,
        target_res="320x180",
        target_fps=25,
        aspect="16:9",
        audio_mix="ducked",
        max_workers=2,
        bitrate="1500k",
        progress_cb=events.append,
    )
    assert ok is True
    assert out_mp4.is_file()
    assert out_mp4.stat().st_size > 4096
    stages = {e.stage for e in events}
    assert {"prerender", "assemble", "mux"}.issubset(stages)


# ---- 3. Studio UI DOM & JS Contracts (Trim Handles, Beat Snap, Ducking, Presets) ----

def test_v013_studio_ui_contracts():
    repo = Path(__file__).resolve().parents[1]
    html = (repo / "src/aftermovie/select/static/index.html").read_text(encoding="utf-8")
    js = (repo / "src/aftermovie/select/static/app.js").read_text(encoding="utf-8")

    for snippet in (
        'id="qe-filmstrip-handle-l"',
        'id="qe-filmstrip-handle-r"',
        'id="live-beat-snap"',
        'id="live-meter-music"',
        'id="live-meter-clip"',
        'id="export-presets-bar"',
        'data-preset="reel"',
        'data-preset="youtube4k"',
        'data-preset="whatsapp"',
        'data-stab="horizon"',
        'value="horizon"',
    ):
        assert snippet in html, f"missing {snippet} in index.html"

    for js_tok in (
        "snapTimeToBeat",
        "EXPORT_PRESETS",
        "qeFilmstripHandleL",
        "qeFilmstripHandleR",
        "liveMeterMusic",
        "liveMeterClip",
        "rust_render",
        "scrollTileHorizontally",
    ):
        assert js_tok in js, f"missing {js_tok} in app.js"

    # Regression guard: playback must NEVER call tile.scrollIntoView (which scrolls the page vertically).
    assert "tile.scrollIntoView" not in js
    assert 'id="shortcuts-modal"' in html
    assert 'id="plan-sort-time-btn"' in html
    assert 'id="strict-chrono" type="checkbox" checked' in html
    assert "sort_chronological" in js
    assert "planSortTimeBtn" in js
    assert "stab-crop" in js
    css = (repo / "src/aftermovie/select/static/style.css").read_text(encoding="utf-8")
    assert "height: 100dvh;" in css
    assert "overflow: hidden;" in css
    assert "container-type: size;" in css


def test_sort_chronological_plan_op_reprobes_fresh_timestamps(tmp_path: Path):
    """v0.13.3: `sort_chronological` re-probes disk capture times (including GoPro
    GPMF GPSU) so an already-generated out-of-order plan snaps into exact
    chronological order with intra-clip start_s ascending."""
    from datetime import datetime, timezone
    import struct
    from aftermovie.select.plan_ops import apply_plan_ops

    def _box(kind: bytes, payload: bytes) -> bytes:
        return struct.pack(">I4s", 8 + len(payload), kind) + payload

    def _gopro_mp4(gpsu_str: bytes) -> bytes:
        gpmd = (
            b"DEVC\x00\x00\x00\x00"
            + b"GPSFL" + bytes([4, 0, 1]) + struct.pack(">I", 3)
            + b"GPSUU" + bytes([16, 0, 1]) + gpsu_str
        )
        ftyp = _box(b"ftyp", b"isom\x00\x00\x02\x00isom")
        off = len(ftyp) + 8
        mdat = _box(b"mdat", gpmd)
        stsd = _box(b"stsd", b"\x00\x00\x00\x00\x00\x00\x00\x01\x00\x00\x00\x10gpmd\x00\x00\x00\x00")
        stsz = _box(b"stsz", struct.pack(">IIII", 0, 0, 1, len(gpmd)))
        stco = _box(b"stco", struct.pack(">III", 0, 1, off))
        moov = _box(b"moov", _box(b"trak", _box(b"mdia", _box(b"minf", _box(b"stbl", stsd + stsz + stco)))))
        return ftyp + mdat + moov

    early_gp = tmp_path / "GX010001.MP4"
    late_gp = tmp_path / "GX010002.MP4"
    early_gp.write_bytes(_gopro_mp4(b"261202100000.000"))
    late_gp.write_bytes(_gopro_mp4(b"261202150000.000"))

    # Intentionally scrambled order AND wrong stale captured_at values.
    plan = {
        "entries": [
            {"source": str(late_gp), "start_s": 0.0, "end_s": 2.0, "out_duration_s": 2.0, "captured_at": 100.0},
            {"source": str(early_gp), "start_s": 12.0, "end_s": 14.0, "out_duration_s": 2.0, "captured_at": 999.0},
            {"source": str(early_gp), "start_s": 2.0, "end_s": 4.0, "out_duration_s": 2.0, "captured_at": 999.0},
        ],
    }
    updated = apply_plan_ops(
        plan,
        [{"op": "sort_chronological"}],
        catalog_lookup=lambda: ([], {}),
        list_sources=lambda: [],
    )
    entries = updated["entries"]
    assert [(e["source"], e["start_s"]) for e in entries] == [
        (str(early_gp), 2.0),
        (str(early_gp), 12.0),
        (str(late_gp), 0.0),
    ]
    assert entries[0]["captured_at"] == datetime(2026, 12, 2, 10, 0, 0, tzinfo=timezone.utc).timestamp()
    assert entries[2]["captured_at"] == datetime(2026, 12, 2, 15, 0, 0, tzinfo=timezone.utc).timestamp()
