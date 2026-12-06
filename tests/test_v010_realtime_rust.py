"""Tests for v0.10.0: Rust Realtime Plan Engine, H.264 Edit-Proxies, Filmstrips, Waveforms & Dual-Deck Monitor."""
from __future__ import annotations

import json
import shutil
import time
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


def _http_bytes(url: str, *, headers: dict[str, str] | None = None) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, {k.lower(): v for k, v in e.headers.items()}, e.read()


def _seed_plan(clips_dir: Path, song: Path) -> str:
    from aftermovie.repos import catalog_repo, plan_repo

    cid = catalog_repo.id_for(clips_dir)
    plan_id = "v010-realtime-plan"
    plan_repo.save_raw(
        plan_id,
        {
            "song": str(song),
            "song_start_s": 0.0,
            "target_length_s": 4.0,
            "aspect": "16:9",
            "_aftermovie": {"catalog_id": cid, "plan_id": plan_id},
            "entries": [
                {
                    "source": str((clips_dir / "clip_a.mp4").resolve()),
                    "start_s": 0.2,
                    "end_s": 2.2,
                    "out_duration_s": 2.0,
                    "beat_time_s": 0.0,
                    "speed": 1.0,
                    "speed_start": 1.0,
                    "speed_end": 1.0,
                    "score": 8.0,
                    "transition_in": {"kind": "cut", "duration_s": 0.0},
                },
                {
                    "source": str((clips_dir / "clip_b.mp4").resolve()),
                    "start_s": 0.0,
                    "end_s": 2.0,
                    "out_duration_s": 2.0,
                    "beat_time_s": 2.0,
                    "speed": 1.0,
                    "speed_start": 1.0,
                    "speed_end": 1.0,
                    "score": 6.5,
                    "transition_in": {"kind": "crossfade", "duration_s": 0.35},
                },
            ],
        },
    )
    return plan_id


def test_python_parity_trim_and_split_ops(
    tmp_path: Path, fixtures_dir: Path, tone: Path, monkeypatch: pytest.MonkeyPatch,
):
    from aftermovie import config, state
    from aftermovie.select.service import SelectionService

    data_root = tmp_path / "_data"
    monkeypatch.setattr(config, "data_dir", lambda: data_root)
    monkeypatch.setattr(state, "data_dir", lambda: data_root)

    clips_dir = tmp_path / "clips"
    clips_dir.mkdir()
    for name in ("clip_a.mp4", "clip_b.mp4"):
        shutil.copy(fixtures_dir / name, clips_dir / name)
    song = clips_dir / "track.wav"
    shutil.copy(tone, song)
    _seed_plan(clips_dir, song)

    svc = SelectionService(clips_dir, song_default=song)
    trimmed = svc.edit_plan([{"op": "trim", "index": 0, "start_s": 0.5, "end_s": 2.0}])
    assert trimmed["entries"][0]["start_s"] == pytest.approx(0.5, abs=1e-3)
    assert trimmed["entries"][0]["end_s"] == pytest.approx(2.0, abs=1e-3)
    assert trimmed["entries"][0]["out_duration_s"] == pytest.approx(1.5, abs=1e-3)
    assert trimmed["entries"][1]["beat_time_s"] == pytest.approx(1.5, abs=1e-3)

    split = svc.edit_plan([{"op": "split", "index": 0, "at_offset_s": 0.75}])
    assert len(split["entries"]) == 3
    assert split["entries"][0]["out_duration_s"] == pytest.approx(0.75, abs=1e-3)
    assert split["entries"][1]["beat_time_s"] == pytest.approx(0.75, abs=1e-3)
    assert split["entries"][2]["beat_time_s"] == pytest.approx(1.5, abs=1e-3)


