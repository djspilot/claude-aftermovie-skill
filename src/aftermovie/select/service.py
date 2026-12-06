"""SelectionService — the GUI's domain Interface, sans HTTP.

Before this Module existed, `select.server._Handler` was a god-Module: each
route handler reached straight into disk state (selection sidecar, prefs
sidecar, thumb cache, Plan Repository, render-job dict) and the HTTP layer
was tangled up with the domain ops it dispatched. Tests had to spin a real
HTTP server to assert anything; future surfaces (a CLI, a Textual TUI,
inline scripting) would have re-implemented the same operations.

`SelectionService` lifts those domain operations out behind a small
Interface the GUI consumes. `_Handler` shrinks to a parse-call-serialize
Adapter; `SelectServer` boot wires a service instance into the handler
factory and is otherwise untouched.

Interface:

    svc = SelectionService(clips_root, song_default=None)
    svc.list_sources()                       -> list[SourceRow]
    svc.get_selection()                      -> list[str]
    svc.save_selection(excluded)             -> SaveResult
    svc.get_preferences()                    -> dict
    svc.save_preferences(prefs)              -> SaveResult
    svc.latest_plan()                        -> dict | None
    svc.available_options()                  -> dict
    svc.thumb_for_key(key)                   -> bytes | None
    svc.start_render(body)                   -> RenderJob
    svc.status(job_id)                       -> dict | None
    svc.current_song()                       -> dict
    svc.set_song(path)                       -> dict
    svc.list_candidate_songs()               -> list[dict]
    svc.song_info(path)                      -> dict
    svc.recent_songs()                       -> list[dict]

Invariants:

  * The service holds no HTTP state — no request/response, no headers, no
    status codes. Errors surface as exceptions or `None` returns.
  * `start_render` is non-blocking: a worker thread is spawned and the
    `RenderJob` returned immediately. `status(job_id)` is the only way to
    learn the outcome.
  * The render-job dict + its lock are instance attributes (not class
    state) so two SelectionServices in the same process are independent.
  * `list_sources` walks the folder fresh each call; the sidecar reads
    are mtime-cached by `SidecarStore`.
  * `latest_plan` returns `None` (not an exception) when no plan tagged
    with this folder's catalog_id is on disk yet.
  * `set_song(path)` updates `song_default` in-process (so the next
    `start_render` without an explicit `song` picks it up) and writes
    through to the recents sidecar (D4).
"""
from __future__ import annotations

import io
import json
import threading
import time
import traceback
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from aftermovie.analyze.capture_time import captured_at_for
from aftermovie.analyze.preferences import (
    load_preferences,
    save_preferences,
)
from aftermovie.analyze.selection import (
    SELECTION_FILENAME,
    load_excluded,
    save_excluded,
)
from aftermovie.analyze.stills import (
    LIVE_PHOTO_VIDEO_EXTS,
    STILL_EXTS,
    _is_excluded_output,
    _under_skipped_dir,
)
from aftermovie.config import THEMES, VIDEO_EXTS, list_luts
from aftermovie.select.thumbnails import _cache_key as thumb_cache_key
from aftermovie.select.thumbnails import _thumbs_cache_dir, thumb_path_for


# ---- value objects ---------------------------------------------------------

@dataclass
class SourceRow:
    """One row the GUI's source grid renders."""

    path: str
    name: str
    kind: str  # "video" | "still" | "live_photo"
    thumb_url: str
    selected: bool
    captured_at: float | None
    size_bytes: int | None
    has_hilight: bool = False
    has_face: bool = False
    is_hdr: bool = False
    duration_s: float | None = None
    in_plan: bool = False


@dataclass
class SaveResult:
    """Return type for `save_selection` / `save_preferences` — what the GUI
    needs to know about a successful write."""

    sidecar: Path
    filename: str
    n_items: int


@dataclass
class RenderJob:
    """Mutable state of one in-flight (or finished) render.

    All progress and log fields are guarded by `_lock` so worker updates
    and HTTP status polls never race or raise on concurrent deque iteration.
    """

    job_id: str
    state: str = "running"  # "running" | "done" | "error" | "cancelled"
    output_path: str | None = None
    error: str | None = None
    log_tail: deque[str] = field(default_factory=lambda: deque(maxlen=200))
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    # ---- progress fields (Phase A2) ----
    stage: str = ""
    stage_index: int = 0
    stage_total: int = 0
    progress_percent: float = 0.0
    eta_s: float | None = None
    current_ffmpeg_pid: int | None = None
    cpu_seconds_used: float = 0.0
    cache_hit: bool = False
    is_preview: bool = False
    cancelled: bool = False
    extra_outputs: list[str] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)


@dataclass
class ImportJob:
    """Mutable state of one in-flight (or finished) import."""

    job_id: str
    state: str = "running"  # "running" | "done" | "error"
    copied: int = 0
    skipped: int = 0
    failed: int = 0
    total: int = 0
    dest_folder: str | None = None
    error: str | None = None
    log_tail: deque[str] = field(default_factory=lambda: deque(maxlen=200))
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)


# Whitelist of render overrides — only known knobs flow through. Kept at
# module level so it's discoverable and the test suite can assert against it.
ALLOWED_RENDER_OVERRIDES = frozenset({
    "max_length", "pace", "aspect", "res", "fps", "music_db", "clip_db",
    "audio_mix", "transitions", "no_speed_ramp", "no_reframe", "lut",
    "theme", "source_cap", "chronological", "preview", "no_stills",
    "still_duration", "titles", "title_text", "burst_window_s",
    "moments_per_source", "visual_dup_threshold", "strict_chronological",
    "stabilize", "no_tonemap", "start_at_drop",
    "portrait_bg", "no_polish", "telemetry_hud", "telemetry_unit",
    "no_clean_audio", "no_loudnorm_two_pass", "no_trim_silence",
    "no_phrase_snap", "drop_punch",
})

# Audio file extensions the song picker accepts and `list_candidate_songs`
# scans for. Kept lowercase; the scanner compares case-insensitively.
AUDIO_EXTS = frozenset({".mp3", ".wav", ".m4a", ".flac", ".aac", ".ogg"})

# Cap of recent-song entries — LRU eviction on `last_used`.
RECENT_SONGS_CAP = 10
RECENT_SONGS_FILENAME = "recent-songs.json"
RECENT_SONGS_VERSION = 1


# ---- internal helpers ------------------------------------------------------

def _kind_for(p: Path, live_movs: set[str]) -> str:
    if str(p) in live_movs:
        return "live_photo"
    if p.suffix.lower() in {".heic", ".heif", ".jpg", ".jpeg", ".png"}:
        return "still"
    return "video"


def _downsample_energy(samples: list[float], n: int = 50) -> list[float]:
    """Bin `samples` into `n` mean buckets clamped to [0, 1].

    Used by `song_info` to ship a sparkline-sized energy curve to the GUI:
    `analyze_song` returns one float per second of song; we compress that
    down to ~50 points so a 4-minute song doesn't pump 240 floats over
    the wire for every song change. Empty input yields an empty list.
    """
    if not samples:
        return []
    if n <= 0:
        return []
    if len(samples) <= n:
        out = list(samples)
    else:
        step = len(samples) / n
        out = []
        for i in range(n):
            lo = int(i * step)
            hi = int((i + 1) * step) or (lo + 1)
            chunk = samples[lo:hi]
            if not chunk:
                chunk = [samples[min(lo, len(samples) - 1)]]
            out.append(sum(chunk) / len(chunk))
    # Clamp to [0, 1] — `analyze_song` normalises already but defend in depth.
    return [max(0.0, min(1.0, float(v))) for v in out]


class _LogCapture(io.TextIOBase):
    """A tee-style stderr replacement that pushes each line into a job's log_tail.

    Works for any object with a `log_tail: deque[str]` attribute — currently
    `RenderJob` and `ImportJob` both qualify.
    """

    def __init__(self, job: "RenderJob | ImportJob", mirror: io.TextIOBase | None) -> None:
        super().__init__()
        self._job = job
        self._mirror = mirror
        self._buf = ""

    def write(self, s: str) -> int:  # type: ignore[override]
        if self._mirror is not None:
            try:
                self._mirror.write(s)
            except Exception:
                pass
        self._buf += s
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            if line:
                self._job.log_tail.append(line)
        return len(s)

    def flush(self) -> None:  # type: ignore[override]
        if self._mirror is not None:
            try:
                self._mirror.flush()
            except Exception:
                pass


# Per-stage weight table used to map per-stage fractions onto the overall
# `progress_percent`. The numbers come from real-world session profiling on
# an M5 Pro: prerender dominates wall-clock, assemble is a single x264 pass
# (or a near-instant concat-copy), mux is a video-copy + AAC encode, and
# analyze/score are tiny compared to the encode work. They sum to 100.
RENDER_STAGE_WEIGHTS: dict[str, float] = {
    "analyze": 1.0,
    "score": 1.0,
    "prerender": 75.0,
    "assemble": 18.0,
    "mux": 5.0,
}
# Cumulative % budget before each stage starts — gives the closure a fast
# "convert (stage, fraction_in_stage) -> overall %" without re-summing.
_STAGE_CUMULATIVE: dict[str, float] = {}
_acc = 0.0
for _stage in ("analyze", "score", "prerender", "assemble", "mux"):
    _STAGE_CUMULATIVE[_stage] = _acc
    _acc += RENDER_STAGE_WEIGHTS[_stage]
