"""Tests for v0.12.0:
1. Pure-Rust HyperSmooth for final renders (`aftermovie-editor stabilize` CLI + `stabilize.py`)
2. Pure-Rust GoPro GPMF GYRO stabilization (`gpmf_gyro.rs` + `/api/preview/stabilize-curve`)
3. Live GPU 3D-LUT (`.cube`) preview (`/api/lut/<name>` Rust & Python parity + WebGL canvas DOM)
4. Sub-ms Rust Plan Engine (`plan_engine.rs`) + `split` + 8-frame filmstrip + 60ms song waveform
5. Prebuilt Rust release workflow & `scripts/setup.sh`
6. Modularized `plan_ops.py` & `dedup.py`
"""
from __future__ import annotations

import json
import shutil
import struct
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import pytest


def _http_json(url: str, *, method: str = "GET", body: dict | None = None,
               headers: dict[str, str] | None = None) -> tuple[int, dict | list]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req_headers = {"Content-Type": "application/json"} if body is not None else {}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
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


def _http_bytes(url: str) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, {k.lower(): v for k, v in e.headers.items()}, e.read()


def _make_sample_video(path: Path, dur_s: float = 2.0) -> None:
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", f"testsrc2=size=320x180:rate=25:duration={dur_s}",
            "-f", "lavfi", "-i", f"sine=frequency=440:duration={dur_s}",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-shortest",
            str(path),
        ],
        check=True,
    )


def _make_sample_song(path: Path, dur_s: float = 4.0) -> None:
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


def _write_synthetic_gopro_gyro_mp4(path: Path) -> None:
    """Build a minimal MP4 with a valid `gpmd` track containing 3 seconds of 100 Hz GYRO data."""
    import math

    samples: list[bytes] = []
    for sec in range(3):
        scal = _klv(b"SCAL", b"s", 2, 1, struct.pack(">h", 100))
        gyro_bytes = bytearray()
        for k in range(100):
            t = sec + k / 100.0
            rx = int(round(math.sin(2.0 * math.pi * 3.0 * t) * 20.0))
            ry = int(round(math.cos(2.0 * math.pi * 2.5 * t) * 15.0))
            rz = int(round(math.sin(2.0 * math.pi * 4.0 * t) * 30.0))
            gyro_bytes += struct.pack(">hhh", rx, ry, rz)
        gyro = _klv(b"GYRO", b"s", 6, 100, bytes(gyro_bytes))
        strm = _klv(b"STRM", b"\x00", 1, len(scal) + len(gyro), scal + gyro)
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

    mdhd = _box(b"mdhd", bytes(12) + struct.pack(">II", 1000, 3000) + bytes(4))
    hdlr = _box(b"hdlr", bytes(8) + b"meta" + bytes(12) + b"GoPro MET\x00")
    stsd = _box(b"stsd", struct.pack(">II", 0, 1) + _box(b"gpmd", bytes(8)))
    stts = _box(b"stts", struct.pack(">IIII", 0, 1, 3, 1000))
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
    mvhd = _box(b"mvhd", bytes(12) + struct.pack(">II", 1000, 3000))
    moov = _box(b"moov", mvhd + trak)
    path.write_bytes(ftyp + mdat + moov)


# ---- 1. Pure-Rust HyperSmooth CLI + stabilize.py integration ----------------

@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
def test_rust_stabilizer_cli_and_python_fastpath(tmp_path: Path):
    from aftermovie.render.stabilize import (
        _find_rust_stabilizer,
        hypersmooth_available,
        stabilize_video_hypersmooth,
    )

    rust_bin = _find_rust_stabilizer()
    if rust_bin is None:
        pytest.skip("aftermovie-editor release binary not built")

    assert hypersmooth_available() is True
    src = tmp_path / "shaky.mp4"
    out = tmp_path / "smooth.mp4"
    _make_sample_video(src, dur_s=1.6)

    ok = stabilize_video_hypersmooth(
        src,
        out,
        start_s=0.0,
        duration_s=1.2,
        mode="quik",
        target_w=320,
        target_h=180,
        target_fps=25,
    )
    assert ok is True
    assert out.is_file()
    assert out.stat().st_size > 1024


