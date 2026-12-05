"""End-to-end browser tests for `aftermovie select` via Playwright.

Automatically skipped when `playwright` is not installed (so standard unit-test
environments stay lightweight), and executed in full in the GitHub Actions
`e2e-browser` job against headless Chromium.
"""
from __future__ import annotations

import shutil
from pathlib import Path

import pytest

playwright_sync = pytest.importorskip("playwright.sync_api")


def test_select_gui_e2e_workflow(
    tmp_path: Path, fixtures_dir: Path, tone: Path, monkeypatch: pytest.MonkeyPatch,
):
    from aftermovie import config, state
    from aftermovie.repos import catalog_repo, plan_repo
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

    # Seed a 3-entry plan so the E2E test exercises Plan timeline rendering,
    # drag-and-drop reordering, inspector, and transition editing deterministically.
    cid = catalog_repo.id_for(clips_dir)
    plan_repo.save_raw(
        "e2e-plan-1",
        {
            "song": str(song),
            "song_start_s": 0.0,
            "target_length_s": 6.0,
            "_aftermovie": {"catalog_id": cid, "plan_id": "e2e-plan-1"},
            "entries": [
                {
                    "source": str((clips_dir / "clip_a.mp4").resolve()),
                    "start_s": 0.0,
                    "end_s": 2.0,
                    "out_duration_s": 2.0,
                    "beat_time_s": 0.0,
                    "score": 8.4,
                    "reasons": ["motion_peak"],
                    "components": {"motion": 1.4, "audio": 0.6, "hilight_tag": 6.4},
                    "transition_in": {"kind": "cut", "duration_s": 0.0},
                },
                {
                    "source": str((clips_dir / "clip_b.mp4").resolve()),
                    "start_s": 0.0,
                    "end_s": 2.0,
                    "out_duration_s": 2.0,
                    "beat_time_s": 2.0,
                    "score": 5.2,
                    "reasons": ["audio_peak"],
                    "components": {"motion": 1.0, "audio_peak": 1.5},
                    "transition_in": {"kind": "crossfade", "duration_s": 0.35},
                },
                {
                    "source": str((clips_dir / "clip_c.mp4").resolve()),
                    "start_s": 0.0,
                    "end_s": 2.0,
                    "out_duration_s": 2.0,
                    "beat_time_s": 4.0,
                    "score": 4.1,
                    "reasons": ["motion_peak"],
                    "components": {"motion": 1.1},
                    "transition_in": {"kind": "cut", "duration_s": 0.0},
                },
            ],
        },
    )

    page_errors: list[str] = []

    with SelectServer(clips_dir, port=0, song=song) as server:
        with playwright_sync.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 1280, "height": 900})
                page.on("pageerror", lambda err: page_errors.append(str(err)))

                page.goto(server.url, wait_until="networkidle")

                # 1. Source grid renders all 3 clips
                page.wait_for_selector("#grid .cell", timeout=10000)
                assert page.locator("#grid .cell").count() == 3
                assert "3 of 3 selected" in (page.locator("#counter").text_content() or "")

                # 2. Keyboard shortcuts: ArrowRight focuses clip 0, F favorites, X excludes/includes
                page.keyboard.press("ArrowRight")
                assert page.locator("#grid .cell.is-kbd-focus").count() == 1
                page.keyboard.press("f")
                assert page.locator("#grid .cell.is-favorited").count() == 1
                page.keyboard.press("x")
                assert "2 of 3 selected" in (page.locator("#counter").text_content() or "")
                page.keyboard.press("x")
                assert "3 of 3 selected" in (page.locator("#counter").text_content() or "")
                page.keyboard.press("?")
                assert page.locator("#toast-container .toast").count() >= 1

                # 3. Filter pills + filename search
                page.locator('.filter-pill[data-filter="favorited"]').click()
                assert page.locator("#grid .cell").count() == 1
                page.locator('.filter-pill[data-filter="all"]').click()
                assert page.locator("#grid .cell").count() == 3
                page.locator("#grid-search").fill("clip_b")
                assert page.locator("#grid .cell").count() == 1
                page.locator("#grid-search").fill("")
                assert page.locator("#grid .cell").count() == 3

                # 4. Advanced controls drawer exposes HDR tone-map & Start at drop
                page.locator("#advanced-controls summary").click()
                assert page.locator("#tonemap").is_checked() is True
                assert page.locator("#start-at-drop").is_checked() is False
                page.locator("#start-at-drop").check()
                assert page.locator("#start-at-drop").is_checked() is True

                # 5. Song energy curve renders with cut markers and supports click-to-seek
                page.wait_for_selector("#song-sparkline polyline", timeout=15000)
                assert page.locator("#song-sparkline .sparkline-cut").count() >= 3
                box = page.locator("#song-sparkline").bounding_box()
                assert box is not None and box["width"] > 20
                page.mouse.click(box["x"] + box["width"] * 0.5, box["y"] + box["height"] * 0.5)

                # 6. Plan timeline renders 3 draggable tiles + HTML5 drag-and-drop reorder
                tiles = page.locator("#plan-timeline .plan-tile")
                assert tiles.count() == 3
                names_before = page.locator("#plan-timeline .plan-name").all_text_contents()
                assert names_before == ["clip_a.mp4", "clip_b.mp4", "clip_c.mp4"]

                # Smooth multi-step drag so Chromium crosses the HTML5 DnD threshold cleanly.
                tiles.nth(0).scroll_into_view_if_needed()
                src_box = tiles.nth(0).bounding_box()
                dst_box = tiles.nth(2).bounding_box()
                assert src_box is not None and dst_box is not None
                with page.expect_response(
                    lambda r: "/api/plan/edit" in r.url and r.status == 200,
                    timeout=5000,
                ):
                    page.mouse.move(src_box["x"] + src_box["width"] * 0.5, src_box["y"] + 24)
                    page.mouse.down()
                    page.mouse.move(
                        dst_box["x"] + dst_box["width"] * 0.5,
                        dst_box["y"] + 24,
                        steps=12,
                    )
                    page.mouse.up()
                page.wait_for_function(
                    "() => [...document.querySelectorAll('#plan-timeline .plan-name')]"
                    ".map(n => n.textContent).join(',') === 'clip_b.mp4,clip_c.mp4,clip_a.mp4'",
                    timeout=5000,
                )

                # 7. Clicking a tile opens "Why this won?" inspector + edit transition + remove entry
                tiles.nth(1).click()
                assert page.locator("#plan-inspector").is_visible()
                assert page.locator("#inspector-body .inspector-bar-row").count() >= 1

                tiles.nth(1).locator(".plan-remove").click()
                page.wait_for_function(
                    "() => document.querySelectorAll('#plan-timeline .plan-tile').length === 2",
                    timeout=5000,
                )

                assert page_errors == [], f"Uncaught page errors: {page_errors}"
            finally:
                browser.close()