del _acc, _stage


def _run_render_job(
    job: RenderJob,
    clips: Path,
    song: Path | None,
    output: Path | None,
    overrides: dict[str, Any],
) -> None:
    """Worker thread: drive `pipeline_runner.run_auto` and capture state on the job."""
    import os
    from aftermovie.effective_config import resolve
    from aftermovie.ffmpeg_cmd import set_thread_log_sink
    from aftermovie.pipeline_runner import opts_from_namespace, run_auto
    from aftermovie.repos import catalog_repo

    def _log_sink(line: str) -> None:
        with job._lock:
            job.log_tail.append(line)

    prev_sink = set_thread_log_sink(_log_sink)
    cpu_start = time.process_time()
    children_start = os.times()
    stage_started_wall: dict[str, float] = {}

    def _sample_cpu_delta() -> float:
        nonlocal cpu_start, children_start
        cpu_now = time.process_time()
        children_now = os.times()
        delta = (cpu_now - cpu_start) + max(
            0.0,
            (children_now.children_user + children_now.children_system)
            - (children_start.children_user + children_start.children_system),
        )
        cpu_start = cpu_now
        children_start = children_now
        return delta

    def _set_stage(stage: str, *, index: int = 0, total: int = 0) -> None:
        now = time.time()
        delta = _sample_cpu_delta()
        with job._lock:
            job.cpu_seconds_used += delta
            job.stage = stage
            job.stage_index = index
            job.stage_total = total
            job.progress_percent = _STAGE_CUMULATIVE.get(stage, job.progress_percent)
            if stage in ("done", "error", "cancelled"):
                job.eta_s = 0.0
        stage_started_wall[stage] = now

    def _on_progress(event: "Any") -> None:
        stage = event.stage
        idx = event.stage_index
        total = max(1, event.stage_total or 1)
        frac = max(0.0, min(1.0, event.fraction_in_stage))
        per_step_frac = ((max(idx, 1) - 1) + frac) / total
        stage_budget = RENDER_STAGE_WEIGHTS.get(stage, 0.0)
        base = _STAGE_CUMULATIVE.get(stage, 0.0)
        overall = base + stage_budget * per_step_frac

        stage_started_wall.setdefault(stage, time.time())
        eta: float | None = None
        if overall > 1.0:
            elapsed = max(0.001, time.time() - job.started_at)
            remaining_frac = max(0.0, 1.0 - overall / 100.0)
            eta = (elapsed / max(0.0001, overall / 100.0)) * remaining_frac

        delta = _sample_cpu_delta()
        with job._lock:
            job.cpu_seconds_used += delta
            if stage != job.stage:
                job.stage = stage
            job.stage_index = idx
            job.stage_total = total
            if overall > job.progress_percent:
                job.progress_percent = min(100.0, overall)
            if eta is not None:
                job.eta_s = max(0.0, eta)
            if event.current_pid is not None:
                job.current_ffmpeg_pid = event.current_pid

    try:
        if song is None:
            raise ValueError("`song` is required to render")
        cfg = resolve(cli_overrides=overrides, theme=overrides.get("theme"))
        import argparse
        from dataclasses import asdict as _asdict
        ns = argparse.Namespace(**_asdict(cfg))
        for k, v in overrides.items():
            setattr(ns, k, v)
        opts = opts_from_namespace(ns)
        opts.theme_resolved = True
        opts.reveal = False  # never trigger Finder reveal from the web flow
        with job._lock:
            job.is_preview = bool(opts.preview)
            cid = catalog_repo.id_for(clips)
            job.cache_hit = catalog_repo.path_for_id(cid).is_file() and not opts.force_reanalyze

        out_path = output
        if out_path is None:
            out_dir = Path(cfg.output_dir).expanduser()
            stem = f"aftermovie-{clips.resolve().name or 'edit'}"
            if opts.preview:
                stem += "-preview"
            out_path = out_dir / f"{stem}.mp4"
        out_path.parent.mkdir(parents=True, exist_ok=True)

        _set_stage("analyze")
        result_path = run_auto(clips, song, out_path, opts, progress_cb=_on_progress)
        with job._lock:
            if job.cancelled:
                job.stage = "cancelled"
                job.state = "cancelled"
                job.current_ffmpeg_pid = None
                return
            job.output_path = str(result_path)
        _set_stage("done")
        with job._lock:
            job.progress_percent = 100.0
            job.eta_s = 0.0
            job.current_ffmpeg_pid = None
            job.state = "done"
    except (Exception, SystemExit) as e:
        with job._lock:
            if job.cancelled:
                job.stage = "cancelled"
                job.state = "cancelled"
                job.eta_s = None
                job.current_ffmpeg_pid = None
            else:
                tb = traceback.format_exc()
                job.error = f"{type(e).__name__}: {e}"
                for line in tb.splitlines():
                    job.log_tail.append(line)
                job.stage = "error"
                job.eta_s = None
                job.current_ffmpeg_pid = None
                job.state = "error"
    finally:
        set_thread_log_sink(prev_sink)
        with job._lock:
            job.finished_at = time.time()


def _run_render_plan_job(
    job: RenderJob,
    clips: Path,
    plan: dict[str, Any],
    output: Path | None,
    preview: bool,
    aspects: list[str] | None = None,
) -> None:
    """Worker thread: render a pre-built (possibly user-edited) Plan dict.

    Supports optional multi-aspect export (`aspects=["16:9", "9:16"]`) from the
    same edited plan, recording additional outputs in `job.extra_outputs`.
    """
    import copy
    import os
    import tempfile
    from aftermovie.effective_config import resolve
    from aftermovie.ffmpeg_cmd import set_thread_log_sink
    from aftermovie.pipeline_runner import (
        AutoOpts,
        PREVIEW_FPS,
        _PREVIEW_RES_BY_ASPECT,
        _aspect_resolution,
        run_render_only,
    )

    def _log_sink(line: str) -> None:
        with job._lock:
            job.log_tail.append(line)

    prev_sink = set_thread_log_sink(_log_sink)
    cpu_start = time.process_time()
    children_start = os.times()

    def _sample_cpu_delta() -> float:
        nonlocal cpu_start, children_start
        cpu_now = time.process_time()
        children_now = os.times()
        delta = (cpu_now - cpu_start) + max(
            0.0,
            (children_now.children_user + children_now.children_system)
            - (children_start.children_user + children_start.children_system),
        )
        cpu_start = cpu_now
        children_start = children_now
        return delta

    def _on_progress(event: "Any") -> None:
        stage = event.stage
        idx = event.stage_index
        total = max(1, event.stage_total or 1)
        frac = max(0.0, min(1.0, event.fraction_in_stage))
        per_step_frac = ((max(idx, 1) - 1) + frac) / total
        stage_budget = RENDER_STAGE_WEIGHTS.get(stage, 0.0)
        base = _STAGE_CUMULATIVE.get(stage, 0.0)
        overall = base + stage_budget * per_step_frac
        eta: float | None = None
        if overall > 1.0:
            elapsed = max(0.001, time.time() - job.started_at)
            eta = (elapsed / max(0.0001, overall / 100.0)) * max(0.0, 1.0 - overall / 100.0)
        delta = _sample_cpu_delta()
        with job._lock:
            job.cpu_seconds_used += delta
            job.stage = stage
            job.stage_index = idx
            job.stage_total = total
            if overall > job.progress_percent:
                job.progress_percent = min(100.0, overall)
            if eta is not None:
                job.eta_s = max(0.0, eta)
            if event.current_pid is not None:
                job.current_ffmpeg_pid = event.current_pid

    try:
        render_plan = copy.deepcopy(plan)
        render_plan["preview"] = bool(preview)
        if preview:
            aspect = str(render_plan.get("aspect") or "16:9")
            render_plan["resolution"] = _PREVIEW_RES_BY_ASPECT.get(aspect, "854x480")
            render_plan["fps"] = PREVIEW_FPS
            render_plan["lut"] = None
            render_plan["reframe"] = False

        cfg = resolve()
        out_path = output
        if out_path is None:
            out_dir = Path(cfg.output_dir).expanduser()
            stem = f"aftermovie-{clips.resolve().name or 'edit'}"
            if preview:
                stem += "-preview"
            out_path = out_dir / f"{stem}.mp4"
        out_path.parent.mkdir(parents=True, exist_ok=True)

        with job._lock:
            job.is_preview = bool(preview)
            job.cache_hit = True
            job.stage = "prerender"
            job.progress_percent = _STAGE_CUMULATIVE["prerender"]

        target_aspects = [a.strip() for a in (aspects or []) if a and a.strip()]
        if not target_aspects:
            target_aspects = [str(render_plan.get("aspect") or "16:9")]

        rendered_paths: list[Path] = []
        with tempfile.TemporaryDirectory(prefix="aftermovie_plan_render_") as tmpdir:
            opts = AutoOpts(reveal=False, preview=bool(preview))
            base_res = str(plan.get("resolution") or "1920x1080")
            for idx_a, asp in enumerate(target_aspects):
                a_plan = copy.deepcopy(render_plan)
                a_plan["aspect"] = asp
                if preview:
                    a_plan["resolution"] = _PREVIEW_RES_BY_ASPECT.get(asp, "854x480")
                else:
                    a_plan["resolution"] = _aspect_resolution(asp, base_res)
                plan_file = Path(tmpdir) / f"plan_{idx_a}.json"
                plan_file.write_text(json.dumps(a_plan, indent=2))
                if len(target_aspects) == 1:
                    asp_out = out_path
                else:
                    tag = asp.replace(":", "x")
                    asp_out = out_path.with_name(f"{out_path.stem}-{tag}{out_path.suffix}")
                res_p = run_render_only(plan_file, asp_out, opts, progress_cb=_on_progress)
                rendered_paths.append(res_p)

        result_path = rendered_paths[0]
        extra_paths = [str(p) for p in rendered_paths[1:]]

        with job._lock:
            if job.cancelled:
                job.stage = "cancelled"
                job.state = "cancelled"
                job.current_ffmpeg_pid = None
                return
            job.output_path = str(result_path)
            job.extra_outputs = extra_paths
            job.cpu_seconds_used += _sample_cpu_delta()
            job.stage = "done"
            job.progress_percent = 100.0
            job.eta_s = 0.0
            job.current_ffmpeg_pid = None
            job.state = "done"
    except (Exception, SystemExit) as e:
        with job._lock:
            if job.cancelled:
                job.stage = "cancelled"
                job.state = "cancelled"
                job.eta_s = None
                job.current_ffmpeg_pid = None
            else:
                tb = traceback.format_exc()
                job.error = f"{type(e).__name__}: {e}"
                for line in tb.splitlines():
                    job.log_tail.append(line)
                job.stage = "error"
                job.eta_s = None
                job.current_ffmpeg_pid = None
                job.state = "error"
    finally:
        set_thread_log_sink(prev_sink)
        with job._lock:
            job.finished_at = time.time()