# ---- 2. Extracted Python modules (`plan_ops` + `dedup`) ---------------------

def test_plan_ops_split_and_trim_parity():
    from aftermovie.select.plan_ops import apply_plan_ops

    plan = {
        "entries": [
            {
                "source": "/tmp/a.mp4",
                "start_s": 0.0,
                "end_s": 4.0,
                "out_duration_s": 4.0,
                "speed": 1.0,
                "beat_time_s": 0.0,
                "transition_in": {"kind": "cut", "duration_s": 0.0},
            }
        ]
    }
    res = apply_plan_ops(
        plan,
        [{"op": "split", "index": 0, "at_offset_s": 1.5}],
        catalog_lookup=lambda: (None, {}),
        list_sources=lambda: [],
    )
    assert len(res["entries"]) == 2
    assert res["entries"][0]["out_duration_s"] == pytest.approx(1.5, abs=0.02)
    assert res["entries"][1]["out_duration_s"] == pytest.approx(2.5, abs=0.02)
    assert res["entries"][0]["end_s"] == pytest.approx(1.5, abs=0.02)
    assert res["entries"][1]["start_s"] == pytest.approx(1.5, abs=0.02)

    trimmed = apply_plan_ops(
        res,
        [{"op": "trim", "index": 0, "delta_s": 0.5}],
        catalog_lookup=lambda: (None, {}),
        list_sources=lambda: [],
    )
    assert trimmed["entries"][0]["out_duration_s"] == pytest.approx(2.0, abs=0.02)


def test_dedup_module_reexports_preserved_in_scorer():
    from aftermovie.score import dedup, scorer

    assert scorer.SEMANTIC_DUP_COSINE == dedup.SEMANTIC_DUP_COSINE
    assert callable(scorer._suppress_visual_duplicates)
    assert callable(scorer._suppress_semantic_duplicates)
    assert callable(scorer._suppress_bursts)
    assert callable(scorer._keep_best_per_group)
    assert callable(scorer._source_captured_at)


# ---- 3. Live Rust Hybrid Server v0.12 Endpoints -----------------------------

