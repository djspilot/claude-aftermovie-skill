"""Tests for v0.9.0: Rust Editor Server, 6 Select Editor studio upgrades, and NaN audio fix."""
from __future__ import annotations

import json
import shutil
import struct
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
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw)
        except Exception:
            payload = {"raw": raw}
        return e.code, payload


def _http_bytes(url: str, *, headers: dict[str, str] | None = None) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, {k.lower(): v for k, v in e.headers.items()}, e.read()


def _write_synthetic_gopro_hdr_mp4(path: Path) -> None:
    """Create a tiny valid-box MP4 containing mdat + moov(mvhd + udta(HMMT + colr HLG))."""
    buf = bytearray()
    # ftyp box
    ftyp = b"isom\x00\x00\x02\x00isommp41"
    buf += struct.pack(">I4s", 8 + len(ftyp), b"ftyp") + ftyp
    # mdat box (256 bytes payload)
    buf += struct.pack(">I4s", 8 + 256, b"mdat") + (b"\xAB" * 256)

    # mvhd v0 (timescale=1000, duration=9500 -> 9.5s)
    mvhd_body = bytes(12) + struct.pack(">II", 1000, 9500)
    mvhd = struct.pack(">I4s", 8 + len(mvhd_body), b"mvhd") + mvhd_body

    # GoPro HMMT box (1 hilight tag at 3000 ms)
    hmmt = struct.pack(">I4sII", 16, b"HMMT", 1, 3000)

    # ISO BMFF colr box (nclx, BT.2020=9, HLG transfer=18, matrix=9)
    colr = struct.pack(">I4s4sHHH", 18, b"colr", b"nclx", 9, 18, 9)

    udta = struct.pack(">I4s", 8 + len(hmmt) + len(colr), b"udta") + hmmt + colr
    moov = struct.pack(">I4s", 8 + len(mvhd) + len(udta), b"moov") + mvhd + udta
    buf += moov
    path.write_bytes(bytes(buf))


def _seed_plan(clips_dir: Path, song: Path) -> dict:
    from aftermovie.repos import catalog_repo, plan_repo

    cid = catalog_repo.id_for(clips_dir)
    plan = {
        "song": str(song),
        "song_start_s": 0.0,
        "target_length_s": 6.0,
        "aspect": "16:9",
        "_aftermovie": {"catalog_id": cid, "plan_id": "v09-test-plan"},
        "entries": [
            {
                "source": str((clips_dir / "clip_a.mp4").resolve()),
                "start_s": 1.0,
                "end_s": 3.0,
                "out_duration_s": 2.0,
                "beat_time_s": 0.0,
                "speed": 1.0,
                "speed_start": 1.0,
                "speed_end": 1.0,
                "score": 8.0,
                "audio_interest": 0.3,
                "reasons": ["motion_peak"],
                "components": {"motion": 2.0},
                "transition_in": {"kind": "cut", "duration_s": 0.0},
            },
            {
                "source": str((clips_dir / "clip_b.mp4").resolve()),
                "start_s": 0.5,
                "end_s": 2.5,
                "out_duration_s": 2.0,
                "beat_time_s": 2.0,
                "speed": 1.0,
                "speed_start": 1.0,
                "speed_end": 1.0,
                "score": 6.5,
                "audio_interest": 0.4,
                "reasons": ["audio_peak"],
                "components": {"audio_peak": 1.5},
                "transition_in": {"kind": "crossfade", "duration_s": 0.3},
            },
        ],
    }
    plan_repo.save_raw("v09-test-plan", plan)
    return plan


# ---- 1. NaN volume guard fix ------------------------------------------------

def test_music_spotlight_dip_filter_guards_nan_timestamps():
    from aftermovie.render.audio_mix import music_spotlight_dip_filter

    expr = music_spotlight_dip_filter([
        {"beat_time_s": 2.0, "out_duration_s": 2.5, "audio_spotlight": True},
        {"beat_time_s": 10.0, "out_duration_s": 2.0, "audio_spotlight": True},
    ])
    assert expr
    assert "if(isnan(t),1," in expr
    assert "eval=frame" in expr
    assert music_spotlight_dip_filter([]) == ""