def _run_import_job_subprocess(
    job: ImportJob,
    source_names: list[str],
    since_str: str,
    until_str: str,
    dest_parent: Path,
    dry_run: bool,
) -> None:
    """Run the import by spawning `aftermovie import` as a subprocess.

    Some Adapters (notably `GoProICCAdapter`, which talks to MTP cameras
    via ImageCaptureCore) require the *process main thread* — Cocoa's
    NSRunLoop delivers ICC delegate callbacks only there. SelectionService
    runs in HTTP worker threads, so we shell out to the CLI, which gets
    its own fresh process with its own main thread.

    Parses the CLI's stderr lines into `job.copied/skipped/failed`.
    """
    import re
    import subprocess
    import sys as _sys

    cmd = [
        _sys.executable, "-m", "aftermovie", "import",
        "--since", since_str, "--until", until_str,
        "--to", str(dest_parent),
        "--sources", ",".join(source_names),
    ]
    if dry_run:
        cmd.append("--dry-run")

    per_source_re = re.compile(
        r"copied=(\d+)\s+skipped=(\d+)\s+failed=(\d+)"
    )
    in_range_re = re.compile(r":\s+(\d+)\s+item\(s\)\s+in\s+range")

    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        assert proc.stdout is not None
        for raw in proc.stdout:
            line = raw.rstrip("\n")
            job.log_tail.append(line)
            m = per_source_re.search(line)
            if m:
                job.copied += int(m.group(1))
                job.skipped += int(m.group(2))
                job.failed += int(m.group(3))
                continue
            m = in_range_re.search(line)
            if m:
                job.total += int(m.group(1))
        rc = proc.wait()
        if rc != 0:
            job.state = "error"
            job.error = f"aftermovie import exited with code {rc}"
            return
        job.state = "done"
    except Exception as e:
        tb = traceback.format_exc()
        job.error = f"{type(e).__name__}: {e}"
        for line in tb.splitlines():
            job.log_tail.append(line)
        job.state = "error"
    finally:
        job.finished_at = time.time()


def _run_import_job(
    job: ImportJob,
    sources: list[Any],
    since: "Any",
    until: "Any",
    dest_folder: Path,
    dry_run: bool,
) -> None:
    """Worker thread: walk each `ImportSource`, copy items, update `job`.

    `sources` is a list of `ImportSource` instances already filtered to the
    user's selection. `since` / `until` are `datetime` objects passed straight
    through to each source's `list_in_range`. On `dry_run=True` we only count
    items via `list_in_range` and never call `copy_into`.
    """
    from aftermovie.ffmpeg_cmd import set_thread_log_sink

    def _log_sink(line: str) -> None:
        with job._lock:
            job.log_tail.append(line)

    prev_sink = set_thread_log_sink(_log_sink)
    try:
        # First pass: discover items per source so we know the grand total.
        items_per_source: list[tuple[Any, list[Any]]] = []
        for src in sources:
            items = list(src.list_in_range(since, until))
            items_per_source.append((src, items))
            with job._lock:
                job.total += len(items)

        if dry_run:
            with job._lock:
                job.state = "done"
            return

        dest_folder.mkdir(parents=True, exist_ok=True)

        for src, items in items_per_source:
            if not items:
                continue
            with job._lock:
                before_done = job.copied

            def _progress_cb(done: int, _total: int, _src: str | None = None, _base: int = before_done) -> None:
                with job._lock:
                    job.copied = _base + done

            result = src.copy_into(items, dest_folder, progress_cb=_progress_cb)
            with job._lock:
                job.copied = before_done
                if result is not None:
                    job.copied += getattr(result, "copied", 0)
                    job.skipped += getattr(result, "skipped", 0)
                    job.failed += getattr(result, "failed", 0)
        with job._lock:
            job.state = "done"
    except (Exception, SystemExit) as e:
        tb = traceback.format_exc()
        with job._lock:
            job.error = f"{type(e).__name__}: {e}"
            for line in tb.splitlines():
                job.log_tail.append(line)
            job.state = "error"
    finally:
        set_thread_log_sink(prev_sink)
        with job._lock:
            job.finished_at = time.time()


# ---- the service -----------------------------------------------------------