@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
def test_rust_hybrid_server_v012_endpoints(tmp_path: Path, monkeypatch):
    from aftermovie import config, state
    from aftermovie.repos import catalog_repo, plan_repo
    from aftermovie.select.server import HybridRustSelectServer, find_rust_editor_binary

    rust_bin = find_rust_editor_binary()
    if rust_bin is None:
        pytest.skip("aftermovie-editor binary not built")

    data_root = tmp_path / "data"
    monkeypatch.setattr(config, "data_dir", lambda: data_root)
    monkeypatch.setattr(state, "data_dir", lambda: data_root)
    clips_dir = tmp_path / "clips"
    clips_dir.mkdir()
    clip = clips_dir / "clip_a.mp4"
    _make_sample_video(clip, dur_s=2.5)
    gopro_gyro = clips_dir / "GX010099.MP4"
    _write_synthetic_gopro_gyro_mp4(gopro_gyro)
    song = tmp_path / "track.mp3"
    _make_sample_song(song, dur_s=3.5)

    # Seed an active plan on disk so Rust hydrates it immediately.
    cid = catalog_repo.id_for(clips_dir)
    plan_repo.save_raw(
        "v012-plan",
        {
            "song": str(song),
            "song_start_s": 0.0,
            "target_length_s": 2.4,
            "aspect": "16:9",
            "_aftermovie": {"catalog_id": cid, "plan_id": "v012-plan"},
            "entries": [
                {
                    "source": str(clip.resolve()),
                    "start_s": 0.0,
                    "end_s": 2.4,
                    "out_duration_s": 2.4,
                    "beat_time_s": 0.0,
                    "speed": 1.0,
                    "speed_start": 1.0,
                    "speed_end": 1.0,
                    "score": 8.0,
                    "transition_in": {"kind": "cut", "duration_s": 0.0},
                }
            ],
        },
    )

    with HybridRustSelectServer(clips_dir, port=0, song=song, rust_bin=rust_bin) as srv:
        base = srv.url.rstrip("/")

        # 1. /api/engine exposes v0.12 feature flags
        code, eng = _http_json(f"{base}/api/engine")
        assert code == 200
        assert eng["engine"] == "rust"
        assert eng["gpmf_gyro"] is True
        assert eng["rust_plan_engine"] is True
        assert eng["live_lut"] is True
        assert eng["filmstrip"] is True
        assert eng["waveform"] is True

        # 2. /api/lut/cinematic serves parsed 17x17x17 Adobe 3D LUT
        code, lut = _http_json(f"{base}/api/lut/cinematic")
        assert code == 200
        assert lut["name"] == "cinematic"
        assert lut["size"] == 17
        assert len(lut["data"]) == 17 * 17 * 17 * 3

        # 3. /api/media/waveform extracts normalized peaks
        code, wf = _http_json(f"{base}/api/media/waveform?buckets=128")
        assert code == 200
        assert len(wf["peaks"]) == 128
        assert wf["duration_s"] > 2.5

        # 4. /api/media/filmstrip builds valid 8-frame JPEG contact strip
        q = urllib.parse.urlencode({"path": str(clip.resolve()), "duration": "2.5"})
        code, hdrs, raw = _http_bytes(f"{base}/api/media/filmstrip?{q}")
        assert code == 200
        assert "image/jpeg" in hdrs.get("content-type", "")
        assert raw[:2] == b"\xff\xd8"

        # 5. /api/preview/stabilize-curve uses pure-Rust GPMF GYRO fast-path on GoPro MP4!
        gq = urllib.parse.urlencode(
            {
                "path": str(gopro_gyro.resolve()),
                "start": "0.0",
                "end": "2.0",
                "speed": "1.0",
                "stabilize": "quik",
            }
        )
        code, curve = _http_json(f"{base}/api/preview/stabilize-curve?{gq}")
        assert code == 200
        assert curve.get("source") == "gpmf_gyro"
        assert len(curve.get("frames") or []) >= 20

        # 6. Native Rust Plan Engine: split + undo + redo + atomic disk persistence
        code, split_plan = _http_json(
            f"{base}/api/plan/edit",
            method="POST",
            body={"ops": [{"op": "split", "index": 0, "at_offset_s": 1.0}]},
        )
        assert code == 200
        assert split_plan.get("_engine") == "rust"
        assert len(split_plan["entries"]) == 2
        assert split_plan["_history"]["can_undo"] is True

        code, undone = _http_json(f"{base}/api/plan/undo", method="POST", body={})
        assert code == 200
        assert len(undone["entries"]) == 1
        assert undone["_history"]["can_redo"] is True

        code, redone = _http_json(f"{base}/api/plan/redo", method="POST", body={})
        assert code == 200
        assert len(redone["entries"]) == 2


# ---- 4. Clean White Studio UI v0.12 DOM & Release Workflow Contracts --------

def test_v012_studio_dom_and_release_workflow_present():
    repo = Path(__file__).resolve().parents[1]
    html = (repo / "src/aftermovie/select/static/index.html").read_text(encoding="utf-8")
    js = (repo / "src/aftermovie/select/static/app.js").read_text(encoding="utf-8")
    wf = (repo / ".github/workflows/release.yml").read_text(encoding="utf-8")

    for dom_id in (
        'id="live-lut-canvas"',
        'id="live-lut-enabled"',
        'id="live-scrubber-waveform"',
        'id="qe-filmstrip-wrap"',
        'id="qe-filmstrip"',
        'id="qe-split"',
    ):
        assert dom_id in html, f"missing {dom_id} in index.html"

    assert "/api/lut/" in js
    assert "/api/media/waveform" in js
    assert "/api/media/filmstrip" in js
    assert '"split"' in js
    assert "aftermovie-editor-macos-arm64" in wf
    assert "aftermovie-editor-linux-x86_64" in wf
