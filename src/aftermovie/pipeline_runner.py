"""Shared analyze → score → render orchestration used by both CLI and MCP.

Today both the `aftermovie auto` CLI subcommand and the MCP `auto` tool need
to drive the same three-stage pipeline. This module is the single source of
truth — `run_auto(...)` is the only entry point. Theme bundles are applied
here too, so the CLI's `--theme` flag and the MCP `auto(theme=...)` parameter
share one implementation.

The orchestration intentionally goes through the existing argparse-style
entry points (`cmd_analyze`, `cmd_score`, `cmd_render`) so the analyze /
score / render modules themselves stay untouched.
"""
from __future__ import annotations

import argparse
import json
import tempfile
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Callable

from aftermovie.analyze.clip import cmd_analyze
from aftermovie.config import (
    DEFAULT_CLIP_DB,
    DEFAULT_FPS,
    DEFAULT_MUSIC_DB,
    DEFAULT_RES,
)
from aftermovie.ffmpeg_cmd import log
from aftermovie.render.pipeline import ProgressEvent, cmd_render
from aftermovie.repos import PlanIdOpts, catalog_repo, plan_repo
from aftermovie.score.scorer import cmd_score
from aftermovie.themes import BASELINE_DEFAULTS as _THEME_DEFAULTS
from aftermovie.themes import ThemeResolver

# Re-export so callers can `from aftermovie.pipeline_runner import ProgressEvent`
# without reaching into render/pipeline.py — keeps the orchestration Module the
# one Seam progress flows through.
__all__ = [
    "AutoOpts", "ProgressEvent", "opts_from_namespace",
    "run_auto", "run_plan_only", "run_render_only",
]

ProgressCallback = Callable[[ProgressEvent], None]


@dataclass
class AutoOpts:
    """Knobs for `run_auto`. Each default matches the CLI built-in default —
    theme bundles only override fields still at these defaults."""

    aspect: str = "16:9"
    res: str = DEFAULT_RES
    fps: int = DEFAULT_FPS
    max_length: float | None = None
    still_duration: float = 2.5
    no_stills: bool = False
    audio_mix: str = "ducked"
    music_db: float = DEFAULT_MUSIC_DB
    clip_db: float = DEFAULT_CLIP_DB
    pace: str = "medium"
    transitions: str = "cut"
    no_speed_ramp: bool = False
    no_reframe: bool = False
    lut: str | None = None
    theme: str | None = None
    titles: str | None = None
    title_text: str | None = None
    source_cap: int = 1
    chronological: bool = True
    strict_chronological: bool = False  # no hook/climax reshuffle
    burst_window_s: float = 3.0
    visual_dup_threshold: int | None = None  # dHash bits; 0 = off, None = scorer default (8)
    stabilize: bool = False  # deshake gyro-shaky clips at prerender
    no_tonemap: bool = False  # disable automatic HDR->SDR tone-mapping
    start_at_drop: bool = False  # jump straight to song build/drop hook
    portrait_bg: str = "blur"  # blur | black for portrait clips in landscape
    no_polish: bool = False  # disable theme vignette/grain finishing
    telemetry_hud: bool = False  # overlay speed/G-force HUD on action peaks
    telemetry_unit: str = "kmh"  # kmh | mph
    no_clean_audio: bool = False  # disable outdoor wind-rumble cleanup on clip audio
    no_loudnorm_two_pass: bool = False  # disable 2-pass linear loudnorm mastering
    no_trim_silence: bool = False  # disable automatic silent-intro trimming
    no_phrase_snap: bool = False  # disable downbeat phrase-snap on explicit max_length
    drop_punch: bool | None = None  # None = auto (on for punchy), True/False = override
    preview: bool = False
    reveal: bool = True
    force_reanalyze: bool = False
    moments_per_source: int | None = None  # F3 ceiling; None = use scorer default (1)
    # Set True by callers that already ran `effective_config.resolve()` so
    # `_apply_theme` doesn't expand the theme a second time and overwrite an
    # explicit user override that happens to equal a built-in default.
    theme_resolved: bool = False