class SelectionService:
    """GUI-facing domain Module. One instance per `SelectServer`.

    The Module owns the per-folder operations the GUI invokes — discovery,
    selection, preferences, plan lookup, thumb fetch, render dispatch.
    HTTP-only concerns (status codes, content-types, JSON serialization)
    stay in `_Handler`; the service deals in domain values (`SourceRow`,
    `SaveResult`, `RenderJob`, raw bytes for thumbs).
    """

    def __init__(
        self,
        clips_root: Path,
        song_default: Path | None = None,
        *,
        render_runner: "Any" = None,
        import_runner: "Any" = None,
    ) -> None:
        self.clips_root = Path(clips_root).expanduser().resolve()
        self.song_default = song_default
        self._active_plan: dict[str, Any] | None = None
        # Render-job tracking lives on the instance so two SelectionServices
        # in the same process don't share state.
        self._jobs: dict[str, RenderJob] = {}
        self._jobs_lock = threading.Lock()
        # Import-job tracking — separate dict so render and import job IDs
        # never collide and either Module can evolve independently.
        self._import_jobs: dict[str, ImportJob] = {}
        self._import_jobs_lock = threading.Lock()
        # Render dispatch is parameterized so tests can stub `run_auto`
        # without monkey-patching the module-level import.
        self._render_runner = render_runner or _run_render_job
        # Same pattern for the import worker so tests can stub it out.
        self._import_runner = import_runner or _run_import_job
        # O(1) thumb key -> source path index populated by `list_sources()`,
        # eliminating the O(N²) rglob+ffprobe storm on thumbnail cache misses.
        self._thumb_index: dict[str, Path] = {}
        self._thumb_index_lock = threading.Lock()
        # In-memory plan Undo/Redo history (up to 30 snapshots).
        self._undo_stack: list[dict[str, Any]] = []
        self._redo_stack: list[dict[str, Any]] = []
        self._history_lock = threading.Lock()

    # ---- source discovery ----

    def list_sources(self) -> list[SourceRow]:
        """Walk `clips_root` the same way the analyzer does and return GUI rows.

        Live Photo pairs (`IMG_0488.HEIC` + `IMG_0488.MOV`) collapse to a
        single `live_photo` entry pointing at the MOV (the HEIC is implied
        by the shared stem). Standalone stills are `still`. Everything else
        with a VIDEO_EXTS suffix is `video`. Hidden files, prior aftermovie
        outputs, and SKIP_DIR_NAMES subtrees are dropped exactly like
        `discover_sources`.

        Items are sorted by their capture timestamp (EXIF / ffprobe / mtime).
        """
        folder = self.clips_root
        if not folder.is_dir():
            return []

        excluded = load_excluded(folder)

        # First pass: group files by (parent, stem) so Live Photo pairing only
        # matches siblings in the same directory.
        by_stem: dict[tuple[Path, str], list[Path]] = {}
        for p in folder.rglob("*"):
            try:
                if not p.is_file():
                    continue
            except OSError:
                continue
            if p.name.startswith("."):
                continue
            if _under_skipped_dir(p, folder):
                continue
            by_stem.setdefault((p.parent, p.stem), []).append(p)

        # Sets so we can identify Live Photo MOVs and stills that have a video pair.
        live_movs: set[str] = set()
        paired_still_paths: set[str] = set()
        for files in by_stem.values():
            movs = [f for f in files if f.suffix in LIVE_PHOTO_VIDEO_EXTS]
            stills = [f for f in files if f.suffix in STILL_EXTS]
            if movs and stills:
                for m in movs:
                    live_movs.add(str(m.resolve()))
                for s in stills:
                    paired_still_paths.add(str(s.resolve()))

        video_exts_ci = {e.lower() for e in VIDEO_EXTS}
        still_exts_ci = {".heic", ".heif", ".jpg", ".jpeg", ".png"}

        # Enrich rows with cached catalog badges (HiLights, faces, duration) and
        # whether each clip is currently used in the active plan — zero ffmpeg calls.
        cat_by_path: dict[str, dict[str, Any]] = {}
        try:
            from aftermovie.repos import catalog_repo
            cached_cat = catalog_repo.get(folder)
            if isinstance(cached_cat, dict):
                for c in cached_cat.get("clips") or []:
                    if not isinstance(c, dict):
                        continue
                    for key_p in (c.get("path"), c.get("origin_still")):
                        if isinstance(key_p, str) and key_p:
                            cat_by_path[key_p] = c
        except Exception:
            pass
        plan_sources: set[str] = set()
        cur_plan = self._active_plan or self.latest_plan()
        if isinstance(cur_plan, dict):
            for ent in cur_plan.get("entries") or []:
                if isinstance(ent, dict):
                    for key_p in (ent.get("source"), ent.get("origin_still")):
                        if isinstance(key_p, str) and key_p:
                            plan_sources.add(key_p)

        rows: list[SourceRow] = []
        seen_paths: set[str] = set()
        new_thumb_index: dict[str, Path] = {}
        for files in by_stem.values():
            for p in files:
                resolved = p.resolve()
                abs_p = str(resolved)
                if abs_p in seen_paths:
                    continue
                if abs_p in paired_still_paths:
                    continue  # hidden — its MOV represents the Live Photo
                ext_l = p.suffix.lower()
                if ext_l in video_exts_ci:
                    if _is_excluded_output(p):
                        continue
                elif ext_l in still_exts_ci:
                    pass
                else:
                    continue
                kind = _kind_for(resolved, live_movs)
                try:
                    size_b = resolved.stat().st_size
                except OSError:
                    size_b = None
                try:
                    captured = captured_at_for(resolved)
                except Exception:
                    captured = None
                key = thumb_cache_key(resolved)
                new_thumb_index[key] = resolved
                thumb_url = f"/thumbs/{key}.jpg"
                c_meta = cat_by_path.get(abs_p) or {}
                has_hilight = bool(c_meta.get("hilight_tags_ms"))
                has_face = any(bool(f) for f in (c_meta.get("face_bboxes") or []))
                dur_val = c_meta.get("duration_s")
                rows.append(SourceRow(
                    path=abs_p,
                    name=p.name,
                    kind=kind,
                    thumb_url=thumb_url,
                    selected=(abs_p not in excluded),
                    captured_at=captured,
                    size_bytes=size_b,
                    has_hilight=has_hilight,
                    has_face=has_face,
                    is_hdr=bool(c_meta.get("is_hdr", False)),
                    duration_s=float(dur_val) if isinstance(dur_val, (int, float)) else None,
                    in_plan=(abs_p in plan_sources),
                ))
                seen_paths.add(abs_p)

        with self._thumb_index_lock:
            self._thumb_index = new_thumb_index

        rows.sort(key=lambda r: (r.captured_at if r.captured_at is not None else float("inf"), r.name))
        return rows

    # ---- selection sidecar ----

    def get_selection(self) -> list[str]:
        """Return the current excluded-paths list (sorted, deduped)."""
        return sorted(load_excluded(self.clips_root))

    def save_selection(self, excluded: list[str]) -> SaveResult:
        """Persist `excluded` to the selection sidecar and return the result.

        Non-string entries are dropped silently; duplicates collapse with
        first-seen order preserved by the sidecar Adapter.
        """
        cleaned = [str(p) for p in excluded if isinstance(p, str)]
        sidecar = save_excluded(self.clips_root, cleaned)
        return SaveResult(sidecar=sidecar, filename=SELECTION_FILENAME,
                          n_items=len(cleaned))

    # ---- preferences sidecar ----

    def get_preferences(self) -> dict[str, list[str]]:
        """Return the persisted favorited/banned/pinned dict (always 3 fields)."""
        return load_preferences(self.clips_root)

    def save_preferences(self, prefs: dict[str, Any]) -> SaveResult:
        """Persist favorited/banned (+ reserved pinned_entries) to the sidecar.

        Missing fields are written as empty lists — the GUI always POSTs the
        full intended state. Non-string entries are dropped by the Adapter.
        """
        payload = {
            "favorited": prefs.get("favorited", []),
            "banned": prefs.get("banned", []),
            "pinned_entries": prefs.get("pinned_entries", []),
        }
        sidecar = save_preferences(self.clips_root, payload)
        return SaveResult(sidecar=sidecar, filename=sidecar.name,
                          n_items=sum(len(payload[k]) for k in payload if isinstance(payload[k], list)))

    # ---- plan lookup ----

    def latest_plan(self) -> dict[str, Any] | None:
        """Return the most-recent Plan tagged with this folder's catalog_id.

        Delegates to `PlanRepository.get_latest_for_catalog`; returns None
        (not an exception) when no matching Plan exists yet.
        """
        from aftermovie.repos import catalog_repo, plan_repo

        catalog_id = catalog_repo.id_for(self.clips_root)
        plan = plan_repo.get_latest_for_catalog(catalog_id)
        if plan is not None:
            self._active_plan = plan
        return plan

    # ---- options menu ----

    def available_options(self) -> dict[str, Any]:
        """The GUI's options dropdowns: themes, luts, audio modes, etc."""
        return {
            "luts": list_luts(),
            "themes": [
                {"name": name, **meta}
                for name, meta in sorted(THEMES.items())
            ],
            "audio_mix": ["ducked", "music_only", "clip_only"],
            "pace": ["auto", "slow", "medium", "fast"],
            "transitions": ["soft", "auto", "cut"],
            "aspect": ["16:9", "9:16", "1:1"],
            "resolution": ["1920x1080", "1080x1920", "1080x1080", "1280x720"],
        }

    # ---- thumbnails ----

    def thumb_for_key(self, key: str) -> bytes | None:
        """Return raw JPG bytes for the cached thumb keyed by `key`, or None.

        Uses the O(1) `_thumb_index` built by `list_sources()` first, falling
        back to one refresh only when the key isn't indexed yet.
        """
        cache_dir = _thumbs_cache_dir()
        cached = cache_dir / f"{key}.jpg"
        if not cached.is_file():
            with self._thumb_index_lock:
                src_path = self._thumb_index.get(key)
            if src_path is None:
                self.list_sources()
                with self._thumb_index_lock:
                    src_path = self._thumb_index.get(key)
            if src_path is not None:
                p = thumb_path_for(src_path)
                if p is not None:
                    cached = p
        if not cached.is_file():
            return None
        try:
            return cached.read_bytes()
        except OSError:
            return None

    # ---- render jobs ----

    def start_render(self, body: dict[str, Any]) -> RenderJob:
        """Kick off a render in a worker thread; return the new `RenderJob`.

        Returns immediately — call `status(job.job_id)` to poll for the
        result. Selection edits embedded in `body["excluded"]` are persisted
        before the worker starts, so the render sees the new state.
        """
        raw_excluded = body.get("excluded")
        if isinstance(raw_excluded, list):
            self.save_selection([p for p in raw_excluded if isinstance(p, str)])

        # `song` may come from the request, otherwise the CLI-supplied default.
        song = self.song_default
        if isinstance(body.get("song"), str):
            song = Path(body["song"]).expanduser().resolve()

        output: Path | None = None
        if isinstance(body.get("output"), str) and body["output"]:
            output = Path(body["output"]).expanduser().resolve()

        overrides: dict[str, Any] = {}
        for k in ALLOWED_RENDER_OVERRIDES:
            if k in body and body[k] is not None:
                overrides[k] = body[k]

        job = RenderJob(job_id=str(uuid.uuid4()))
        with self._jobs_lock:
            self._jobs[job.job_id] = job
        worker = threading.Thread(
            target=self._render_runner,
            args=(job, self.clips_root, song, output, overrides),
            name=f"render-{job.job_id[:8]}",
            daemon=True,
        )
        worker.start()
        return job

    def status(self, job_id: str) -> dict[str, Any] | None:
        """Snapshot of `job_id`'s state as a JSON-friendly dict, or None."""
        with self._jobs_lock:
            job = self._jobs.get(job_id)
        if job is None:
            return None
        with job._lock:
            log_lines = list(job.log_tail)
            return {
                "job_id": job.job_id,
                "state": job.state,
                "output_path": job.output_path,
                "error": job.error,
                "log_tail": "\n".join(log_lines),
                "started_at": job.started_at,
                "finished_at": job.finished_at,
                "stage": job.stage,
                "stage_index": job.stage_index,
                "stage_total": job.stage_total,
                "progress_percent": job.progress_percent,
                "eta_s": job.eta_s,
                "current_ffmpeg_pid": job.current_ffmpeg_pid,
                "cpu_seconds_used": job.cpu_seconds_used,
                "cache_hit": job.cache_hit,
                "is_preview": job.is_preview,
                "extra_outputs": list(job.extra_outputs),
            }

    def cancel_render(self, job_id: str) -> bool:
        """Request cancellation of a running render job and terminate active ffmpeg."""
        import os
        import signal

        with self._jobs_lock:
            job = self._jobs.get(job_id)
        if job is None:
            return False
        with job._lock:
            if job.state != "running":
                return False
            job.cancelled = True
            pid = job.current_ffmpeg_pid
        if pid is not None:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
        return True

    def output_path_for_job(self, job_id: str) -> Path | None:
        """Return the rendered MP4 path for a completed job (for in-browser playback)."""
        with self._jobs_lock:
            job = self._jobs.get(job_id)
        if job is None:
            return None
        with job._lock:
            out = job.output_path
        if not out:
            return None
        p = Path(out)
        return p if p.is_file() else None

    # ---- plan generation & editing (Phase 2) ----

    def generate_plan(self, body: dict[str, Any]) -> dict[str, Any]:
        """Run cached analyze → score WITHOUT ffmpeg rendering; return the Plan."""
        import argparse
        from dataclasses import asdict as _asdict
        from aftermovie.effective_config import resolve
        from aftermovie.pipeline_runner import opts_from_namespace, run_plan_only

        raw_excluded = body.get("excluded")
        if isinstance(raw_excluded, list):
            self.save_selection([p for p in raw_excluded if isinstance(p, str)])

        song = self.song_default
        if isinstance(body.get("song"), str) and body["song"]:
            song = Path(body["song"]).expanduser().resolve()
        if song is None or not song.is_file():
            raise ValueError("Please select a song before generating a plan.")

        overrides: dict[str, Any] = {}
        for k in ALLOWED_RENDER_OVERRIDES:
            if k in body and body[k] is not None:
                overrides[k] = body[k]

        cfg = resolve(cli_overrides=overrides, theme=overrides.get("theme"))
        ns = argparse.Namespace(**_asdict(cfg))
        for k, v in overrides.items():
            setattr(ns, k, v)
        opts = opts_from_namespace(ns)
        opts.theme_resolved = True
        opts.reveal = False
        plan, cache_hit = run_plan_only(self.clips_root, song, opts)
        self._active_plan = plan
        return {"plan": plan, "cache_hit": cache_hit}

    def history_state(self) -> dict[str, bool]:
        with self._history_lock:
            return {
                "can_undo": len(self._undo_stack) > 0,
                "can_redo": len(self._redo_stack) > 0,
            }

    def _persist_plan(self, updated: dict[str, Any]) -> dict[str, Any]:
        from aftermovie.repos import catalog_repo, plan_repo

        cid = catalog_repo.id_for(self.clips_root)
        tag = updated.setdefault("_aftermovie", {})
        tag["catalog_id"] = cid
        pid = tag.get("plan_id") or updated.get("plan_id") or f"edited-{uuid.uuid4().hex[:8]}"
        tag["plan_id"] = pid
        plan_repo.save_raw(pid, updated)
        self._active_plan = updated
        return updated

    def undo_plan(self) -> dict[str, Any]:
        """Restore the previous plan snapshot from the undo stack."""
        import copy

        with self._history_lock:
            if not self._undo_stack:
                raise ValueError("Nothing to undo.")
            cur = self._active_plan or self.latest_plan()
            if cur is not None:
                self._redo_stack.append(copy.deepcopy(cur))
            prev = self._undo_stack.pop()
        return self._persist_plan(prev)

    def redo_plan(self) -> dict[str, Any]:
        """Re-apply the last undone plan snapshot."""
        import copy

        with self._history_lock:
            if not self._redo_stack:
                raise ValueError("Nothing to redo.")
            cur = self._active_plan or self.latest_plan()
            if cur is not None:
                self._undo_stack.append(copy.deepcopy(cur))
            nxt = self._redo_stack.pop()
        return self._persist_plan(nxt)

    def edit_plan(self, ops: list[dict[str, Any]]) -> dict[str, Any]:
        """Apply edit operations to the latest Plan for this folder and persist it.

        Supported ops:
          - `{op: "remove_entry", index}`
          - `{op: "reorder", from_index, to_index}`
          - `{op: "pin_toggle", index}`
          - `{op: "set_transition", index, kind, duration_s?}`
          - `{op: "exclude_source", source}`
          - `{op: "slip", index, delta_s}` — nudge source window `[start_s, end_s]`
          - `{op: "set_speed", index, speed}` — toggle 1.0x vs 0.5x slow-mo
          - `{op: "toggle_spotlight", index}` — toggle hero -5 dB audio dip
          - `{op: "swap", index}` — swap cut with next best alternative from catalog
          - `{op: "insert_clip", source, at_index?}` — insert a source clip into plan
          - `{op: "set_titles", title_text?, subtitle?, chapters?, outro_text?}`
        """
        import copy
        from aftermovie.repos import catalog_repo

        plan = self.latest_plan() or self._active_plan
        if plan is None:
            raise ValueError("No plan exists yet — generate a plan first.")

        # Snapshot pre-edit state for Undo (capped at 30 entries).
        with self._history_lock:
            self._undo_stack.append(copy.deepcopy(plan))
            if len(self._undo_stack) > 30:
                self._undo_stack.pop(0)
            self._redo_stack.clear()

        updated = copy.deepcopy(plan)
        entries = list(updated.get("entries") or [])

        # Lazy cached catalog lookup for slip bounds, swap alternatives & insert_clip.
        _cat_cache: dict[str, Any] = {"loaded": False, "catalog": None, "by_path": {}}

        def _catalog_map() -> tuple[dict[str, Any] | None, dict[str, dict[str, Any]]]:
            if not _cat_cache["loaded"]:
                _cat_cache["loaded"] = True
                cat = catalog_repo.get(self.clips_root)
                _cat_cache["catalog"] = cat
                if isinstance(cat, dict):
                    for c in cat.get("clips") or []:
                        if isinstance(c, dict):
                            if c.get("path"):
                                _cat_cache["by_path"][str(c["path"])] = c
                            if c.get("origin_still"):
                                _cat_cache["by_path"][str(c["origin_still"])] = c
            return _cat_cache["catalog"], _cat_cache["by_path"]

        for op in ops:
            if not isinstance(op, dict):
                continue
            kind = op.get("op")
            if kind == "remove_entry":
                idx = int(op["index"])
                if not (0 <= idx < len(entries)):
                    raise ValueError(f"entry index {idx} out of range")
                entries.pop(idx)
            elif kind == "reorder":
                src_i = int(op["from_index"])
                dst_i = int(op["to_index"])
                if not (0 <= src_i < len(entries)) or not (0 <= dst_i < len(entries)):
                    raise ValueError(f"reorder ({src_i} -> {dst_i}) out of range")
                item = entries.pop(src_i)
                entries.insert(dst_i, item)
            elif kind == "pin_toggle":
                idx = int(op["index"])
                if not (0 <= idx < len(entries)):
                    raise ValueError(f"entry index {idx} out of range")
                entries[idx]["pinned"] = not bool(entries[idx].get("pinned", False))
            elif kind == "set_transition":
                idx = int(op["index"])
                if not (0 <= idx < len(entries)):
                    raise ValueError(f"entry index {idx} out of range")
                t_kind = str(op.get("kind") or "cut")
                if t_kind not in ("cut", "crossfade", "whip", "fadeblack"):
                    raise ValueError(f"unsupported transition kind: {t_kind}")
                t_dur = 0.0 if t_kind == "cut" else float(op.get("duration_s", 0.35))
                tr: dict[str, Any] = {"kind": t_kind, "duration_s": max(0.0, min(0.9, t_dur))}
                if t_kind == "whip":
                    tr["direction"] = str(op.get("direction") or "wipeleft")
                entries[idx]["transition_in"] = tr
            elif kind == "slip":
                idx = int(op["index"])
                if not (0 <= idx < len(entries)):
                    raise ValueError(f"entry index {idx} out of range")
                delta_s = float(op.get("delta_s", 0.0))
                ent = entries[idx]
                s0 = float(ent.get("start_s", 0.0))
                s1 = float(ent.get("end_s", s0 + 1.5))
                span = max(0.25, s1 - s0)
                _, by_path = _catalog_map()
                clip_info = by_path.get(str(ent.get("source") or "")) or {}
                max_dur = float(clip_info.get("duration_s") or max(s1 + max(0.0, delta_s), s1))
                new_s0 = max(0.0, min(s0 + delta_s, max(0.0, max_dur - span)))
                ent["start_s"] = round(new_s0, 3)
                ent["end_s"] = round(min(max_dur, new_s0 + span), 3)
            elif kind == "trim":
                idx = int(op["index"])
                if not (0 <= idx < len(entries)):
                    raise ValueError(f"entry index {idx} out of range")
                delta_s = float(op.get("delta_s", 0.0))
                ent = entries[idx]
                spd = max(0.25, min(2.0, float(ent.get("speed", 1.0))))
                cur_out = float(ent.get("out_duration_s") or 1.5)
                new_out = max(0.4, min(12.0, cur_out + delta_s))
                s0 = float(ent.get("start_s", 0.0))
                _, by_path = _catalog_map()
                clip_info = by_path.get(str(ent.get("source") or "")) or {}
                max_dur = float(clip_info.get("duration_s") or (s0 + new_out * spd + 1.0))
                needed_src = new_out * spd
                if s0 + needed_src > max_dur:
                    new_out = max(0.4, (max_dur - s0) / spd)
                ent["out_duration_s"] = round(new_out, 3)
                ent["end_s"] = round(min(max_dur, s0 + new_out * spd), 3)
            elif kind == "set_speed":
                idx = int(op["index"])
                if not (0 <= idx < len(entries)):
                    raise ValueError(f"entry index {idx} out of range")
                spd = max(0.25, min(2.0, float(op.get("speed", 1.0))))
                ent = entries[idx]
                ent["speed"] = spd
                ent["speed_start"] = spd
                ent["speed_end"] = spd
                out_d = float(ent.get("out_duration_s") or 1.5)
                s0 = float(ent.get("start_s", 0.0))
                ent["end_s"] = round(s0 + out_d * spd, 3)
            elif kind == "toggle_spotlight":
                idx = int(op["index"])
                if not (0 <= idx < len(entries)):
                    raise ValueError(f"entry index {idx} out of range")
                entries[idx]["audio_spotlight"] = not bool(entries[idx].get("audio_spotlight", False))
            elif kind == "set_stabilize":
                from aftermovie.render.stabilize import normalize_stabilize_mode

                mode = normalize_stabilize_mode(op.get("mode", "quik"))
                apply_all = bool(op.get("all", False))
                if apply_all:
                    updated["stabilize_mode"] = mode
                    for ent in entries:
                        if ent.get("is_still"):
                            continue
                        ent["stabilize"] = mode != "off"
                        ent["stabilize_mode"] = mode
                else:
                    idx = int(op["index"])
                    if not (0 <= idx < len(entries)):
                        raise ValueError(f"entry index {idx} out of range")
                    entries[idx]["stabilize"] = mode != "off"
                    entries[idx]["stabilize_mode"] = mode
            elif kind == "quik_smooth":
                from aftermovie.render.stabilize import normalize_stabilize_mode

                mode = normalize_stabilize_mode(op.get("mode", "quik"))
                slow_wild = bool(op.get("slow_wild", True))
                updated["stabilize_mode"] = mode
                updated["transitions"] = "soft"
                _, by_path = _catalog_map()
                for i_ent, ent in enumerate(entries):
                    if ent.get("is_still"):
                        continue
                    ent["stabilize"] = mode != "off"
                    ent["stabilize_mode"] = mode
                    # Turn jarring whips / abrupt mid-sequence cuts into silky Quik crossfades.
                    if i_ent > 0:
                        tr = ent.get("transition_in")
                        tr_kind = tr.get("kind") if isinstance(tr, dict) else "cut"
                        if tr_kind in ("whip", "cut"):
                            ent["transition_in"] = {"kind": "crossfade", "duration_s": 0.4}
                    # GoPro Quik secret on 50/60fps footage: gently slow wild gyro_spin
                    # cuts to 0.65x so shaky motion becomes silky cinematic glide.
                    if slow_wild and "gyro_spin" in (ent.get("reasons") or []):
                        clip_info = by_path.get(str(ent.get("source") or "")) or {}
                        src_fps = float(clip_info.get("fps") or 0.0)
                        cur_spd = float(ent.get("speed_start") or ent.get("speed") or 1.0)
                        if src_fps >= 45.0 and cur_spd >= 0.9:
                            spd = 0.65
                            ent["speed"] = spd
                            ent["speed_start"] = spd
                            ent["speed_end"] = spd
                            out_d = float(ent.get("out_duration_s") or 1.8)
                            s0 = float(ent.get("start_s", 0.0))
                            ent["end_s"] = round(s0 + out_d * spd, 3)
            elif kind == "swap":
                idx = int(op["index"])
                if not (0 <= idx < len(entries)):
                    raise ValueError(f"entry index {idx} out of range")
                ent = entries[idx]
                cat, by_path = _catalog_map()
                used_srcs = {str(e.get("source")) for e in entries}
                alt_clip: dict[str, Any] | None = None
                if isinstance(cat, dict) and cat.get("clips"):
                    unused = [
                        c for c in cat["clips"]
                        if isinstance(c, dict) and str(c.get("path")) not in used_srcs
                        and float(c.get("duration_s") or 0.0) >= 0.6
                    ]
                    if unused:
                        # Score quick peak from motion/hilights/favorites; cycle via swap_rank.
                        rank_idx = int(ent.get("_swap_rank", 0))
                        unused.sort(
                            key=lambda c: (
                                10.0 if c.get("hilight_tags_ms") else 0.0
                            ) + max((float(v) for v in (c.get("motion_energy") or [0.0])), default=0.0),
                            reverse=True,
                        )
                        alt_clip = unused[rank_idx % len(unused)]
                if alt_clip is None:
                    # Fallback when no catalog on disk: scan folder sources for unused clips only.
                    folder_rows = self.list_sources()
                    alt_rows = [r for r in folder_rows if r.selected and r.path not in used_srcs]
                    if not alt_rows:
                        raise ValueError(
                            "All selected clips are already in the timeline — "
                            "remove a cut or select more clips in the library to swap without duplicates."
                        )
                    rank_idx = int(ent.get("_swap_rank", 0))
                    chosen = alt_rows[rank_idx % len(alt_rows)]
                    alt_clip = {"path": chosen.path, "duration_s": chosen.duration_s or 2.5}
                out_d = float(ent.get("out_duration_s") or 1.5)
                alt_dur = float(alt_clip.get("duration_s") or out_d)
                new_ent = copy.deepcopy(ent)
                new_ent["source"] = str(alt_clip["path"])
                new_ent["start_s"] = 0.0
                new_ent["end_s"] = round(min(alt_dur, out_d), 3)
                new_ent["speed"] = 1.0
                new_ent["speed_start"] = 1.0
                new_ent["speed_end"] = 1.0
                new_ent["reasons"] = ["user_swapped"]
                new_ent["components"] = {}
                new_ent["_swap_rank"] = int(ent.get("_swap_rank", 0)) + 1
                if alt_clip.get("origin_still"):
                    new_ent["origin_still"] = alt_clip["origin_still"]
                else:
                    new_ent.pop("origin_still", None)
                if alt_clip.get("width"):
                    new_ent["source_width"] = int(alt_clip["width"])
                if alt_clip.get("height"):
                    new_ent["source_height"] = int(alt_clip["height"])
                if alt_clip.get("captured_at"):
                    new_ent["captured_at"] = alt_clip["captured_at"]
                entries[idx] = new_ent
            elif kind == "insert_clip":
                src = str(op.get("source") or "").strip()
                if not src:
                    raise ValueError("insert_clip requires 'source'")
                _, by_path = _catalog_map()
                clip_info = by_path.get(src) or {}
                src_path = str(clip_info.get("path") or src)
                dur_s = float(clip_info.get("duration_s") or 2.0)
                slot_d = round(min(max(1.2, dur_s), 2.2), 3)
                new_entry: dict[str, Any] = {
                    "source": src_path,
                    "start_s": 0.0,
                    "end_s": round(min(dur_s, slot_d), 3),
                    "out_duration_s": slot_d,
                    "speed": 1.0,
                    "speed_start": 1.0,
                    "speed_end": 1.0,
                    "beat_time_s": 0.0,
                    "score": 5.0,
                    "reasons": ["user_added"],
                    "components": {"user_favorite": 2.0},
                    "audio_interest": 0.5,
                    "transition_in": {"kind": "crossfade", "duration_s": 0.3},
                    "source_width": int(clip_info.get("width") or 1920),
                    "source_height": int(clip_info.get("height") or 1080),
                }
                if clip_info.get("origin_still"):
                    new_entry["origin_still"] = clip_info["origin_still"]
                if clip_info.get("captured_at"):
                    new_entry["captured_at"] = clip_info["captured_at"]
                at_idx = op.get("at_index")
                if at_idx is None:
                    entries.append(new_entry)
                else:
                    pos = max(0, min(len(entries), int(at_idx)))
                    entries.insert(pos, new_entry)
            elif kind == "set_titles":
                from aftermovie.render.titles import auto_chapter_titles

                new_titles: list[dict[str, Any]] = []
                title_text = str(op.get("title_text") or "").strip()
                subtitle = str(op.get("subtitle") or "").strip()
                if title_text:
                    card: dict[str, Any] = {
                        "kind": "intro",
                        "text": title_text,
                        "duration_s": float(op.get("duration_s") or 2.4),
                    }
                    if subtitle:
                        card["subtitle"] = subtitle
                    new_titles.append(card)
                if bool(op.get("chapters", False)):
                    # Clear old chapter_start markers before recomputing.
                    for ent in entries:
                        ent.pop("chapter_start", None)
                    new_titles.extend(auto_chapter_titles(entries))
                outro_text = str(op.get("outro_text") or "").strip()
                if outro_text:
                    new_titles.append({
                        "kind": "outro",
                        "text": outro_text,
                        "duration_s": 2.0,
                    })
                updated["titles"] = new_titles
            elif kind == "deduplicate":
                from aftermovie.analyze.duplicates import signature_distance

                vis_thresh = int(op.get("visual_threshold", 14))
                _, by_path = _catalog_map()
                orig_total = sum(float(e.get("out_duration_s") or 1.5) for e in entries)

                # Step 1: Drop exact duplicate source files (keep pinned or highest-scored entry).
                best_idx_by_src: dict[str, int] = {}
                for i_e, e in enumerate(entries):
                    src_key = str(e.get("origin_still") or e.get("source") or "")
                    if not src_key:
                        continue
                    prev_i = best_idx_by_src.get(src_key)
                    if prev_i is None:
                        best_idx_by_src[src_key] = i_e
                    else:
                        prev_e = entries[prev_i]
                        prev_rank = (1 if prev_e.get("pinned") else 0, float(prev_e.get("score") or 0.0))
                        cur_rank = (1 if e.get("pinned") else 0, float(e.get("score") or 0.0))
                        if cur_rank > prev_rank:
                            best_idx_by_src[src_key] = i_e

                keep_indices = set(best_idx_by_src.values())
                deduped = [e for i_e, e in enumerate(entries) if i_e in keep_indices]

                # Step 2: Optionally prune visually near-identical twins via catalog phash distance.
                if vis_thresh > 0 and len(deduped) > 1:
                    kept_vis: list[dict[str, Any]] = []
                    kept_hashes: list[tuple[int, str, bool, float]] = []
                    for e in deduped:
                        src_p = str(e.get("source") or "")
                        c_info = by_path.get(src_p) or by_path.get(str(e.get("origin_still") or "")) or {}
                        ph = c_info.get("phash")
                        is_pin = bool(e.get("pinned"))
                        sc_val = float(e.get("score") or 0.0)
                        if not ph or is_pin:
                            kept_vis.append(e)
                            if ph:
                                kept_hashes.append((len(kept_vis) - 1, str(ph), is_pin, sc_val))
                            continue
                        twin_pos = None
                        for pos, prev_ph, prev_pin, prev_sc in kept_hashes:
                            dist = signature_distance(str(ph), prev_ph)
                            if dist is not None and dist <= vis_thresh:
                                twin_pos = (pos, prev_pin, prev_sc)
                                break
                        if twin_pos is None:
                            kept_vis.append(e)
                            kept_hashes.append((len(kept_vis) - 1, str(ph), is_pin, sc_val))
                        else:
                            pos, prev_pin, prev_sc = twin_pos
                            if not prev_pin and sc_val > prev_sc:
                                kept_vis[pos] = e
                                for hi in range(len(kept_hashes)):
                                    if kept_hashes[hi][0] == pos:
                                        kept_hashes[hi] = (pos, str(ph), is_pin, sc_val)
                                        break
                    deduped = kept_vis

                # Gently stretch remaining clips to preserve the target timeline length (capped at 6s).
                if deduped and len(deduped) < len(entries) and orig_total > 0:
                    new_total = sum(float(e.get("out_duration_s") or 1.5) for e in deduped)
                    if 0 < new_total < orig_total:
                        ratio = min(1.8, orig_total / new_total)
                        for e in deduped:
                            c_info = by_path.get(str(e.get("source") or "")) or {}
                            max_src = float(c_info.get("duration_s") or 30.0)
                            spd = max(0.25, float(e.get("speed_start") or e.get("speed") or 1.0))
                            s0 = float(e.get("start_s") or 0.0)
                            cur_out = float(e.get("out_duration_s") or 1.5)
                            target_out = min(6.0, cur_out * ratio)
                            avail_out = max(cur_out, (max_src - s0) / spd)
                            final_out = round(min(target_out, avail_out), 3)
                            e["out_duration_s"] = final_out
                            e["end_s"] = round(min(max_src, s0 + final_out * spd), 3)

                entries = deduped
            elif kind == "exclude_source":
                src = str(op.get("source") or "")
                entries = [
                    e for e in entries
                    if e.get("source") != src and e.get("origin_still") != src
                ]
            else:
                raise ValueError(f"unknown plan edit op: {kind}")

        # Recompute monotonic beat times + opening breath / outro fade.
        t_cursor = 0.0
        for idx, e in enumerate(entries):
            e["beat_time_s"] = round(t_cursor, 4)
            dur = float(e.get("out_duration_s") or 1.5)
            t_cursor += dur
            if idx == 0:
                if isinstance(e.get("transition_in"), dict):
                    e["transition_in"] = {"kind": "cut", "duration_s": 0.0}
                if dur >= 0.8:
                    e["fade_in_s"] = round(min(0.45, dur * 0.25), 3)
            else:
                e.pop("fade_in_s", None)
            if idx == len(entries) - 1:
                e["fade_out_s"] = round(min(1.0, dur * 0.6), 3)
            else:
                e.pop("fade_out_s", None)

        updated["entries"] = entries
        updated["target_length_s"] = round(t_cursor, 2)
        return self._persist_plan(updated)

    def start_render_plan(self, body: dict[str, Any]) -> RenderJob:
        """Render the latest (possibly edited) Plan directly without re-scoring."""
        plan = self.latest_plan() or self._active_plan
        if plan is None or not plan.get("entries"):
            raise ValueError("No plan available to render — generate a plan first.")
        output: Path | None = None
        if isinstance(body.get("output"), str) and body["output"]:
            output = Path(body["output"]).expanduser().resolve()
        preview = bool(body.get("preview", False))
        aspects: list[str] | None = None
        if isinstance(body.get("aspects"), list):
            aspects = [str(a).strip() for a in body["aspects"] if str(a).strip()]
        elif body.get("multi_aspect"):
            aspects = ["16:9", "9:16"]

        job = RenderJob(job_id=str(uuid.uuid4()), is_preview=preview, cache_hit=True)
        with self._jobs_lock:
            self._jobs[job.job_id] = job
        worker = threading.Thread(
            target=_run_render_plan_job,
            args=(job, self.clips_root, plan, output, preview, aspects),
            name=f"render-plan-{job.job_id[:8]}",
            daemon=True,
        )
        worker.start()
        return job

    # ---- song picker (D1-D4) ----

    def current_song(self) -> dict[str, Any]:
        """Return the currently active song's metadata or `{path: None}`.

        Shape: `{path, name, duration_s, tempo_bpm}` where the analysis
        fields are filled in only if a cached `song_info` exists for this
        path (so this Module never blocks on librosa). The HTTP Adapter
        renders this verbatim at `GET /api/song`.
        """
        song = self.song_default
        if song is None:
            return {"path": None}
        try:
            p = Path(song).expanduser().resolve()
        except OSError:
            p = Path(song)
        info: dict[str, Any] = {"path": str(p), "name": p.name}
        # Surface cached duration/tempo if `song_info` has been called for
        # this path before; otherwise leave them out (the GUI lazily calls
        # `/api/song-info` to populate them).
        cached = self._cached_song_info(p)
        if cached is not None:
            info["duration_s"] = cached.get("duration_s")
            info["tempo_bpm"] = cached.get("tempo_bpm")
        return info

    def set_song(self, path: Path) -> dict[str, Any]:
        """Mark `path` as the active song; record it in the recents sidecar.

        Raises `ValueError` for missing files / non-audio extensions so the
        HTTP Adapter can map that to a 400. Returns the same shape as
        `current_song()` for symmetry.
        """
        p = Path(path).expanduser().resolve()
        if not p.is_file():
            raise ValueError(f"song path is not a file: {p}")
        if p.suffix.lower() not in AUDIO_EXTS:
            raise ValueError(f"unsupported audio extension: {p.suffix}")
        self.song_default = p
        self._touch_recent(p)
        return self.current_song()

    def list_candidate_songs(self) -> list[dict[str, Any]]:
        """Scan `clips_root` for audio files; return them as picker chips.

        One row per audio file under the clips folder (any depth). Shape:
        `[{path, name, duration_s | None}, ...]`. `duration_s` is filled
        in only if a cached analysis exists — we never block on librosa
        from the discovery path.
        """
        folder = self.clips_root
        if not folder.is_dir():
            return []
        rows: list[dict[str, Any]] = []
        seen: set[str] = set()
        for p in folder.rglob("*"):
            try:
                if not p.is_file():
                    continue
            except OSError:
                continue
            if p.name.startswith("."):
                continue
            if _under_skipped_dir(p, folder):
                continue
            if p.suffix.lower() not in AUDIO_EXTS:
                continue
            abs_p = str(p.resolve())
            if abs_p in seen:
                continue
            seen.add(abs_p)
            cached = self._cached_song_info(Path(abs_p))
            row: dict[str, Any] = {"path": abs_p, "name": p.name}
            if cached is not None:
                row["duration_s"] = cached.get("duration_s")
            else:
                row["duration_s"] = None
            rows.append(row)
        rows.sort(key=lambda r: r["name"].lower())
        return rows

    def song_info(self, path: Path) -> dict[str, Any]:
        """Return `{duration_s, tempo_bpm, energy_curve_samples}` for `path`.

        Lazily calls `analyze_song(path)` and caches the result at
        `~/.skills-data/aftermovie/song-analysis/<key>.json`. The cache
        key is SHA1(`<abs-path>-<mtime_ns>`) so editing the file (mtime
        changes) invalidates the cache, but re-picking the same file is
        instant. Raises `ValueError` if the file is missing.
        """
        p = Path(path).expanduser().resolve()
        if not p.is_file():
            raise ValueError(f"song path is not a file: {p}")
        if p.suffix.lower() not in AUDIO_EXTS:
            raise ValueError(f"unsupported audio extension: {p.suffix}")

        cache_path = self._song_cache_path(p)
        if cache_path.is_file():
            try:
                cached = json.loads(cache_path.read_text())
                if (isinstance(cached, dict) and "duration_s" in cached
                        and "sections" in cached and "drop_start_s" in cached):
                    return cached
            except (OSError, json.JSONDecodeError):
                pass  # fall through to re-analyze

        # Lazy import — librosa is heavy and shouldn't load until first call.
        from aftermovie.score.song import analyze_song, choose_drop_start

        analysis = analyze_song(p)
        energy = analysis.get("energy_per_s") or []
        samples = _downsample_energy(list(energy), n=50)
        payload: dict[str, Any] = {
            "duration_s": float(analysis.get("duration_s") or 0.0),
            "tempo_bpm": float(analysis.get("tempo_bpm") or 0.0),
            "intro_end_s": float(analysis.get("intro_end_s") or 0.0),
            "drop_start_s": float(choose_drop_start(analysis)),
            "energy_curve_samples": samples,
            "sections": list(analysis.get("sections") or []),
        }
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_text(json.dumps(payload))
        except OSError:
            # Cache is best-effort; never let a write failure kill the call.
            pass
        return payload

    def recent_songs(self) -> list[dict[str, Any]]:
        """Return the LRU-sorted recent songs sidecar as `[{path, name, last_used_iso}, ...]`."""
        store = self._recents_store()
        data = store.read()
        items = data.get("songs") if isinstance(data, dict) else None
        if not isinstance(items, list):
            return []
        rows: list[dict[str, Any]] = []
        from datetime import datetime as _dt
        for it in items:
            if not isinstance(it, dict):
                continue
            path = it.get("path")
            if not isinstance(path, str):
                continue
            ts = it.get("last_used")
            try:
                ts_f = float(ts) if ts is not None else 0.0
            except (TypeError, ValueError):
                ts_f = 0.0
            try:
                iso = _dt.fromtimestamp(ts_f).isoformat() if ts_f > 0 else ""
            except (OSError, ValueError, OverflowError):
                iso = ""
            rows.append({
                "path": path,
                "name": Path(path).name,
                "last_used": ts_f,
                "last_used_iso": iso,
            })
        rows.sort(key=lambda r: r["last_used"], reverse=True)
        return rows

    # ---- song helpers (D3 + D4 plumbing) ----

    def _song_cache_dir(self) -> Path:
        """Where cached `analyze_song(path)` results live on disk."""
        from aftermovie.config import data_dir
        return data_dir() / "song-analysis"

    def _song_cache_path(self, path: Path) -> Path:
        """Cache file for `path` keyed by SHA1(`<abs-path>-<mtime_ns>`)."""
        import hashlib
        try:
            mtime_ns = path.stat().st_mtime_ns
        except OSError:
            mtime_ns = 0
        key_src = f"{path}-{mtime_ns}"
        key = hashlib.sha1(key_src.encode("utf-8")).hexdigest()
        return self._song_cache_dir() / f"{key}.json"

    def _cached_song_info(self, path: Path) -> dict[str, Any] | None:
        """Return the on-disk `song_info` cache for `path`, or None.

        Read-only — never triggers an analyze. Used by `current_song` and
        `list_candidate_songs` to opportunistically surface cached duration
        without paying the librosa boot.
        """
        cache_path = self._song_cache_path(path)
        if not cache_path.is_file():
            return None
        try:
            data = json.loads(cache_path.read_text())
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(data, dict):
            return None
        return data

    def _recents_store(self) -> "Any":
        """SidecarStore Adapter for `~/.aftermovie/recent-songs.json`."""
        from aftermovie.analyze.sidecar import SidecarStore
        folder = Path.home() / ".aftermovie"
        defaults: dict[str, Any] = {"songs": [], "version": RECENT_SONGS_VERSION}
        return SidecarStore(folder, RECENT_SONGS_FILENAME, defaults)

    def _touch_recent(self, path: Path) -> None:
        """Move `path` to the head of the recents list; cap at RECENT_SONGS_CAP.

        Each entry is `{path, last_used: epoch_seconds}`. We dedupe on
        `path` so re-picking the same file doesn't create a duplicate row.
        """
        store = self._recents_store()
        data = store.read()
        items = data.get("songs") if isinstance(data, dict) else None
        if not isinstance(items, list):
            items = []
        path_s = str(path)
        # Drop any existing row for this path before prepending the fresh one.
        kept = [it for it in items
                if isinstance(it, dict) and isinstance(it.get("path"), str)
                and it["path"] != path_s]
        kept.insert(0, {"path": path_s, "last_used": time.time()})
        # LRU eviction — keep only the most-recently-used N entries.
        kept = kept[:RECENT_SONGS_CAP]
        store.write({
            "songs": kept,
            "version": RECENT_SONGS_VERSION,
            "generated_by": "aftermovie-select",
        })

    # ---- import jobs ----

    def available_import_sources(self) -> list[dict[str, Any]]:
        """Return `[{name, label, available}]` for each known ImportSource.

        Lazy import of `aftermovie.import_sources` so the (parallel) backend
        Module landing late doesn't break the rest of the service. The HTTP
        Adapter catches `ModuleNotFoundError` and returns 503 to the GUI.
        """
        from aftermovie.import_sources import all_sources  # local: lazy
        rows: list[dict[str, Any]] = []
        for src in all_sources():
            try:
                avail = bool(src.available())
            except Exception:
                avail = False
            rows.append({
                "name": src.name,
                "label": src.label,
                "available": avail,
            })
        return rows

    def start_import(
        self,
        since: str,
        until: str,
        source_names: list[str],
        dest_parent: str | Path | None = None,
        dry_run: bool = False,
    ) -> ImportJob:
        """Kick off an import in a worker thread; return the new `ImportJob`.

        `since` / `until` are ISO `YYYY-MM-DD` strings; they're parsed here
        (a `ValueError` bubbles up so the HTTP Adapter can map it to 400).
        `source_names` selects which `ImportSource`s to drive; unknown names
        are silently dropped so a stale GUI selection doesn't error out.
        """
        from datetime import datetime as _dt, time as _time

        from aftermovie.import_sources import all_sources  # local: lazy

        # Date parsing — fromisoformat raises ValueError on garbage like "tomorrow".
        # For bare YYYY-MM-DD `until` dates, extend to end-of-day (23:59:59.999999)
        # so clips captured ON the `until` date are included (matches CLI).
        since_dt = _dt.fromisoformat(since)
        until_dt = _dt.fromisoformat(until)
        if len(until.strip()) == 10:
            until_dt = _dt.combine(until_dt.date(), _time.max)
        if until_dt < since_dt:
            raise ValueError(f"until ({until}) must not be before since ({since})")

        if not source_names:
            raise ValueError("at least one source name is required")

        # Filter `all_sources()` down to the user's selection, preserving the
        # order they requested so the worker's traversal is deterministic.
        by_name = {s.name: s for s in all_sources()}
        selected = [by_name[n] for n in source_names if n in by_name]
        if not selected:
            raise ValueError("none of the requested sources are known")

        parent = Path(dest_parent).expanduser() if dest_parent else (
            Path.home() / "Movies" / "aftermovie-imports"
        )
        dest_folder = parent / f"{since}_to_{until}"

        job = ImportJob(job_id=str(uuid.uuid4()), dest_folder=str(dest_folder))
        with self._import_jobs_lock:
            self._import_jobs[job.job_id] = job

        # Sources whose Adapter requires the process main thread
        # (ImageCaptureCore-based GoPro MTP) must run in a subprocess so
        # the CLI's own main thread can pump NSRunLoop. If any selected
        # source needs that, route the whole job through the subprocess
        # runner. Tests inject a custom `import_runner` to bypass this.
        needs_subprocess = (
            self._import_runner is _run_import_job
            and any(n.startswith("gopro_icc_") for n in source_names)
        )
        if needs_subprocess:
            worker = threading.Thread(
                target=_run_import_job_subprocess,
                args=(job, source_names, since, until, parent, dry_run),
                name=f"import-sub-{job.job_id[:8]}",
                daemon=True,
            )
        else:
            worker = threading.Thread(
                target=self._import_runner,
                args=(job, selected, since_dt, until_dt, dest_folder, dry_run),
                name=f"import-{job.job_id[:8]}",
                daemon=True,
            )
        worker.start()
        return job

    def import_status(self, job_id: str) -> dict[str, Any] | None:
        """Snapshot of import `job_id` as a JSON-friendly dict, or None."""
        with self._import_jobs_lock:
            job = self._import_jobs.get(job_id)
        if job is None:
            return None
        with job._lock:
            log_lines = list(job.log_tail)
            return {
                "job_id": job.job_id,
                "state": job.state,
                "copied": job.copied,
                "skipped": job.skipped,
                "failed": job.failed,
                "total": job.total,
                "dest_folder": job.dest_folder,
                "error": job.error,
                "log_tail": "\n".join(log_lines),
            }