# ---- 2. SelectionService v0.9.0 edit ops + Undo/Redo ------------------------

def test_plan_edit_ops_and_undo_redo(
    tmp_path: Path, fixtures_dir: Path, tone: Path, monkeypatch: pytest.MonkeyPatch,
):
    from aftermovie import config, state
    from aftermovie.select.service import SelectionService

    data_root = tmp_path / "_data"
    monkeypatch.setattr(config, "data_dir", lambda: data_root)
    monkeypatch.setattr(state, "data_dir", lambda: data_root)

    clips_dir = tmp_path / "clips"
    clips_dir.mkdir()
    for name in ("clip_a.mp4", "clip_b.mp4", "clip_c.mp4"):
        shutil.copy(fixtures_dir / name, clips_dir / name)
    song = clips_dir / "track.wav"
    shutil.copy(tone, song)
    _seed_plan(clips_dir, song)

    svc = SelectionService(clips_dir, song_default=song)
    assert svc.history_state() == {"can_undo": False, "can_redo": False}

    # Slip window forward +0.5s
    p1 = svc.edit_plan([{"op": "slip", "index": 0, "delta_s": 0.5}])
    assert p1["entries"][0]["start_s"] == pytest.approx(1.5, abs=1e-3)
    assert p1["entries"][0]["end_s"] == pytest.approx(3.5, abs=1e-3)
    assert svc.history_state() == {"can_undo": True, "can_redo": False}

    # Slow-mo 0.5x
    p2 = svc.edit_plan([{"op": "set_speed", "index": 0, "speed": 0.5}])
    assert p2["entries"][0]["speed"] == pytest.approx(0.5)
    assert p2["entries"][0]["speed_start"] == pytest.approx(0.5)

    # Toggle Audio Spotlight
    p3 = svc.edit_plan([{"op": "toggle_spotlight", "index": 0}])
    assert p3["entries"][0]["audio_spotlight"] is True

    # Swap cut 1 -> should pick unused clip_c.mp4
    p4 = svc.edit_plan([{"op": "swap", "index": 1}])
    assert Path(p4["entries"][1]["source"]).name == "clip_c.mp4"

    # Insert clip_b.mp4 manually
    p5 = svc.edit_plan([{"op": "insert_clip", "source": str((clips_dir / "clip_b.mp4").resolve())}])
    assert len(p5["entries"]) == 3
    assert Path(p5["entries"][-1]["source"]).name == "clip_b.mp4"

    # Update live Titles & Chapters
    p6 = svc.edit_plan([{
        "op": "set_titles",
        "title_text": "Gran Canaria",
        "subtitle": "DEC 1-5, 2026",
        "outro_text": "See you next summer",
        "chapters": True,
    }])
    intro_card = next(c for c in p6["titles"] if c["kind"] == "intro")
    outro_card = next(c for c in p6["titles"] if c["kind"] == "outro")
    assert intro_card["text"] == "Gran Canaria"
    assert intro_card["subtitle"] == "DEC 1-5, 2026"
    assert outro_card["text"] == "See you next summer"

    # Undo & Redo
    undone = svc.undo_plan()
    assert not any(c.get("text") == "Gran Canaria" for c in (undone.get("titles") or []))
    assert svc.history_state()["can_redo"] is True

    redone = svc.redo_plan()
    assert any(c.get("text") == "Gran Canaria" for c in (redone.get("titles") or []))
    assert svc.history_state()["can_redo"] is False


# ---- 3. Python SelectServer Range clip streaming & Undo/Redo HTTP -----------