# Preview-mode overrides — applied after theme expansion so --preview wins.
_PREVIEW_RES_BY_ASPECT = {
    "16:9": "854x480",
    "9:16": "480x854",
    "1:1":  "480x480",
}
PREVIEW_FPS = 24
PREVIEW_MARKER = "[PREVIEW MODE — quarter-res, no LUT]"


def _apply_preview_overrides(opts: "AutoOpts") -> "AutoOpts":
    """Knock down resolution / fps / LUT / reframe for a fast iteration render."""
    if not opts.preview:
        return opts
    opts.res = _PREVIEW_RES_BY_ASPECT.get(opts.aspect, "854x480")
    opts.fps = PREVIEW_FPS
    opts.lut = None
    opts.no_reframe = True
    return opts


# The baseline-defaults snapshot used to detect "is this field still at its
# built-in default?" lives in `aftermovie.themes` (imported above as
# `_THEME_DEFAULTS`). The precedence logic lives there too — this Module
# only owns the AutoOpts dataclass <-> dict adapter glue.


def _apply_theme(opts: AutoOpts) -> AutoOpts:
    """If `opts.theme` is set (and not already resolved), fill in default theme fields."""
    if opts.theme_resolved:
        return opts
    current = {k: getattr(opts, k) for k in _THEME_DEFAULTS if hasattr(opts, k)}
    resolved = ThemeResolver.apply(opts.theme, current, _THEME_DEFAULTS)
    for k, v in resolved.items():
        setattr(opts, k, v)
    return opts


def opts_from_namespace(args: argparse.Namespace) -> AutoOpts:
    """Build an `AutoOpts` from an argparse Namespace, honouring whatever
    fields are present and falling back to dataclass defaults for the rest."""
    kwargs: dict = {}
    for f in fields(AutoOpts):
        if hasattr(args, f.name):
            kwargs[f.name] = getattr(args, f.name)
    return AutoOpts(**kwargs)


def run_render_only(plan: Path, output: Path, opts: AutoOpts | None = None,
                    *, progress_cb: ProgressCallback | None = None) -> Path:
    """Skip analyze + score; just dispatch `cmd_render` on an existing plan.

    Used by `aftermovie auto --from-plan` and `aftermovie render-from-plan`
    so a saved plan can be re-rendered without re-walking the source folder
    or re-scoring against the song. Honours `opts.reveal` for the macOS
    Finder reveal at the end (default True for parity with `run_auto`).
    """
    plan_path = Path(plan).expanduser().resolve()
    output_path = Path(output).expanduser().resolve()
    output_path.parent.mkdir(parents=True, exist_ok=True)

    r = argparse.Namespace(plan=str(plan_path), output=str(output_path))
    cmd_render(r, progress_cb=progress_cb)

    if opts is None or opts.reveal:
        _notify_and_reveal(output_path)
    return output_path


