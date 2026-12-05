"""FastMCP server exposing aftermovie's analyze → plan → render pipeline as tools.

The MCP server is the preferred interface for Claude Code; the CLI is the
fallback. Both call the same underlying functions in `aftermovie.analyze`,
`aftermovie.score`, and `aftermovie.render`.
"""
from __future__ import annotations

import argparse
from dataclasses import asdict
from pathlib import Path
from typing import Any

try:
    # mcp >= 2.0 renamed FastMCP → MCPServer
    from mcp.server.mcpserver import MCPServer as _MCPServer
except ImportError:
    from mcp.server.fastmcp import FastMCP as _MCPServer  # type: ignore[no-redef]

from aftermovie.analyze.analyze_cache import analyze_cache
from aftermovie.analyze.clip import (
    _STILL_ORIGIN,
    _analyze_clip_for_pool,
    discover_sources,
)
from aftermovie.analyze.duplicates import group_duplicates
from aftermovie.analyze.parallel import choose_max_workers, parallel_analyze
from aftermovie.analyze.preferences import load_preferences
from aftermovie.config import (
    DEFAULT_TARGET_LEN_S,
    THEMES,
    VIDEO_EXTS,
    list_luts,
)
from aftermovie.effective_config import resolve as resolve_config
from aftermovie.env_config import load_env_file
from aftermovie.mcp_server import jobs
from aftermovie.pipeline_runner import opts_from_namespace, run_auto
from aftermovie.render.chip import detect_chip
from aftermovie.render.pipeline import cmd_render
from aftermovie.render.transitions import decide_transitions
from aftermovie.repos import PlanIdOpts, catalog_repo, plan_repo
from aftermovie.score.scorer import (
    _infer_clips_root,
    build_plan,
    mark_audio_storytelling,
    mark_drop_punches,
)
from aftermovie.score.song import analyze_song, choose_song_start, snap_length_to_phrase

# Match the CLI: load the env file into the process env on import so render-
# time code paths that read os.environ.get(...) (e.g. AUDIO_INTEREST_THRESHOLD)
# see user-configured values. The actual config-resolution still happens
# through `resolve_config(...)` per tool call, so MCP and CLI cannot diverge.
load_env_file()

mcp = _MCPServer("aftermovie")


# ---- read-only tools -------------------------------------------------------

@mcp.tool(description="List the built-in theme presets (LUT + audio + ramp policy).")
def list_themes() -> dict[str, Any]:
    return {"themes": [{"name": name, **{k: v for k, v in t.items()}}
                       for name, t in THEMES.items()]}


@mcp.tool(description="List the available color LUTs.")
def aftermovie_list_luts() -> dict[str, Any]:
    return {"luts": list_luts()}


@mcp.tool(description="Fetch a single clip's ClipInfo from a saved catalog.")
def inspect_clip(catalog_id: str, clip_index: int) -> dict[str, Any]:
    catalog = catalog_repo.load(catalog_id)
    clips = catalog.get("clips", [])
    if clip_index < 0 or clip_index >= len(clips):
        raise IndexError(f"clip_index {clip_index} out of range (have {len(clips)})")
    return clips[clip_index]


@mcp.tool(description="Fetch a saved plan. If include_entries=False only return the summary.")
def get_plan(plan_id: str, include_entries: bool = True) -> dict[str, Any]:
    plan = plan_repo.load(plan_id)
    if not include_entries:
        plan = {k: v for k, v in plan.items() if k != "entries"}
    return plan


# ---- jobs ------------------------------------------------------------------

@mcp.tool(description="Scan a folder for video clips + standalone stills "
                      "(HEIC/JPG/PNG materialized as 2.5s Ken-Burns clips). "
                      "Live Photo pairs (HEIC + same-stem MOV) keep only the MOV. "
                      "Returns a job_id; poll with get_job.")