def test_python_server_clip_range_and_undo_endpoints(
    tmp_path: Path, fixtures_dir: Path, tone: Path, monkeypatch: pytest.MonkeyPatch,
):
    from aftermovie import config, state
    from aftermovie.select.server import SelectServer

    data_root = tmp_path / "_data"
    monkeypatch.setattr(config, "data_dir", lambda: data_root)
    monkeypatch.setattr(state, "data_dir", lambda: data_root)

    clips_dir = tmp_path / "clips"
    clips_dir.mkdir()
    for name in ("clip_a.mp4", "clip_b.mp4", "clip_c.mp4"):
        shutil.copy(fixtures_dir / name, clips_dir / name)
    song = clips_dir / "track.wav"
    shutil.copy(tone, song)
    _seed_plan(clips_dir, song)

    outside = tmp_path / "secret.mp4"
    outside.write_bytes(b"SECRET_DATA")

    with SelectServer(clips_dir, port=0, song=song) as srv:
        code, eng = _http_json(f"{srv.url}api/engine")
        assert code == 200
        assert eng["engine"] == "python"

        clip_a = (clips_dir / "clip_a.mp4").resolve()
        q = urllib.parse.urlencode({"path": str(clip_a)})
        st, hdrs, chunk = _http_bytes(
            f"{srv.url}api/media/clip?{q}",
            headers={"Range": "bytes=0-31"},
        )
        assert st == 206
        assert len(chunk) == 32
        assert chunk == clip_a.read_bytes()[:32]
        assert hdrs.get("accept-ranges") == "bytes"

        # Path traversal outside clips_root MUST be rejected with 403
        q_bad = urllib.parse.urlencode({"path": str(outside)})
        st_bad, _, _ = _http_bytes(f"{srv.url}api/media/clip?{q_bad}")
        assert st_bad == 403

        # Plan edit + undo + redo over HTTP
        code, edited = _http_json(
            f"{srv.url}api/plan/edit",
            method="POST",
            body={"ops": [{"op": "set_speed", "index": 0, "speed": 0.5}]},
        )
        assert code == 200
        assert edited["entries"][0]["speed"] == pytest.approx(0.5)
        assert edited["_history"]["can_undo"] is True

        code, undone = _http_json(f"{srv.url}api/plan/undo", method="POST", body={})
        assert code == 200
        assert undone["entries"][0]["speed"] == pytest.approx(1.0)
        assert undone["_history"]["can_redo"] is True

        code, redone = _http_json(f"{srv.url}api/plan/redo", method="POST", body={})
        assert code == 200
        assert redone["entries"][0]["speed"] == pytest.approx(0.5)


# ---- 4. End-to-End Live Hybrid Rust Editor Server ---------------------------