def run_plan_only(
    clips: Path,
    song: Path,
    opts: AutoOpts,
    *,
    progress_cb: ProgressCallback | None = None,
) -> tuple[dict, bool]:
    """Run analyze (cached) → score WITHOUT rendering.

    Returns `(plan_dict, catalog_cache_hit)`. Persists the plan in
    `plan_repo` so the GUI timeline and `run_render_only` can inspect/edit
    and render it directly.
    """
    opts = _apply_theme(opts)
    opts = _apply_preview_overrides(opts)

    clips_path = Path(clips).expanduser().resolve()
    song_path = Path(song).expanduser().resolve()

    with tempfile.TemporaryDirectory(prefix="aftermovie_plan_") as tmpdir:
        workdir = Path(tmpdir)
        catalog_path = workdir / "catalog.json"
        plan_path = workdir / "plan.json"

        cid = catalog_repo.id_for(clips_path)
        cached_path = catalog_repo.path_for_id(cid)
        cache_hit = cached_path.is_file() and not opts.force_reanalyze
        if cache_hit:
            log(f"Using cached catalog {cid}")
            catalog_repo.copy_into(cid, catalog_path)
        else:
            a = argparse.Namespace(
                clips=str(clips_path),
                out=str(catalog_path),
                still_duration=opts.still_duration,
                no_stills=opts.no_stills,
            )
            cmd_analyze(a)
            try:
                catalog = json.loads(catalog_path.read_text())
                if isinstance(catalog, dict):
                    catalog_repo.put(clips_path, catalog)
                    catalog_path.write_text(json.dumps(catalog, indent=2))
                    log(f"Cached catalog {cid}")
            except (OSError, ValueError) as e:
                log(f"  ! could not cache catalog {cid}: {type(e).__name__}: {e}")

        if progress_cb is not None:
            progress_cb(ProgressEvent(stage="score", stage_index=1, stage_total=1, fraction_in_stage=0.5))

        s = argparse.Namespace(
            catalog=str(catalog_path),
            song=str(song_path),
            out=str(plan_path),
            max_length=opts.max_length,
            aspect=opts.aspect,
            res=opts.res,
            fps=opts.fps,
            lut=opts.lut,
            theme=opts.theme,
            music_db=opts.music_db,
            clip_db=opts.clip_db,
            no_speed_ramp=opts.no_speed_ramp,
            audio_mix=opts.audio_mix,
            pace=opts.pace,
            transitions=opts.transitions,
            titles=opts.titles,
            title_text=opts.title_text,
            no_reframe=opts.no_reframe,
            source_cap=opts.source_cap,
            chronological=opts.chronological,
            strict_chronological=opts.strict_chronological,
            burst_window_s=opts.burst_window_s,
            visual_dup_threshold=opts.visual_dup_threshold,
            moments_per_source=opts.moments_per_source,
            stabilize=opts.stabilize,
            no_tonemap=opts.no_tonemap,
            start_at_drop=opts.start_at_drop,
            portrait_bg=opts.portrait_bg,
            no_polish=opts.no_polish,
            telemetry_hud=opts.telemetry_hud,
            telemetry_unit=opts.telemetry_unit,
            no_clean_audio=opts.no_clean_audio,
            no_loudnorm_two_pass=opts.no_loudnorm_two_pass,
            no_trim_silence=opts.no_trim_silence,
            no_phrase_snap=opts.no_phrase_snap,
            drop_punch=opts.drop_punch,
            preview=opts.preview,
        )
        cmd_score(s)
        plan = json.loads(plan_path.read_text())
        id_opts = PlanIdOpts(opts.theme, opts.max_length, opts.aspect, seed=0)
        if isinstance(plan, dict):
            plan_repo.put(cid, song_path, id_opts, plan)
        return plan, cache_hit