def analyze_folder(
    path: str,
    force_reanalyze: bool = False,
    still_duration_s: float | None = None,
    include_stills: bool | None = None,
) -> dict[str, Any]:
    # Resolve still-handling knobs through the same chain the CLI uses.
    # None means "caller didn't pass a value" -> fall back to env/builtin.
    cfg = resolve_config(cli_overrides={
        "still_duration": still_duration_s,
        "no_stills": (not include_stills) if include_stills is not None else None,
    })
    still_duration_s = cfg.still_duration
    include_stills = not cfg.no_stills

    folder = Path(path).expanduser().resolve()
    if not folder.is_dir():
        raise FileNotFoundError(f"not a directory: {folder}")
    catalog_id = catalog_repo.id_for(folder)

    if not force_reanalyze and catalog_repo.get(folder) is not None:
        return {"job_id": None, "catalog_id": catalog_id, "cached": True}

    def _work(cancel):
        files = discover_sources(folder, still_duration_s=still_duration_s,
                                 include_stills=include_stills)
        if not files:
            raise FileNotFoundError(
                f"no usable files in {folder} "
                f"(videos: {sorted(VIDEO_EXTS)}; stills: heic/jpg/png — toggle with include_stills)"
            )
        if cancel.is_set():
            return {"catalog_id": catalog_id, "cancelled": True}

        # Reuse per-clip analyze_cache and parallel worker pool just like CLI.
        slots: list[dict[str, Any] | None] = [None] * len(files)
        to_compute: list[tuple[int, Path]] = []
        for idx, f in enumerate(files):
            try:
                key = analyze_cache.key_for(f)
            except OSError:
                to_compute.append((idx, f))
                continue
            hit = analyze_cache.get(key)
            if hit is not None:
                slots[idx] = hit
            else:
                to_compute.append((idx, f))

        warnings: list[str] = []
        if to_compute and not cancel.is_set():
            n_workers = max(1, min(choose_max_workers(detect_chip()), len(to_compute)))
            work_items = [
                (str(p), str(_STILL_ORIGIN[str(p)]) if str(p) in _STILL_ORIGIN else None)
                for _slot, p in to_compute
            ]
            results = parallel_analyze(
                work_items, _analyze_clip_for_pool, max_workers=n_workers,
            )
            for (slot, f), info in zip(to_compute, results):
                if info is None:
                    warnings.append(f"skipped {f.name}")
                    continue
                slots[slot] = asdict(info)
                try:
                    analyze_cache.put(analyze_cache.key_for(f), info)
                except OSError:
                    pass

        if cancel.is_set():
            # Never persist a partial catalog on cancellation.
            return {"catalog_id": catalog_id, "cancelled": True}

        clips = [c for c in slots if c is not None]
        groups = group_duplicates([(c["path"], c.get("phash")) for c in clips])
        for c in clips:
            c["duplicate_group"] = groups.get(c["path"])
        catalog = {"clips": clips, "folder": str(folder)}
        catalog_repo.put(folder, catalog)
        return {
            "catalog_id": catalog_id,
            "n_clips": len(clips),
            "n_skipped": len(warnings),
            "warnings": warnings,
        }

    job_id = jobs.start_job("analyze_folder", _work)
    return {"job_id": job_id, "catalog_id": catalog_id, "cached": False}


@mcp.tool(description="Propose an edit plan from a catalog + song + theme. "
                      "Synchronous — returns plan_id + summary.")