def test_hybrid_rust_editor_end_to_end(
    tmp_path: Path, fixtures_dir: Path, tone: Path, monkeypatch: pytest.MonkeyPatch,
):
    from aftermovie import config, state
    from aftermovie.select.server import HybridRustSelectServer, find_rust_editor_binary

    rust_bin = find_rust_editor_binary()
    if rust_bin is None:
        pytest.skip("Rust aftermovie-editor binary not built in this environment")

    data_root = tmp_path / "_data"
    monkeypatch.setattr(config, "data_dir", lambda: data_root)
    monkeypatch.setattr(state, "data_dir", lambda: data_root)

    clips_dir = tmp_path / "clips"
    clips_dir.mkdir()
    for name in ("clip_a.mp4", "clip_b.mp4", "clip_c.mp4"):
        shutil.copy(fixtures_dir / name, clips_dir / name)
    gopro_hdr = clips_dir / "GX010099.MP4"
    _write_synthetic_gopro_hdr_mp4(gopro_hdr)

    song = clips_dir / "track.wav"
    shutil.copy(tone, song)
    _seed_plan(clips_dir, song)

    outside = tmp_path / "outside.mp4"
    outside.write_bytes(b"NOPE")

    with HybridRustSelectServer(clips_dir, port=0, song=song, rust_bin=rust_bin) as srv:
        # 1. Native Rust engine identity
        code, eng = _http_json(f"{srv.url}api/engine")
        assert code == 200
        assert eng["engine"] == "rust"

        # 2. Native Rust parallel /api/sources with pure-Rust MP4 HMMT + HDR + mvhd probe!
        code, rows = _http_json(f"{srv.url}api/sources")
        assert code == 200
        by_name = {r["name"]: r for r in rows}
        assert "GX010099.MP4" in by_name
        gp = by_name["GX010099.MP4"]
        assert gp["has_hilight"] is True
        assert gp["is_hdr"] is True
        assert gp["duration_s"] == pytest.approx(9.5, abs=0.05)
        assert by_name["clip_a.mp4"]["in_plan"] is True
        assert by_name["clip_c.mp4"]["in_plan"] is False

        # 3. Native Rust async HTTP 206 Range streaming + containment guard
        q = urllib.parse.urlencode({"path": str(gopro_hdr.resolve())})
        st, hdrs, chunk = _http_bytes(
            f"{srv.url}api/media/clip?{q}",
            headers={"Range": "bytes=0-31"},
        )
        assert st == 206
        assert len(chunk) == 32
        assert chunk == gopro_hdr.read_bytes()[:32]
        assert hdrs.get("accept-ranges") == "bytes"

        q_bad = urllib.parse.urlencode({"path": str(outside.resolve())})
        st_bad, _, _ = _http_bytes(f"{srv.url}api/media/clip?{q_bad}")
        assert st_bad == 403

        # 4. Native Rust selection sidecar + loopback CSRF Origin guard
        code_evil, _ = _http_json(
            f"{srv.url}api/selection",
            method="POST",
            body={"excluded": []},
            headers={"Origin": "http://localhost.evil.com"},
        )
        assert code_evil == 403

        code_ok, saved = _http_json(
            f"{srv.url}api/selection",
            method="POST",
            body={"excluded": [str((clips_dir / "clip_c.mp4").resolve())]},
            headers={"Origin": "http://127.0.0.1:8765"},
        )
        assert code_ok == 200
        assert saved["n_excluded"] == 1
        assert (clips_dir / ".aftermovie-selection.json").is_file()

        # 5. Proxied Python plan edit + undo over Rust loopback proxy
        code, edited = _http_json(
            f"{srv.url}api/plan/edit",
            method="POST",
            body={"ops": [
                {"op": "slip", "index": 0, "delta_s": 0.5},
                {"op": "toggle_spotlight", "index": 0},
            ]},
        )
        assert code == 200
        assert edited["entries"][0]["start_s"] == pytest.approx(1.5, abs=1e-3)
        assert edited["entries"][0]["audio_spotlight"] is True

        code, undone = _http_json(f"{srv.url}api/plan/undo", method="POST", body={})
        assert code == 200
        assert undone["entries"][0]["start_s"] == pytest.approx(1.0, abs=1e-3)


# ---- 5. Static frontend contract checks for all 6 v0.9.0 features -----------

def test_v09_editor_frontend_wiring():
    static_dir = Path(__file__).resolve().parent.parent / "src" / "aftermovie" / "select" / "static"
    html = (static_dir / "index.html").read_text(encoding="utf-8")
    js = (static_dir / "app.js").read_text(encoding="utf-8")
    css = (static_dir / "style.css").read_text(encoding="utf-8")

    for hook in (
        'id="engine-badge"',
        'data-filter="not_in_plan"',
        'id="plan-undo-btn"',
        'id="plan-redo-btn"',
        'id="plan-multi-aspect"',
        'id="plan-titles-bar"',
        'id="plan-title-text"',
        'id="plan-chapters-check"',
        'id="plan-apply-titles-btn"',
        'class="pref-btn pref-add-plan',
    ):
        assert hook in html, f"index.html missing {hook}"

    for symbol in (
        "loadEngineInfo",
        "/api/engine",
        "/api/media/clip",
        "/api/plan/undo",
        "/api/plan/redo",
        "undoPlan",
        "redoPlan",
        "applyPlanTitles",
        "syncPlayingPlanTile",
        "toggle_spotlight",
        "set_speed",
        "insert_clip",
        "multi_aspect",
    ):
        assert symbol in js, f"app.js missing {symbol}"

    for rule in (
        ".engine-badge.is-rust",
        ".inspector-video",
        ".plan-tile.is-playing",
        ".plan-titles-bar",
        ".cell-badges",
    ):
        assert rule in css, f"style.css missing {rule}"