def test_rust_realtime_plan_engine_proxies_filmstrip_and_waveform(
    tmp_path: Path, fixtures_dir: Path, tone: Path, monkeypatch: pytest.MonkeyPatch,
):
    from aftermovie import config, state
    from aftermovie.repos import plan_repo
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
    song = clips_dir / "track.wav"
    shutil.copy(tone, song)
    plan_id = _seed_plan(clips_dir, song)

    with HybridRustSelectServer(clips_dir, port=0, song=song, rust_bin=rust_bin) as srv:
        # 1. Verify v0.10 realtime Rust engine features
        code, eng = _http_json(f"{srv.url}api/engine")
        assert code == 200
        assert eng["engine"] == "rust"
        assert eng["realtime"] is True
        assert "h264_proxies" in eng["features"]

        # 2. Populate Rust sources cache & load plan into Rust RAM
        code, _ = _http_json(f"{srv.url}api/sources")
        assert code == 200
        code, plan = _http_json(f"{srv.url}api/plan")
        assert code == 200
        assert plan["_engine"] == "rust"

        # 3. Native Rust realtime trim + split + undo/redo (<1ms) + atomic disk persistence
        code, trimmed = _http_json(
            f"{srv.url}api/plan/edit",
            method="POST",
            body={"ops": [{"op": "trim", "index": 0, "start_s": 0.4, "end_s": 1.9}]},
        )
        assert code == 200
        assert trimmed["_engine"] == "rust"
        assert trimmed["entries"][0]["out_duration_s"] == pytest.approx(1.5, abs=1e-3)
        assert trimmed["entries"][1]["beat_time_s"] == pytest.approx(1.5, abs=1e-3)

        code, split = _http_json(
            f"{srv.url}api/plan/edit",
            method="POST",
            body={"ops": [{"op": "split", "index": 0, "at_offset_s": 0.7}]},
        )
        assert code == 200
        assert len(split["entries"]) == 3
        assert split["_history"]["can_undo"] is True

        # Verify Python plan_repo on disk immediately sees Rust's atomically persisted plan!
        disk_plan = plan_repo.load(plan_id)
        assert len(disk_plan["entries"]) == 3

        code, undone = _http_json(f"{srv.url}api/plan/undo", method="POST", body={})
        assert code == 200
        assert len(undone["entries"]) == 2
        assert undone["_engine"] == "rust"
        assert undone["_history"]["can_redo"] is True

        # 4. Warm H.264 edit-proxies and verify 206 Partial Content proxy streaming!
        code, warm = _http_json(f"{srv.url}api/proxies/warm", method="POST", body={})
        assert code == 200
        assert warm["total"] == 2

        deadline = time.monotonic() + 20.0
        ready = 0
        while time.monotonic() < deadline:
            code, st = _http_json(f"{srv.url}api/proxies/status")
            assert code == 200
            ready = st["ready"]
            if ready >= st["total"] and st["total"] >= 2:
                break
            time.sleep(0.15)
        assert ready >= 2, "Rust H.264 edit proxies did not finish warming in time"

        clip_a = (clips_dir / "clip_a.mp4").resolve()
        q = urllib.parse.urlencode({"path": str(clip_a)})
        st_code, hdrs, chunk = _http_bytes(
            f"{srv.url}api/media/proxy?{q}",
            headers={"Range": "bytes=0-63"},
        )
        assert st_code == 206
        assert len(chunk) == 64
        assert hdrs.get("x-aftermovie-media") == "proxy"

        # 5. Native Rust 8-frame JPEG filmstrip contact strip
        st_code, hdrs, jpg = _http_bytes(f"{srv.url}api/media/filmstrip?{q}")
        assert st_code == 200
        assert hdrs.get("content-type") == "image/jpeg"
        assert jpg[:2] == b"\xff\xd8"  # valid JPEG SOI marker

        # 6. Native Rust fast waveform peak extractor
        code, wf = _http_json(f"{srv.url}api/media/waveform?buckets=120")
        assert code == 200
        assert wf["duration_s"] > 0
        assert len(wf["peaks"]) == 120
        assert max(wf["peaks"]) == pytest.approx(1.0, abs=0.02)


def test_v010_program_monitor_frontend_wiring():
    static_dir = Path(__file__).resolve().parent.parent / "src" / "aftermovie" / "select" / "static"
    html = (static_dir / "index.html").read_text(encoding="utf-8")
    js = (static_dir / "app.js").read_text(encoding="utf-8")
    css = (static_dir / "style.css").read_text(encoding="utf-8")

    for hook in (
        'id="program-monitor"',
        'id="deck-a"',
        'id="deck-b"',
        'id="deck-still"',
        'id="deck-title-overlay"',
        'id="monitor-play-btn"',
        'id="monitor-split-btn"',
        'id="monitor-waveform"',
        'id="monitor-proxy-status"',
    ):
        assert hook in html, f"index.html missing {hook}"

    for sym in (
        "refreshProgramMonitor",
        "activateMonitorCut",
        "preloadNextMonitorDeck",
        "splitAtMonitorPlayhead",
        "loadMonitorWaveform",
        "scheduleProxyStatusPoll",
        "/api/media/proxy",
        "/api/media/filmstrip",
        "/api/media/waveform",
        "/api/proxies/warm",
        "/api/proxies/status",
    ):
        assert sym in js, f"app.js missing {sym}"

    for rule in (
        ".program-monitor",
        ".monitor-deck.tr-crossfade",
        ".monitor-deck.tr-whip",
        ".inspector-filmstrip",
    ):
        assert rule in css, f"style.css missing {rule}"