def propose_plan(
    catalog_id: str,
    song_path: str,
    theme: str | None = None,
    target_length_s: float | None = None,
    aspect: str | None = None,
    audio_mix: str | None = None,
    pace: str | None = None,
    transitions: str | None = None,
    titles: list[dict[str, Any]] | None = None,
    reframe: bool | None = None,
    source_cap: int | None = None,
    moments_per_source: int | None = None,
    visual_dup_threshold: int | None = None,
    burst_window_s: float | None = None,
    chronological: bool | None = None,
    strict_chronological: bool | None = None,
    stabilize: bool | None = None,
    tonemap: bool | None = None,
    start_at_drop: bool | None = None,
    portrait_bg: str | None = None,
    polish: bool | None = None,
    telemetry_hud: bool | None = None,
    telemetry_unit: str | None = None,
    clean_audio: bool | None = None,
    loudnorm_two_pass: bool | None = None,
    trim_silence: bool | None = None,
    phrase_snap: bool | None = None,
    drop_punch: bool | None = None,
    auto_titles: bool = False,
    chapters: bool = False,
    title_text: str | None = None,
    preview: bool | None = None,
    seed: int = 0,
) -> dict[str, Any]:
    cfg = resolve_config(
        cli_overrides={
            "aspect": aspect,
            "audio_mix": audio_mix,
            "pace": pace,
            "transitions": transitions,
            "max_length": target_length_s,
            "no_reframe": (not reframe) if reframe is not None else None,
            "source_cap": source_cap,
            "moments_per_source": moments_per_source,
            "visual_dup_threshold": visual_dup_threshold,
            "burst_window_s": burst_window_s,
            "chronological": chronological,
            "strict_chronological": strict_chronological,
            "stabilize": stabilize,
            "no_tonemap": (not tonemap) if tonemap is not None else None,
            "start_at_drop": start_at_drop,
            "portrait_bg": portrait_bg,
            "no_polish": (not polish) if polish is not None else None,
            "telemetry_hud": telemetry_hud,
            "telemetry_unit": telemetry_unit,
            "no_clean_audio": (not clean_audio) if clean_audio is not None else None,
            "no_loudnorm_two_pass": (not loudnorm_two_pass) if loudnorm_two_pass is not None else None,
            "no_trim_silence": (not trim_silence) if trim_silence is not None else None,
            "no_phrase_snap": (not phrase_snap) if phrase_snap is not None else None,
            "drop_punch": drop_punch,
            "preview": preview,
        },
        theme=theme,
    )

    catalog = catalog_repo.load(catalog_id)
    song_resolved = Path(song_path).expanduser().resolve()
    song = analyze_song(song_resolved)
    song_dur = float(song.get("duration_s") or 0.0)
    if cfg.max_length is None:
        target = song_dur if song_dur > 0 else float(DEFAULT_TARGET_LEN_S)
    else:
        target = min(song_dur if song_dur > 0 else float(DEFAULT_TARGET_LEN_S),
                     float(cfg.max_length))

    folder_hint = catalog.get("folder")
    clips_root = Path(folder_hint) if isinstance(folder_hint, str) else _infer_clips_root(catalog)
    preferences = load_preferences(clips_root) if clips_root and clips_root.is_dir() else None

    build_kwargs: dict[str, Any] = {
        "pace": cfg.pace,
        "source_cap": cfg.source_cap,
        "chronological": cfg.chronological,
        "burst_window_s": cfg.burst_window_s,
        "hook": not cfg.strict_chronological,
        "climax": not cfg.strict_chronological,
        "preferences": preferences,
        "moments_per_source": cfg.moments_per_source,
        "stabilize": cfg.stabilize,
    }
    if cfg.visual_dup_threshold is not None:
        build_kwargs["visual_dup_threshold"] = cfg.visual_dup_threshold

    song_start_s = choose_song_start(
        song,
        start_at_drop=cfg.start_at_drop,
        target_len=target,
        trim_silence=not cfg.no_trim_silence,
    )
    if cfg.max_length is not None and not cfg.no_phrase_snap:
        target = snap_length_to_phrase(song, target, song_start_s=song_start_s)
    if cfg.start_at_drop or song_start_s > float(song["intro_end_s"]) + 0.05:
        build_kwargs["start_s"] = song_start_s

    entries = build_plan(catalog, song, target_len=target,
                         no_speed_ramp=cfg.no_speed_ramp, **build_kwargs)
    resolved_titles = list(titles or [])
    if chapters:
        from aftermovie.render.titles import auto_chapter_titles
        resolved_titles = auto_chapter_titles(entries) + resolved_titles
    if cfg.transitions in ("auto", "soft"):
        decide_transitions(entries, song, mode=cfg.transitions)
    mark_audio_storytelling(entries)
    drop_punch_enabled = (
        ((cfg.theme or "").strip().lower() == "punchy")
        if cfg.drop_punch is None else bool(cfg.drop_punch)
    )
    mark_drop_punches(entries, song, enabled=drop_punch_enabled)

    if auto_titles:
        from aftermovie.render.titles import auto_trip_titles
        resolved_titles = auto_trip_titles(catalog, clips_root, title_text=title_text) + resolved_titles

    id_opts = PlanIdOpts(cfg.theme, target, cfg.aspect, seed=seed)
    plan_id = plan_repo.id_for(catalog_id, song_resolved, cfg.theme, target,
                               cfg.aspect, seed)
    plan = {
        "plan_id": plan_id,
        "catalog_id": catalog_id,
        "song": str(song_resolved),
        "song_meta": song,
        "theme": cfg.theme or "cinematic",
        "target_length_s": target,
        "aspect": cfg.aspect,
        "resolution": cfg.res,
        "fps": cfg.fps,
        "lut": cfg.lut,
        "music_db": cfg.music_db,
        "clip_db": cfg.clip_db,
        "audio_mix": cfg.audio_mix,
        "pace": cfg.pace,
        "transitions": cfg.transitions,
        "titles": resolved_titles,
        "reframe": not cfg.no_reframe,
        "tonemap": not cfg.no_tonemap,
        "start_at_drop": cfg.start_at_drop,
        "portrait_bg": cfg.portrait_bg,
        "polish": not cfg.no_polish,
        "telemetry_hud": cfg.telemetry_hud,
        "telemetry_unit": cfg.telemetry_unit,
        "clean_audio": not cfg.no_clean_audio,
        "loudnorm_two_pass": not cfg.no_loudnorm_two_pass,
        "drop_punch": drop_punch_enabled,
        "preview": cfg.preview,
        "song_start_s": float(song_start_s),
        "entries": entries,
    }
    # Use put() so `_aftermovie.catalog_id` + `plan_id` are stamped (GUI /api/plan finds it).
    plan_repo.put(catalog_id, song_resolved, id_opts, plan)
    sources = sorted({e["source"] for e in entries})
    return {
        "plan_id": plan_id,
        "summary": {
            "n_cuts": len(entries),
            "total_length_s": target,
            "sources_used": len(sources),
            "bpm": round(song["tempo_bpm"], 1),
        },
    }