def run_auto(clips: Path, song: Path, output: Path, opts: AutoOpts,
             *, progress_cb: ProgressCallback | None = None) -> Path:
    """Full analyze → score → render. Returns the output path on success.

    Applies the theme bundle (if `opts.theme` is set) before dispatching, so
    callers don't need to worry about expansion order. Intermediate catalog
    and plan JSON files are written under a temp dir that survives the call
    (logged on completion).
    """
    opts = _apply_theme(opts)
    opts = _apply_preview_overrides(opts)
    if opts.preview:
        log(PREVIEW_MARKER)

    clips_path = Path(clips).expanduser().resolve()
    song_path = Path(song).expanduser().resolve()
    output_path = Path(output).expanduser().resolve()
    output_path.parent.mkdir(parents=True, exist_ok=True)

    workdir = Path(tempfile.mkdtemp(prefix="aftermovie_auto_"))
    log(f"Working dir: {workdir}")
    catalog_path = workdir / "catalog.json"
    plan_path = workdir / "plan.json"

    # 1) analyze — consult the Catalog Repository's on-disk cache first.
    # IDs are content-derived (folder path + file list + sizes + mtimes),
    # so a hit means the source tree is byte-identical to the prior run.
    # `--force-analyze` / `opts.force_reanalyze=True` bypass the cache.
    cid = catalog_repo.id_for(clips_path)
    cached_path = catalog_repo.path_for_id(cid)
    if cached_path.is_file() and not opts.force_reanalyze:
        log(f"Using cached catalog {cid}")
        catalog_repo.copy_into(cid, catalog_path)
    else:
        a = argparse.Namespace(
            clips=str(clips_path),
            out=str(catalog_path),
            still_duration=opts.still_duration,
            no_stills=opts.no_stills,
        )
        cmd_analyze(a)
        # Hand the freshly-written catalog to the repository — `put` stamps
        # `_aftermovie.catalog_id` and persists into the cache. Best-effort:
        # a malformed catalog falls through to the score stage unchanged.
        try:
            catalog = json.loads(catalog_path.read_text())
            if isinstance(catalog, dict):
                catalog_repo.put(clips_path, catalog)
                catalog_path.write_text(json.dumps(catalog, indent=2))
                log(f"Cached catalog {cid}")
        except (OSError, ValueError) as e:
            log(f"  ! could not cache catalog {cid}: {type(e).__name__}: {e}")

    # 2) score
    if progress_cb is not None:
        progress_cb(ProgressEvent(stage="score", stage_index=1, stage_total=1, fraction_in_stage=0.0))
    s = argparse.Namespace(
        catalog=str(catalog_path),
        song=str(song_path),
        out=str(plan_path),
        max_length=opts.max_length,
        aspect=opts.aspect,
        res=opts.res,
        fps=opts.fps,
        lut=opts.lut,
        theme=opts.theme,
        music_db=opts.music_db,
        clip_db=opts.clip_db,
        no_speed_ramp=opts.no_speed_ramp,
        audio_mix=opts.audio_mix,
        pace=opts.pace,
        transitions=opts.transitions,
        titles=opts.titles,
        title_text=opts.title_text,
        no_reframe=opts.no_reframe,
        source_cap=opts.source_cap,
        chronological=opts.chronological,
        strict_chronological=opts.strict_chronological,
        burst_window_s=opts.burst_window_s,
        visual_dup_threshold=opts.visual_dup_threshold,
        moments_per_source=opts.moments_per_source,
        stabilize=opts.stabilize,
        no_tonemap=opts.no_tonemap,
        start_at_drop=opts.start_at_drop,
        portrait_bg=opts.portrait_bg,
        no_polish=opts.no_polish,
        telemetry_hud=opts.telemetry_hud,
        telemetry_unit=opts.telemetry_unit,
        no_clean_audio=opts.no_clean_audio,
        no_loudnorm_two_pass=opts.no_loudnorm_two_pass,
        no_trim_silence=opts.no_trim_silence,
        no_phrase_snap=opts.no_phrase_snap,
        drop_punch=opts.drop_punch,
        preview=opts.preview,
    )
    cmd_score(s)
    if progress_cb is not None:
        progress_cb(ProgressEvent(stage="score", stage_index=1, stage_total=1, fraction_in_stage=1.0))

    # Hand the freshly-scored plan to the Plan Repository. Scoring is cheap
    # so we always re-score and never skip, but `put` stamps the plan with
    # both ids and persists it under the canonical plan-dir name — that's
    # what the GUI's /api/plan endpoint reads back.
    id_opts = PlanIdOpts(opts.theme, opts.max_length, opts.aspect, seed=0)
    try:
        plan = json.loads(plan_path.read_text())
        if isinstance(plan, dict):
            plan_repo.put(cid, song_path, id_opts, plan)
            plan_path.write_text(json.dumps(plan, indent=2))
    except (OSError, ValueError) as e:
        pid = plan_repo.id_for(cid, song_path, opts.theme, opts.max_length,
                               opts.aspect, 0)
        log(f"  ! could not cache plan {pid}: {type(e).__name__}: {e}")

    # 3) render
    r = argparse.Namespace(plan=str(plan_path), output=str(output_path))
    cmd_render(r, progress_cb=progress_cb)

    log(f"Intermediate files preserved in: {workdir}")
    if opts.reveal:
        _notify_and_reveal(output_path)
    return output_path