# ---- tweak ops -------------------------------------------------------------

def _recompute_plan_timing(entries: list[dict[str, Any]]) -> None:
    """Recompute monotonic `beat_time_s` and tail `fade_out_s` after edits."""
    t = 0.0
    for idx, e in enumerate(entries):
        e["beat_time_s"] = round(t, 4)
        dur = float(e.get("out_duration_s", max(0.2, float(e.get("end_s", 2.0)) - float(e.get("start_s", 0.0)))))
        t += dur
        if idx == len(entries) - 1:
            e["fade_out_s"] = round(min(1.0, dur * 0.6), 3)
        else:
            e.pop("fade_out_s", None)


@mcp.tool(description="Apply tweak operations to a plan; returns a new plan_id. "
                      "Ops: {op:'exclude_source', source}, {op:'remove_entry', index}, "
                      "{op:'reorder', from_index, to_index}, {op:'set', path, value}, "
                      "{op:'swap', beat_index, with_candidate_rank}, "
                      "{op:'pin', beat_index, source, start_s, end_s}, "
                      "{op:'add_title', kind, text, duration_s?, at_s?}.")
def tweak_plan(plan_id: str, ops: list[dict[str, Any]]) -> dict[str, Any]:
    import copy

    plan = plan_repo.load(plan_id)
    new_plan = copy.deepcopy(plan)
    diff: list[str] = []
    timing_dirty = False

    for op in ops:
        kind = op.get("op")
        if kind == "exclude_source":
            src = op["source"]
            before = len(new_plan["entries"])
            new_plan["entries"] = [
                e for e in new_plan["entries"]
                if e.get("source") != src and e.get("origin_still") != src
            ]
            timing_dirty = True
            diff.append(f"excluded {src} ({before - len(new_plan['entries'])} cuts removed)")
        elif kind == "remove_entry":
            idx = int(op["index"])
            if idx < 0 or idx >= len(new_plan["entries"]):
                raise IndexError(f"entry index {idx} out of range")
            removed = new_plan["entries"].pop(idx)
            timing_dirty = True
            diff.append(f"removed entry[{idx}] ({removed.get('source')})")
        elif kind == "reorder":
            src_i = int(op["from_index"])
            dst_i = int(op["to_index"])
            n_ent = len(new_plan["entries"])
            if not (0 <= src_i < n_ent) or not (0 <= dst_i < n_ent):
                raise IndexError(f"reorder indices ({src_i} -> {dst_i}) out of range for {n_ent} entries")
            item = new_plan["entries"].pop(src_i)
            new_plan["entries"].insert(dst_i, item)
            timing_dirty = True
            diff.append(f"moved entry {src_i} → {dst_i}")
        elif kind == "set":
            path = op["path"]
            value = op["value"]
            _set_path(new_plan, path, value)
            diff.append(f"set {path}={value}")
        elif kind == "swap":
            idx = int(op["beat_index"])
            rank = int(op.get("with_candidate_rank", 1))
            _swap_at(new_plan, idx, rank)
            timing_dirty = True
            diff.append(f"swapped entry[{idx}] with rank {rank}")
        elif kind == "pin":
            idx = int(op["beat_index"])
            if idx < 0 or idx >= len(new_plan["entries"]):
                raise IndexError(f"entry index {idx} out of range")
            e = new_plan["entries"][idx]
            e["source"] = op["source"]
            e["start_s"] = float(op["start_s"])
            e["end_s"] = float(op["end_s"])
            e["pinned"] = True
            # Clear stale source-specific metadata from the replaced clip.
            for stale_key in ("face_bboxes", "origin_still", "source_width", "source_height"):
                e.pop(stale_key, None)
            diff.append(f"pinned entry[{idx}] to {op['source']}")
        elif kind == "add_title":
            new_plan.setdefault("titles", []).append({
                "kind": op.get("kind", "intro"),
                "text": op.get("text", ""),
                "duration_s": float(op.get("duration_s", 2.0)),
                "at_s": float(op["at_s"]) if "at_s" in op else None,
            })
            diff.append(f"added title kind={op.get('kind')} text={op.get('text', '')!r}")
        else:
            raise ValueError(f"unknown op: {kind}")

    if timing_dirty and new_plan["entries"]:
        _recompute_plan_timing(new_plan["entries"])

    # new id: derive from old id + ops payload
    import hashlib
    import json as _json
    seed = plan_id + _json.dumps(ops, sort_keys=True)
    new_id = hashlib.sha1(seed.encode()).hexdigest()[:12]
    new_plan["plan_id"] = new_id
    if isinstance(new_plan.get("_aftermovie"), dict):
        new_plan["_aftermovie"]["plan_id"] = new_id
    plan_repo.save_raw(new_id, new_plan)
    return {"plan_id": new_id, "diff": diff}


def _set_path(obj: dict[str, Any], path: str, value: Any) -> None:
    """Tiny dotted/indexed path setter — 'music_db', 'entries[3].speed'."""
    parts: list[Any] = []
    for chunk in path.split("."):
        if "[" in chunk and chunk.endswith("]"):
            name, idx = chunk[:-1].split("[")
            parts.append(name)
            parts.append(int(idx))
        else:
            parts.append(chunk)
    cur: Any = obj
    for p in parts[:-1]:
        cur = cur[p]
    cur[parts[-1]] = value


def _swap_at(plan: dict[str, Any], idx: int, rank: int) -> None:
    """Swap entries[idx] with the rank-th (1-based) highest-scoring other entry."""
    entries = plan["entries"]
    if idx < 0 or idx >= len(entries):
        raise IndexError(f"entry index {idx} out of range")
    if rank < 1:
        raise ValueError(f"rank must be >= 1, got {rank}")
    pool = sorted(
        ((i, e) for i, e in enumerate(entries) if i != idx),
        key=lambda kv: kv[1].get("score", 0),
        reverse=True,
    )
    if not pool or rank > len(pool):
        raise ValueError(f"no entry of rank {rank} available to swap")
    j, _other = pool[rank - 1]
    entries[idx], entries[j] = entries[j], entries[idx]


# ---- render job -----------------------------------------------------------

@mcp.tool(description="Render a plan to an MP4. Returns a job_id; poll with get_job.")
def render_plan(plan_id: str, output_path: str) -> dict[str, Any]:
    plan = plan_repo.load(plan_id)
    out = Path(output_path).expanduser().resolve()

    def _work(cancel):
        # Write plan to a temp file for cmd_render's argparse contract.
        import json as _json
        import tempfile

        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as tf:
            tf.write(_json.dumps(plan))
            plan_tmp = tf.name
        try:
            args = argparse.Namespace(plan=plan_tmp, output=str(out))
            cmd_render(args)
        finally:
            try:
                Path(plan_tmp).unlink()
            except OSError:
                pass

        from aftermovie.ffmpeg_cmd import ffprobe_json
        info = ffprobe_json(out)
        return {
            "output_path": str(out),
            "duration_s": float(info.get("format", {}).get("duration", 0)),
            "streams": [
                {"codec_type": s.get("codec_type"), "codec_name": s.get("codec_name")}
                for s in info.get("streams", [])
            ],
        }

    job_id = jobs.start_job("render_plan", _work)
    return {"job_id": job_id}


# ---- one-shot auto --------------------------------------------------------

@mcp.tool(description="One-shot analyze → score → render for a clips folder + song. "
                      "Same orchestration and env-file precedence as `aftermovie auto`. "
                      "Returns a job_id; poll with get_job.")