def _aspect_resolution(aspect: str, base_res: str) -> str:
    """Scale `base_res` orientation cleanly for each aspect in multi-aspect export."""
    try:
        bw, bh = (int(x) for x in base_res.split("x"))
    except ValueError:
        bw, bh = 1920, 1080
    long_side = max(bw, bh)
    short_side = min(bw, bh)
    if aspect == "9:16":
        return f"{short_side}x{long_side}"
    if aspect == "1:1":
        return f"{short_side}x{short_side}"
    return f"{long_side}x{short_side}"


def run_multi_aspect(
    clips: Path,
    song: Path,
    base_output: Path,
    opts: AutoOpts,
    aspects: list[str],
    *,
    progress_cb: ProgressCallback | None = None,
) -> list[Path]:
    """Score once and render multiple aspect ratios (e.g. `16:9` + `9:16`) from one Plan.

    Reuses the cached Catalog, Song analysis, and Plan Entries across every aspect,
    automatically applying face-tracked reframing for `9:16` and blurred vertical
    backdrops for `16:9`. Emits `<stem>-16x9.mp4`, `<stem>-9x16.mp4`, etc.
    """
    from dataclasses import replace

    valid = [a.strip() for a in aspects if a.strip() in ("16:9", "9:16", "1:1")]
    if not valid:
        raise ValueError(f"No valid aspects in {aspects!r}; expected 16:9, 9:16, or 1:1")
    if len(valid) == 1:
        single_opts = replace(opts, aspect=valid[0], res=_aspect_resolution(valid[0], opts.res))
        return [run_auto(clips, song, base_output, single_opts, progress_cb=progress_cb)]

    # Analyze & score once via `run_plan_only`.
    plan_opts = replace(opts, aspect=valid[0], reveal=False)
    plan, _cache_hit = run_plan_only(clips, song, plan_opts, progress_cb=progress_cb)

    base_out = Path(base_output).expanduser().resolve()
    base_out.parent.mkdir(parents=True, exist_ok=True)
    suffix = base_out.suffix or ".mp4"
    outputs: list[Path] = []

    with tempfile.TemporaryDirectory(prefix="aftermovie_multi_") as tmpdir:
        tmp = Path(tmpdir)
        for asp in valid:
            tag = asp.replace(":", "x")
            out_path = base_out.parent / f"{base_out.stem}-{tag}{suffix}"
            asp_plan = dict(plan)
            asp_plan["aspect"] = asp
            asp_plan["resolution"] = (
                _PREVIEW_RES_BY_ASPECT.get(asp, "854x480")
                if opts.preview else _aspect_resolution(asp, opts.res)
            )
            plan_file = tmp / f"plan_{tag}.json"
            plan_file.write_text(json.dumps(asp_plan, indent=2))
            log(f"Multi-aspect export [{asp}] → {out_path.name}")
            r = argparse.Namespace(plan=str(plan_file), output=str(out_path))
            cmd_render(r, progress_cb=progress_cb)
            outputs.append(out_path)

    if opts.reveal and outputs:
        _notify_and_reveal(outputs[0])
    return outputs


def _notify_and_reveal(output_path: Path) -> None:
    """macOS-only: post a notification and reveal the file in Finder.

    No-op on non-tty / non-macOS / when osascript isn't available, so the MCP
    server and CI runs stay quiet.
    """
    import shutil
    import subprocess
    import sys

    if not sys.stdout.isatty():
        return
    if sys.platform != "darwin":
        return
    osa = shutil.which("osascript")
    if osa:
        safe_name = output_path.name.replace("\\", "\\\\").replace('"', '\\"')
        try:
            subprocess.run(
                [osa, "-e",
                 f'display notification "{safe_name} ready" '
                 f'with title "aftermovie"'],
                check=False, capture_output=True, timeout=5,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
    op = shutil.which("open")
    if op:
        try:
            subprocess.run([op, "-R", str(output_path)],
                           check=False, capture_output=True, timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            pass