def auto(
    clips: str,
    song: str,
    output: str,
    theme: str | None = None,
    aspect: str | None = None,
    res: str | None = None,
    fps: int | None = None,
    max_length: float | None = None,
    still_duration: float | None = None,
    no_stills: bool | None = None,
    audio_mix: str | None = None,
    music_db: float | None = None,
    clip_db: float | None = None,
    pace: str | None = None,
    transitions: str | None = None,
    no_speed_ramp: bool | None = None,
    no_reframe: bool | None = None,
    lut: str | None = None,
    titles: str | None = None,
    title_text: str | None = None,
    source_cap: int | None = None,
    moments_per_source: int | None = None,
    visual_dup_threshold: int | None = None,
    burst_window_s: float | None = None,
    chronological: bool | None = None,
    strict_chronological: bool | None = None,
    stabilize: bool | None = None,
    no_tonemap: bool | None = None,
    start_at_drop: bool | None = None,
    portrait_bg: str | None = None,
    no_polish: bool | None = None,
    telemetry_hud: bool | None = None,
    telemetry_unit: str | None = None,
    no_clean_audio: bool | None = None,
    no_loudnorm_two_pass: bool | None = None,
    no_trim_silence: bool | None = None,
    no_phrase_snap: bool | None = None,
    drop_punch: bool | None = None,
    preview: bool | None = None,
    force_reanalyze: bool = False,
) -> dict[str, Any]:
    clips_path = Path(clips).expanduser().resolve()
    song_path = Path(song).expanduser().resolve()
    output_path = Path(output).expanduser().resolve()
    if not clips_path.is_dir():
        raise FileNotFoundError(f"not a directory: {clips_path}")
    if not song_path.is_file():
        raise FileNotFoundError(f"song not found: {song_path}")

    cfg = resolve_config(
        cli_overrides={
            "aspect": aspect,
            "res": res,
            "fps": fps,
            "max_length": max_length,
            "still_duration": still_duration,
            "no_stills": no_stills,
            "audio_mix": audio_mix,
            "music_db": music_db,
            "clip_db": clip_db,
            "pace": pace,
            "transitions": transitions,
            "no_speed_ramp": no_speed_ramp,
            "no_reframe": no_reframe,
            "lut": lut,
            "source_cap": source_cap,
            "moments_per_source": moments_per_source,
            "visual_dup_threshold": visual_dup_threshold,
            "burst_window_s": burst_window_s,
            "chronological": chronological,
            "strict_chronological": strict_chronological,
            "stabilize": stabilize,
            "no_tonemap": no_tonemap,
            "start_at_drop": start_at_drop,
            "portrait_bg": portrait_bg,
            "no_polish": no_polish,
            "telemetry_hud": telemetry_hud,
            "telemetry_unit": telemetry_unit,
            "no_clean_audio": no_clean_audio,
            "no_loudnorm_two_pass": no_loudnorm_two_pass,
            "no_trim_silence": no_trim_silence,
            "no_phrase_snap": no_phrase_snap,
            "drop_punch": drop_punch,
            "preview": preview,
        },
        theme=theme,
    )
    ns = argparse.Namespace(**asdict(cfg))
    ns.titles = titles
    ns.title_text = title_text
    ns.force_reanalyze = force_reanalyze
    opts = opts_from_namespace(ns)
    opts.theme_resolved = True
    opts.reveal = False

    def _work(cancel):
        run_auto(clips_path, song_path, output_path, opts)
        from aftermovie.ffmpeg_cmd import ffprobe_json
        info = ffprobe_json(output_path)
        return {
            "output_path": str(output_path),
            "duration_s": float(info.get("format", {}).get("duration", 0)),
            "streams": [
                {"codec_type": s.get("codec_type"), "codec_name": s.get("codec_name")}
                for s in info.get("streams", [])
            ],
        }

    job_id = jobs.start_job("auto", _work)
    return {"job_id": job_id}


@mcp.tool(description="Get the status (and result, when finished) of a job.")
def get_job(job_id: str) -> dict[str, Any]:
    return jobs.get_status(job_id)


@mcp.tool(description="Request cancellation of a running job. Returns whether the cancel flag was set.")
def cancel_job(job_id: str) -> dict[str, Any]:
    return {"cancelled": jobs.cancel(job_id)}


# ---- entrypoint -----------------------------------------------------------

def main() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
