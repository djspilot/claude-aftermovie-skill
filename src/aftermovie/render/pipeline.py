"""Render pipeline.

Two paths:
    Fast (concat-demuxer)   — all transitions are hard cuts AND no titles
                              AND audio_mix == "music_only".
    Slow (filter_complex)   — anything else: crossfades, whips, titles, or
                              clip-audio mixing.
"""
from __future__ import annotations

import argparse
import functools
import json
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from aftermovie.config import DEFAULT_FPS, DEFAULT_RES, resolve_lut
from aftermovie.ffmpeg_cmd import log, run, run_with_progress
from aftermovie.render.audio_mix import (
    build_jcut_preroll_graph,
    build_loudnorm_filter,
    filtergraph as audio_filtergraph,
    measure_loudnorm,
    needs_clip_audio,
)
from aftermovie.render.chip import detect_chip
from aftermovie.render.encoder import (
    X264,
    X264_PREVIEW,
    EncoderProfile,
    hwaccel_input_flags,
    select_from_env,
    vfilter_input_shim,
    vfilter_output_guard,
)
from aftermovie.render.filters import aspect_filter
from aftermovie.render.hdr import hdr_tonemap_filter
from aftermovie.render.parallel import choose_max_workers, parallel_prerender
from aftermovie.render.polish import (
    drop_punch_filter,
    portrait_backdrop_filter,
    theme_polish_filters,
)
from aftermovie.render.prerender_cache import PrerenderCache, PrerenderOpts
from aftermovie.render.reframe import crop_x_expr_for_entry
from aftermovie.render.stabilize import (
    build_stabilize_filter,
    ffmpeg_has_vidstab,
    hypersmooth_available,
    normalize_stabilize_mode,
    stabilize_video_hypersmooth,
)
from aftermovie.render.telemetry_hud import render_telemetry_hud_png
from aftermovie.render.titles import (
    build_overlay_chain,
    render_title_png,
    resolve_title_times,
)
from aftermovie.render.transitions import build_xfade_graph, has_non_cut


# ---- progress callback Interface ------------------------------------------

@dataclass(frozen=True)
class ProgressEvent:
    """One observation of the render's progress, surfaced to the caller's UI.

    `stage` is the coarse phase (`prerender` / `assemble` / `mux`). `stage_index`
    / `stage_total` count items within a multi-step stage — for `prerender`
    that's clip 1..N out of len(entries); for `assemble`/`mux` both equal 1.
    `fraction_in_stage` is 0..1 (frames done out of frames-in-this-step), so
    the upstream weighting code can map it onto the overall % budget.

    `current_pid` is the ffmpeg subprocess pid driving the current step (or
    None at stage boundaries between subprocess spawns). The select GUI
    surfaces it so `kill -INT <pid>` from the operator's terminal aborts the
    correct process.
    """

    stage: str
    stage_index: int
    stage_total: int
    fraction_in_stage: float
    current_pid: int | None = None


ProgressCallback = Callable[[ProgressEvent], None]


def _audio_interest_threshold() -> float:
    """Threshold [0..1] below which a cut's clip audio is muted at render time."""
    import os
    raw = os.environ.get("AFTERMOVIE_AUDIO_INTEREST_THRESHOLD", "")
    try:
        return max(0.0, min(1.0, float(raw))) if raw else 0.35
    except ValueError:
        return 0.35


def _source_has_audio(src: Path) -> bool:
    """ffprobe whether the source has at least one audio stream."""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a",
             "-show_entries", "stream=index", "-of", "csv=p=0", str(src)],
            check=True, capture_output=True, text=True,
        ).stdout.strip()
        return bool(out)
    except (FileNotFoundError, OSError, subprocess.CalledProcessError):
        return False


def _escape_filter_path(p: Path) -> str:
    """Escape special characters for ffmpeg filter option values (e.g. lut3d)."""
    s = p.as_posix()
    return (
        s.replace("\\", "\\\\")
        .replace(":", "\\:")
        .replace("'", "\\'")
        .replace(",", "\\,")
    )


def _atempo_chain(speed: float) -> list[str]:
    """Build chained `atempo` filters for arbitrary speeds (ffmpeg requires [0.5, 2.0] per stage)."""
    s = max(0.1, min(8.0, float(speed)))
    if abs(s - 1.0) < 1e-4:
        return []
    steps: list[str] = []
    while s < 0.5:
        steps.append("atempo=0.5000")
        s /= 0.5
    while s > 2.0:
        steps.append("atempo=2.0000")
        s /= 2.0
    if abs(s - 1.0) >= 1e-4:
        steps.append(f"atempo={s:.4f}")
    return steps


def _aspect_dims(aspect: str, target_res: str) -> tuple[int, int]:
    w, h = (int(x) for x in target_res.split("x"))
    if aspect == "9:16":
        w, h = min(w, h), max(w, h)
        if w == h:
            w, h = 1080, 1920
    elif aspect == "1:1":
        w = h = min(w, h)
    return w, h


def _ramp_speeds(entry: dict) -> tuple[float, float]:
    """Return (speed_start, speed_end) for the entry.

    When only `speed` is set (no ramp data) both ends equal `speed`.
    Ramps with start/end within 0.05 of each other collapse to constant
    speed at the average — too subtle to be worth a setpts expression.
    """
    speed = float(entry.get("speed", 1.0))
    s_start = float(entry.get("speed_start", speed))
    s_end = float(entry.get("speed_end", speed))
    if abs(s_start - s_end) <= 0.05:
        avg = (s_start + s_end) / 2.0
        return (avg, avg)
    return (s_start, s_end)


def _prerender_clip(entry: dict, out_clip: Path, *,
                    aspect: str, target_res: str, target_fps: int,
                    lut: Path | None, keep_audio: bool,
                    encoder: EncoderProfile,
                    enable_reframe: bool = True,
                    enable_tonemap: bool = True,
                    portrait_bg: str = "blur",
                    theme: str | None = None,
                    enable_polish: bool = True,
                    is_preview: bool = False,
                    telemetry_hud: bool = False,
                    telemetry_unit: str = "kmh",
                    progress_cb: ProgressCallback | None = None,
                    stage_index: int = 0,
                    stage_total: int = 0,
                    cache: PrerenderCache | None = None) -> bool:
    """Render one Entry to `out_clip`. Returns True on success.

    When `cache` is provided, a cache lookup runs first; on hit we hard-link
    (or copy) the cached file to `out_clip` and emit a synthetic 100%
    progress event so the GUI bar advances exactly like the ffmpeg path.
    On miss we ffmpeg normally and then `put()` the result into the cache,
    but only after a successful exit — failed renders never poison the cache.
    """
    if cache is not None:
        opts = PrerenderOpts(
            aspect=aspect,
            target_res=target_res,
            fps=target_fps,
            lut=lut,
            encoder=encoder,
            keep_audio=keep_audio,
            audio_interest_threshold=_audio_interest_threshold(),
            enable_reframe=enable_reframe,
            enable_tonemap=enable_tonemap,
            portrait_bg=portrait_bg,
            theme=theme,
            enable_polish=enable_polish,
            is_preview=is_preview,
            telemetry_hud=telemetry_hud,
            telemetry_unit=telemetry_unit,
        )
        cache_key = cache.key_for(entry, opts)
        cached = cache.get(cache_key)
        if cached is not None:
            # Materialise the cached clip into the workdir. Hard-link when
            # we can (instant + ~zero disk), copy otherwise so the
            # downstream concat/filter_complex stage can read it like any
            # freshly-rendered clip.
            try:
                if out_clip.exists():
                    out_clip.unlink()
                os.link(cached, out_clip)
            except OSError:
                shutil.copy2(cached, out_clip)
            log(f"  [cache hit] {Path(entry['source']).name}")
            if progress_cb is not None:
                progress_cb(ProgressEvent(
                    stage="prerender",
                    stage_index=stage_index,
                    stage_total=stage_total,
                    fraction_in_stage=1.0,
                    current_pid=None,
                ))
            return True
    else:
        cache_key = None  # silence linters; only used inside the cache branch


    src = Path(entry["source"])
    duration = entry["end_s"] - entry["start_s"]
    s_start, s_end = _ramp_speeds(entry)
    is_ramp = s_start != s_end
    # When ramping, use the arithmetic mean as the "effective" speed for
    # downstream math (slot-fill, audio atempo). The harmonic mean would
    # be marginally more accurate for output-length prediction but the
    # difference is well under our beat-sync tolerance.
    speed = (s_start + s_end) / 2.0 if is_ramp else s_start
    # The slot the planner wanted to fill. If the source ran short we still
    # want the prerendered clip to be `out_duration_s` long so beat-sync holds
    # — we hold the last frame (tpad) and silence-pad audio.
    slot_dur = float(entry.get("out_duration_s", duration / max(speed, 0.0001)))

    target_w, target_h = _aspect_dims(aspect, target_res)
    vfilter: list[str] = []

    # B2: when -hwaccel videotoolbox is in effect, decoded frames arrive as
    # VT hardware surfaces. The first filter must hwdownload them to NV12 so
    # the rest of the chain (scale/crop/setpts/lut3d/tpad) can run on the
    # CPU. SW profiles return None and we skip the shim entirely.
    input_shim = vfilter_input_shim(encoder)
    if input_shim:
        vfilter.append(input_shim)

    # Stabilization: prefer 2-pass libvidstab when compiled into ffmpeg,
    # otherwise 2-pass GoPro Quik HyperSmooth (OpenCV optical-flow + rotation +
    # Gaussian gimbal smoothing), falling back cleanly to ffmpeg deshake.
    input_src = src
    input_start_s = float(entry["start_s"])
    stab_mode = normalize_stabilize_mode(entry.get("stabilize_mode") or entry.get("stabilize"))
    if stab_mode != "off" and not entry.get("is_still"):
        if ffmpeg_has_vidstab():
            vfilter.append(build_stabilize_filter(
                src,
                start_s=input_start_s,
                duration_s=max(0.2, duration),
                work_dir=out_clip.parent,
                tag=f"{out_clip.stem}_stab",
                mode=stab_mode,
            ))
        elif hypersmooth_available():
            stab_tmp = out_clip.parent / f"{out_clip.stem}_hypersmooth.mp4"
            if stabilize_video_hypersmooth(
                src,
                stab_tmp,
                start_s=input_start_s,
                duration_s=max(0.25, duration + 0.15),
                mode=stab_mode,
                target_w=target_w,
                target_h=target_h,
                keep_audio=keep_audio,
                bitrate="14M" if not is_preview else "3M",
            ):
                input_src = stab_tmp
                input_start_s = 0.0
            else:
                vfilter.append("deshake")
        else:
            vfilter.append("deshake")

    reframe_filter = None
    if (enable_reframe and aspect in ("9:16", "1:1")
            and entry.get("face_bboxes")
            and entry.get("source_width") and entry.get("source_height")):
        reframe_filter = crop_x_expr_for_entry(
            entry,
            int(entry["source_width"]),
            int(entry["source_height"]),
            target_w, target_h,
        )

    if reframe_filter:
        # Reset PTS to 0 before crop so the time-based reframe lerp starts at t=0.
        vfilter.append("setpts=PTS-STARTPTS")
        vfilter.append(reframe_filter)
        vfilter.append(f"scale={target_w}:{target_h}")
    else:
        # Narrow/portrait source on a landscape frame: fill with darkened
        # Gaussian-blurred backdrop (`portrait_bg="blur"`, default) or classic
        # black pillarboxes (`portrait_bg="black"`).
        src_w = int(entry.get("source_width", 0) or 0)
        src_h = int(entry.get("source_height", 0) or 0)
        if (src_w > 0 and src_h > 0
                and (src_w / src_h) < (target_w / target_h) * 0.85):
            vfilter.append(portrait_backdrop_filter(target_w, target_h, mode=portrait_bg))
        else:
            vfilter.append(aspect_filter(aspect, target_res))

    if is_ramp:
        # Exact integral of linear PTS slowdown factor f(t) = f0 + (f1-f0)*(t/D):
        #   t_out(t) = (f0 + 0.5*(f1 - f0)*(t/D)) * t
        # Derivative dt_out/dt = f0 + (f1 - f0)*(t/D), which starts at f0=1/s_start,
        # ends at f1=1/s_end, is strictly monotonic for all positive speeds (never
        # freezes or reverses PTS on 0.4->1.0 ramps), and yields exact output
        # duration D*(f0+f1)/2.
        f0 = 1.0 / max(s_start, 0.0001)
        f1 = 1.0 / max(s_end, 0.0001)
        d_safe = max(duration, 0.0001)
        vfilter.append(
            f"setpts='({f0:.4f} + 0.5*({f1 - f0:+.4f})*(T/{d_safe:.4f}))*(PTS-STARTPTS)'"
        )
    elif speed != 1.0:
        vfilter.append(f"setpts={1.0/speed:.4f}*(PTS-STARTPTS)")
    # Subtle drop-hit micro zoom-punch (1.07x -> 1.0x ease-out over 0.28s) on
    # major drop downbeats (punchy theme or explicit --drop-punch).
    if entry.get("drop_punch") and not is_preview and not entry.get("is_still"):
        vfilter.append(drop_punch_filter(target_w, target_h))
    # HDR → SDR tone-mapping (iPhone Dolby Vision, GoPro 10-bit HLG, PQ)
    # runs before brightness normalization and SDR LUT grading so highlights
    # map cleanly into Rec.709 instead of looking washed out. No-op on SDR.
    tonemap_vf = hdr_tonemap_filter(src, enabled=enable_tonemap)
    if tonemap_vf:
        vfilter.append(tonemap_vf)
    # Camera color/contrast harmony from the planner (catalog-median luma,
    # contrast & saturation match). Runs before the LUT in a single `eq` node.
    luma_offset = float(entry.get("luma_offset") or 0.0)
    contrast_mult = float(entry.get("contrast_mult") or 1.0)
    sat_mult = float(entry.get("sat_mult") or 1.0)
    eq_parts: list[str] = []
    if abs(luma_offset) >= 0.02:
        eq_parts.append(f"brightness={luma_offset:.4f}")
    if abs(contrast_mult - 1.0) >= 0.015:
        eq_parts.append(f"contrast={contrast_mult:.3f}")
    if abs(sat_mult - 1.0) >= 0.015:
        eq_parts.append(f"saturation={sat_mult:.3f}")
    if eq_parts:
        vfilter.append("eq=" + ":".join(eq_parts))
    if lut:
        vfilter.append(f"lut3d='{_escape_filter_path(lut)}'")
    for pf in theme_polish_filters(theme, enabled=enable_polish, is_preview=is_preview):
        vfilter.append(pf)
    vfilter.append(f"fps={target_fps}")
    # Hold the last frame if we couldn't read enough source to fill the slot.
    if is_ramp:
        # Average PTS factor over the ramp ≈ arithmetic mean of f0,f1.
        native_out_dur = duration * ((1.0 / max(s_start, 0.0001)) +
                                     (1.0 / max(s_end, 0.0001))) / 2.0
    else:
        native_out_dur = duration / max(speed, 0.0001)
    pad_dur = max(0.0, slot_dur - native_out_dur)
    if pad_dur > 0.05:
        vfilter.append(f"tpad=stop_mode=clone:stop_duration={pad_dur:.3f}")
    # Opening breath fade-in (planner stamps `fade_in_s` on the first entry).
    fade_in_s = float(entry.get("fade_in_s") or 0.0)
    if fade_in_s > 0.05 and slot_dur > fade_in_s * 1.5:
        vfilter.append(f"fade=t=in:st=0:d={fade_in_s:.3f}")
    # Outro fade-to-black (planner stamps `fade_out_s` on the final entry).
    fade_out_s = float(entry.get("fade_out_s") or 0.0)
    if fade_out_s > 0.05 and slot_dur > fade_out_s:
        vfilter.append(
            f"fade=t=out:st={slot_dur - fade_out_s:.3f}:d={fade_out_s:.3f}"
        )
    # B5: VT encoders are picky about input pixel formats. Re-assert the
    # encoder's target pixfmt at the tail of the chain so setpts/tpad/lut3d
    # outputs don't fall through to a format VT rejects.
    output_guard = vfilter_output_guard(encoder)
    if output_guard:
        vfilter.append(output_guard)
    vf = ",".join(vfilter)

    final_dur = slot_dur
    # Voice / reaction clips get warmer curved audio edges (120ms in / 180ms out)
    # so human laughter and ambient speech glide naturally instead of sounding
    # scissor-cut; silent/gated clips keep the crisp 40ms de-click ramp.
    interest_val = float(entry.get("audio_interest", 1.0))
    has_human_audio = (
        interest_val >= 0.35 or "audio_peak" in (entry.get("reasons") or [])
    )
    if final_dur > 0:
        if has_human_audio:
            fade_in_a = min(0.12, final_dur / 4)
            fade_out_a = min(0.18, final_dur / 4)
        else:
            fade_in_a = min(0.04, final_dur / 4)
            fade_out_a = fade_in_a
    else:
        fade_in_a = fade_out_a = 0.0

    cmd = ["ffmpeg", "-y", "-v", "error"]
    audio_input_idx = None
    if keep_audio and not _source_has_audio(input_src):
        # Inject a silent stereo track matched to the source duration so every
        # prerendered clip carries an audio stream — keeps concat/sidechain stable.
        cmd += ["-f", "lavfi", "-t", f"{duration:.3f}",
                "-i", "anullsrc=channel_layout=stereo:sample_rate=48000"]
        audio_input_idx = 0
    # B2: HW-decode the source when the encoder is a VT variant. The flags
    # must come *before* the `-i` for the input they apply to; the silent
    # anullsrc input above stays SW (CPU-side lavfi), which is what we want.
    cmd += hwaccel_input_flags(encoder)
    cmd += [
        "-ss", f"{input_start_s:.3f}",
        "-i", str(input_src),
        "-vf", vf,
    ]
    video_input_idx = 1 if audio_input_idx is not None else 0

    # Optional GoPro/DJI telemetry HUD pill overlay (rendered to RGBA PNG via PIL).
    hud_png: Path | None = None
    hud_input_idx: int | None = None
    if telemetry_hud:
        cand_hud = out_clip.parent / f"{out_clip.stem}_hud.png"
        hud_png = render_telemetry_hud_png(
            entry, target_w, target_h, cand_hud, unit=telemetry_unit,
        )
        if hud_png is not None:
            hud_input_idx = video_input_idx + 1
            cmd += ["-loop", "1", "-i", str(hud_png)]

    a_filter = ""
    if keep_audio:
        # Reset audio PTS FIRST so afade/atrim operate on 0-based timestamps.
        a_steps: list[str] = ["asetpts=N/SR/TB"]
        # Intelligent-audio gate: when this cut has little voice-band content,
        # mute it pre-mix so the duck sidechain stays clean and the music
        # plays unencumbered. Threshold from env (default 0.35).
        threshold = _audio_interest_threshold()
        interest = float(entry.get("audio_interest", 1.0))
        if threshold > 0 and interest < threshold:
            a_steps.append("volume=0")
        elif "audio_peak" in (entry.get("reasons") or []):
            # Spotlight genuine human cheers/laughter/impacts slightly over the ducked bed.
            a_steps.append("volume=+2.5dB")
        if speed != 1.0:
            a_steps.extend(_atempo_chain(speed))
        if pad_dur > 0.05:
            # Pad audio with silence so it matches the tpad'd video length.
            a_steps.append(f"apad=pad_dur={pad_dur:.3f}")
        if fade_in_a > 0:
            curve = ":curve=qsin" if has_human_audio else ""
            a_steps.append(f"afade=t=in:st=0:d={fade_in_a:.3f}{curve}")
        if fade_out_a > 0:
            curve = ":curve=qsin" if has_human_audio else ""
            a_steps.append(
                f"afade=t=out:st={max(0.0, final_dur - fade_out_a):.3f}:d={fade_out_a:.3f}{curve}"
            )
        # Hard-cap audio length so apad doesn't run on indefinitely.
        a_steps.append(f"atrim=duration={final_dur:.3f}")
        a_steps.append("asetpts=N/SR/TB")
        a_filter = ",".join(a_steps) if a_steps else "anull"

    if audio_input_idx is not None or hud_input_idx is not None:
        fc_parts: list[str] = []
        if hud_input_idx is not None:
            fc_parts.append(f"[{video_input_idx}:v]{vf}[v_base]")
            hud_tail = f",{output_guard}" if output_guard else ""
            fc_parts.append(f"[v_base][{hud_input_idx}:v]overlay=0:0:shortest=1{hud_tail}[v]")
        else:
            fc_parts.append(f"[{video_input_idx}:v]{vf}[v]")
        if keep_audio:
            a_src = audio_input_idx if audio_input_idx is not None else video_input_idx
            fc_parts.append(f"[{a_src}:a]{a_filter}[a]")
        vf_idx = cmd.index("-vf")
        del cmd[vf_idx:vf_idx + 2]
        cmd += ["-filter_complex", ";".join(fc_parts), "-map", "[v]"]
        if keep_audio:
            cmd += ["-map", "[a]", "-c:a", "aac", "-ar", "48000", "-ac", "2"]
        else:
            cmd += ["-an"]
    else:
        if keep_audio:
            cmd += ["-af", a_filter, "-c:a", "aac", "-ar", "48000", "-ac", "2"]
        else:
            cmd += ["-an"]
    cmd += [
        *encoder.video_args,
        "-pix_fmt", encoder.pix_fmt,
    ]
    if tonemap_vf:
        # Explicitly tag tone-mapped clips as Rec.709 SDR so ffmpeg never
        # copies the input HDR `colr` atom (arib-std-b67/smpte2084) onto the output.
        cmd += ["-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709"]
    cmd += [
        "-t", f"{slot_dur:.3f}",
        str(out_clip),
    ]
    # Per-prerender frame target: planner-provided slot length × output fps.
    # `-progress pipe:1` emits `frame=N` per stats period, so percent-done
    # = min(1.0, frame / total_frames). Anything within ±5 % is fine for UX.
    total_frames = max(1, int(slot_dur * target_fps))

    def _on_block(block: dict) -> None:
        if progress_cb is None:
            return
        frame = block.get("frame") or 0
        # `progress=end` emits even when `frame` lagged; clamp at 1.0.
        frac = min(1.0, max(0.0, frame / total_frames))
        if block.get("progress") == "end":
            frac = 1.0
        progress_cb(ProgressEvent(
            stage="prerender",
            stage_index=stage_index,
            stage_total=stage_total,
            fraction_in_stage=frac,
            current_pid=block.get("_pid"),
        ))

    captured_pid: list[int] = []

    def _on_pid(pid: int) -> None:
        captured_pid.append(pid)
        if progress_cb is not None:
            progress_cb(ProgressEvent(
                stage="prerender",
                stage_index=stage_index,
                stage_total=stage_total,
                fraction_in_stage=0.0,
                current_pid=pid,
            ))

    try:
        run_with_progress(cmd, _on_block, check=True,
                          total_frames=total_frames, on_pid=_on_pid)
    except subprocess.CalledProcessError:
        log(f"  ! failed to render {src.name} — skipping")
        return False
    finally:
        if hud_png is not None:
            try:
                hud_png.unlink(missing_ok=True)
            except OSError:
                pass
    # Only populate the cache after a clean ffmpeg exit. A half-written
    # out_clip from a crashed ffmpeg would otherwise pollute the cache and
    # break every future render at the same key.
    if cache is not None and cache_key is not None:
        try:
            cache.put(cache_key, out_clip)
        except OSError as exc:
            log(f"  ! cache put failed for {src.name}: {exc}")
    return True


def _prerender_worker(
    entry: dict,
    out_clip: Path,
    stage_index: int,
    stage_total: int,
    *,
    aspect: str,
    target_res: str,
    target_fps: int,
    lut: Path | None,
    keep_audio: bool,
    encoder: EncoderProfile,
    enable_reframe: bool,
    enable_tonemap: bool = True,
    portrait_bg: str = "blur",
    theme: str | None = None,
    enable_polish: bool = True,
    is_preview: bool = False,
    telemetry_hud: bool = False,
    telemetry_unit: str = "kmh",
) -> bool:
    """Picklable Adapter that calls `_prerender_clip` from a worker process.

    The parallel pool can't ferry a `ProgressCallback` across the process
    boundary (closures aren't picklable, and even module-level callables
    would need a reverse Queue to reach the GUI's progress lock). So this
    Adapter strips `progress_cb` — the parent process emits coalesced
    `ProgressEvent`s after each future resolves; see
    `aftermovie.render.parallel.parallel_prerender`.

    Stage_index/total are still threaded in so legacy logs that reference
    them stay accurate. They're not used to drive progress here.
    """
    return _prerender_clip(
        entry, out_clip,
        aspect=aspect, target_res=target_res, target_fps=target_fps,
        lut=lut, keep_audio=keep_audio,
        encoder=encoder,
        enable_reframe=enable_reframe,
        enable_tonemap=enable_tonemap,
        portrait_bg=portrait_bg,
        theme=theme,
        enable_polish=enable_polish,
        is_preview=is_preview,
        telemetry_hud=telemetry_hud,
        telemetry_unit=telemetry_unit,
        progress_cb=None,
        stage_index=stage_index,
        stage_total=stage_total,
    )


def _transition_dur_s(entry: dict | None) -> float:
    """The entry's incoming-transition overlap in seconds (0 for cuts)."""
    if not entry:
        return 0.0
    t = entry.get("transition_in") or {}
    if (t.get("kind") or "cut") == "cut":
        return 0.0
    return float(t.get("duration_s") or 0.0)


def _compensated_render_entry(entry: dict, *, transitions_active: bool,
                              is_first: bool,
                              next_entry: dict | None = None,
                              ) -> tuple[dict, float, float]:
    """Return (render_entry, planned_duration, prerender_duration).

    Transitions are CENTERED on the planned cut: the fade runs from
    tdur/2 before to tdur/2 after the beat, so the perceived cut stays on
    the musical grid (an end-anchored fade reads ~tdur/2 early). That means
    each clip must be prerendered longer by half its own incoming overlap
    (consumed at its head) plus half the NEXT entry's overlap (its tail
    keeps playing through the first half of the outgoing fade). The xfade
    offset math in build_xfade_graph (`offset = cum - tdur`) then lands the
    fade midpoint exactly on the planned boundary, and total timeline
    length telescopes back to the planner's sum.
    """
    planned_duration = float(entry.get(
        "out_duration_s",
        (entry["end_s"] - entry["start_s"]) / entry.get("speed", 1.0),
    ))
    render_duration = planned_duration
    if transitions_active:
        if not is_first:
            render_duration += _transition_dur_s(entry) / 2.0
        render_duration += _transition_dur_s(next_entry) / 2.0

    render_entry = dict(entry)
    render_entry["out_duration_s"] = render_duration
    return render_entry, planned_duration, render_duration


def render_plan_rust_fastpath(
    plan_path: Path,
    plan: dict,
    output: Path,
    *,
    lut: Path | None,
    target_res: str,
    target_fps: int,
    aspect: str,
    audio_mix: str,
    max_workers: int,
    bitrate: str | None = None,
    progress_cb: ProgressCallback | None = None,
) -> bool:
    """Delegate parallel cut rendering, transition assembly & muxing to native Rust
    `aftermovie-editor render-plan`, streaming `PROGRESS {...}` lines into `progress_cb`.
    Returns True on success, False to let caller fall back cleanly to Python ffmpeg.
    """
    from aftermovie.select.server import find_rust_editor_binary

    rust_bin = find_rust_editor_binary()
    if rust_bin is None:
        return False

    w, h = _aspect_dims(aspect, target_res)
    is_preview = bool(plan.get("preview", False))
    eff_bitrate = bitrate or ("4M" if is_preview else ("24M" if max(w, h) >= 3840 else "12M"))

    cmd = [
        str(rust_bin),
        "render-plan",
        "--plan", str(plan_path),
        "--out", str(output),
        "--width", str(w),
        "--height", str(h),
        "--fps", str(int(target_fps)),
        "--bitrate", str(eff_bitrate),
        "--audio-mix", str(audio_mix),
        "--workers", str(max(1, min(8, int(max_workers)))),
    ]
    if lut is not None and lut.is_file():
        cmd.extend(["--lut", str(lut)])
    song = plan.get("song")
    if isinstance(song, str) and song and Path(song).is_file():
        cmd.extend(["--song", song, "--song-start", f"{float(plan.get('song_start_s') or 0.0):.3f}"])

    log(f"Rust parallel render-plan fast-path: {w}x{h}@{target_fps}fps bitrate={eff_bitrate} workers={max_workers}")
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        assert proc.stdout is not None
        for raw_line in proc.stdout:
            line = raw_line.strip()
            if line.startswith("PROGRESS ") and progress_cb is not None:
                try:
                    ev = json.loads(line[9:])
                    progress_cb(
                        ProgressEvent(
                            stage=str(ev.get("stage") or "prerender"),
                            stage_index=int(ev.get("index") or 1),
                            stage_total=int(ev.get("total") or 1),
                            fraction_in_stage=float(ev.get("fraction") or 0.0),
                            current_pid=proc.pid,
                        )
                    )
                except (ValueError, TypeError):
                    pass
        _, stderr_txt = proc.communicate(timeout=30)
        if proc.returncode == 0 and output.is_file() and output.stat().st_size > 1024:
            return True
        if stderr_txt:
            log(f"Rust render-plan fallback ({proc.returncode}): {stderr_txt.strip()[:240]}")
        return False
    except Exception as exc:
        log(f"Rust render-plan fallback: {exc}")
        return False


def cmd_render(args: argparse.Namespace, *,
               progress_cb: ProgressCallback | None = None) -> None:
    plan = json.loads(Path(args.plan).expanduser().read_text())
    output = Path(args.output).expanduser().resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    is_preview = bool(plan.get("preview", False))
    lut = None if is_preview else resolve_lut(plan.get("lut"))
    target_res = plan.get("resolution", DEFAULT_RES)
    target_fps = plan.get("fps", DEFAULT_FPS)
    aspect = plan.get("aspect", "16:9")
    audio_mix = plan.get("audio_mix", "music_only")
    titles = plan.get("titles", [])
    theme = plan.get("theme", "cinematic")
    entries = plan["entries"]
    enable_reframe = bool(plan.get("reframe", True))
    enable_tonemap = bool(plan.get("tonemap", True))
    if getattr(args, "no_tonemap", False):
        enable_tonemap = False
    portrait_bg = str(plan.get("portrait_bg") or "blur")
    enable_polish = bool(plan.get("polish", True))
    if getattr(args, "no_polish", False):
        enable_polish = False
    telemetry_hud = bool(plan.get("telemetry_hud", False)) or bool(getattr(args, "telemetry_hud", False))
    telemetry_unit = str(plan.get("telemetry_unit") or getattr(args, "telemetry_unit", None) or "kmh")

    transitions_active = has_non_cut(entries)
    keep_audio = needs_clip_audio(audio_mix)
    has_active_titles = any(isinstance(t, dict) and t.get("text") for t in titles)
    has_jcuts = keep_audio and any(
        float(e.get("j_cut_s") or 0.0) >= 0.05 and float(e.get("start_s") or 0.0) >= 0.1
        for e in entries[1:]
    )
    use_filter_complex = transitions_active or has_active_titles or has_jcuts

    # B1+B3: resolve the encoder profile once per render. In preview mode,
    # drop software x264 to ultrafast/crf26 so iteration renders finish in
    # seconds instead of competing with final-quality presets.
    chip = detect_chip()
    encoder = select_from_env(chip)
    if is_preview and encoder is X264:
        encoder = X264_PREVIEW
    # B4: pool size from the chip × encoder heuristic, honouring
    # AFTERMOVIE_RENDER_WORKERS for ops tuning / deterministic CI.
    max_workers = choose_max_workers(chip, encoder)

    # E1: per-clip prerender cache. Lives at ~/.skills-data/aftermovie/
    # prerender-cache/; a single instance is reused for every clip in this
    # render so the LRU evictor sees a consistent batch of writes. Disabled
    # via AFTERMOVIE_PRERENDER_CACHE=off for benchmarking / debug renders.
    cache: PrerenderCache | None = None
    if (os.environ.get("AFTERMOVIE_PRERENDER_CACHE", "on")
            .strip().lower() not in ("off", "0", "false", "no")):
        cache = PrerenderCache()

    log(f"Rendering {len(entries)} cuts → {output.name}")
    log(f"  res={target_res} fps={target_fps} aspect={aspect}"
        f" audio={audio_mix} transitions={'yes' if transitions_active else 'no'}"
        f" titles={'yes' if titles else 'no'}"
        f" encoder={encoder.name}"
        f" workers={max_workers}"
        f"{' lut=' + lut.name if lut else ''}"
        f"{' cache=on' if cache else ' cache=off'}")

    use_rust_render = (
        os.environ.get("AFTERMOVIE_RUST_RENDER", "0") == "1"
        or bool(plan.get("rust_render", False))
    )
    if (
        use_rust_render
        and not has_active_titles
        and not telemetry_hud
        and not has_jcuts
        and render_plan_rust_fastpath(
            Path(args.plan).expanduser().resolve(),
            plan,
            output,
            lut=lut,
            target_res=target_res,
            target_fps=int(target_fps),
            aspect=aspect,
            audio_mix=audio_mix,
            max_workers=max_workers,
            bitrate=plan.get("target_bitrate"),
            progress_cb=progress_cb,
        )
    ):
        return

    n_entries = len(entries)

    # Keep render workdirs inside `<data_dir>/tmp` rather than an inherited
    # shell TMPDIR that may disappear for long-lived/detached server processes.
    from aftermovie.config import data_dir as _data_dir
    tmp_root = _data_dir() / "tmp"
    tmp_root.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="aftermovie_", dir=str(tmp_root)) as tmpdir:
        tmp = Path(tmpdir)
        # Pre-build the per-slot render entries + output paths. Doing this
        # upfront keeps the parallel pool ignorant of `_compensated_render_entry`
        # — the worker just gets a finished entry dict + path. It also lets
        # us preserve plan order for the post-parallel filter_complex pass
        # by indexing back into `render_entries` / `durations` using the
        # same slot index the parallel helper returns paths for.
        render_entries: list[dict] = []
        planned_durations: list[float] = []
        render_durations: list[float] = []
        work: list[tuple[dict, Path]] = []
        for i, entry in enumerate(entries):
            render_entry, planned_duration, render_duration = _compensated_render_entry(
                entry, transitions_active=transitions_active, is_first=(i == 0),
                next_entry=entries[i + 1] if i + 1 < len(entries) else None,
            )
            render_entries.append(render_entry)
            planned_durations.append(planned_duration)
            render_durations.append(render_duration)
            work.append((render_entry, tmp / f"clip_{i:04d}.mp4"))

        # E1: consult the prerender cache up-front on the main thread.
        # Cache hits skip the parallel pool entirely (their `out_clip`
        # gets hard-linked from the cache); only misses are dispatched
        # to workers. Lookup is cheap (one hash + one stat).
        prerender_opts = PrerenderOpts(
            aspect=aspect, target_res=target_res, fps=target_fps,
            lut=lut, encoder=encoder, keep_audio=keep_audio,
            audio_interest_threshold=_audio_interest_threshold(),
            enable_reframe=enable_reframe,
            enable_tonemap=enable_tonemap,
            portrait_bg=portrait_bg,
            theme=theme,
            enable_polish=enable_polish,
            is_preview=is_preview,
            telemetry_hud=telemetry_hud,
            telemetry_unit=telemetry_unit,
        ) if cache is not None else None

        cache_hits: dict[int, Path] = {}
        cache_keys: dict[int, str] = {}
        work_misses: list[tuple[int, dict, Path]] = []
        hit_count = 0
        for idx, (entry, out_clip) in enumerate(work):
            if cache is not None and prerender_opts is not None:
                key = cache.key_for(entry, prerender_opts)
                hit = cache.get(key)
                if hit is not None:
                    out_clip.parent.mkdir(parents=True, exist_ok=True)
                    try:
                        out_clip.unlink(missing_ok=True)
                        os.link(hit, out_clip)
                    except OSError:
                        import shutil as _shutil
                        _shutil.copy2(hit, out_clip)
                    cache_hits[idx] = out_clip
                    hit_count += 1
                    # Emit monotonic hit count (1..n_hits / n_entries) instead
                    # of raw `idx + 1`, so a hit on the last clip never jumps
                    # the bar to 100% before misses start.
                    if progress_cb is not None:
                        progress_cb(ProgressEvent(
                            stage="prerender",
                            stage_index=hit_count,
                            stage_total=n_entries,
                            fraction_in_stage=1.0,
                            current_pid=None,
                        ))
                    continue
                cache_keys[idx] = key
            work_misses.append((idx, entry, out_clip))

        # B4: factory binds the encode flags so the parallel helper only
        # sees `(entry, out_clip, idx, total) -> bool`.
        factory = functools.partial(
            _prerender_worker,
            aspect=aspect, target_res=target_res, target_fps=target_fps,
            lut=lut, keep_audio=keep_audio,
            encoder=encoder,
            enable_reframe=enable_reframe,
            enable_tonemap=enable_tonemap,
            portrait_bg=portrait_bg,
            theme=theme,
            enable_polish=enable_polish,
            is_preview=is_preview,
            telemetry_hud=telemetry_hud,
            telemetry_unit=telemetry_unit,
        )

        # Offset miss progress events by `hit_count` over `n_entries` so the
        # combined hits + misses advance smoothly from 0% -> 100%.
        def _miss_progress(ev: ProgressEvent) -> None:
            if progress_cb is None:
                return
            progress_cb(ProgressEvent(
                stage=ev.stage,
                stage_index=hit_count + ev.stage_index,
                stage_total=n_entries,
                fraction_in_stage=ev.fraction_in_stage,
                current_pid=ev.current_pid,
            ))

        miss_work = [(entry, out_clip) for _, entry, out_clip in work_misses]
        miss_results = parallel_prerender(
            miss_work, factory,
            max_workers=max_workers,
            progress_cb=_miss_progress if progress_cb is not None else None,
            encoder_name=encoder.name,
        ) if miss_work else []

        # On miss completion, populate the cache so the next render reuses.
        if cache is not None:
            for (orig_idx, _entry, _out), result in zip(work_misses, miss_results):
                if result is not None and orig_idx in cache_keys:
                    try:
                        cache.put(cache_keys[orig_idx], result)
                    except Exception as e:
                        log(f"  ! prerender_cache.put failed: {e}")

        # Stitch cache hits + miss results back together in plan order.
        prerender_results: list[Path | None] = [None] * n_entries
        for idx, out_clip in cache_hits.items():
            prerender_results[idx] = out_clip
        for (orig_idx, _, _), result in zip(work_misses, miss_results):
            prerender_results[orig_idx] = result

        # Filter dropped clips, preserving plan order. `parallel_prerender`
        # returns `None` in failed slots — same skip semantics as the
        # legacy for-loop's `if not ok: continue`.
        clip_paths: list[Path] = []
        durations: list[float] = []
        kept_render_entries: list[dict] = []
        planned_total = 0.0
        for idx, out_clip in enumerate(prerender_results):
            if out_clip is None:
                continue
            clip_paths.append(out_clip)
            kept_render_entries.append(render_entries[idx])
            planned_total += planned_durations[idx]
            durations.append(render_durations[idx])
        render_entries = kept_render_entries

        if not clip_paths:
            sys.exit("No clips rendered. Aborting.")

        intermediate = tmp / "intermediate.mp4"

        if use_filter_complex:
            frame_w, frame_h = _aspect_dims(aspect, target_res)
            resolved_titles = resolve_title_times(titles, planned_total)
            title_pngs: list[Path] = []
            for i, t in enumerate(resolved_titles):
                if not t.get("text"):
                    continue
                png = tmp / f"title_{i}.png"
                render_title_png(
                    t["text"], theme or "cinematic", frame_w, frame_h, png,
                    subtitle=t.get("subtitle", ""),
                    layout=t.get("layout", "center"),
                )
                title_pngs.append(png)
            # Extract tiny audio J-cut pre-rolls (~0.25s before visual cut) for
            # genuine human reaction/laughter entries so audio leads picture.
            jcut_clips: list[tuple[Path, float, float]] = []
            if keep_audio:
                cursor_t = 0.0
                for idx_j, ent in enumerate(render_entries):
                    if idx_j > 0:
                        jc_s = float(ent.get("j_cut_s") or 0.0)
                        src_p = Path(ent["source"])
                        src_start = float(ent.get("start_s") or 0.0)
                        if (jc_s >= 0.05 and src_start >= jc_s
                                and cursor_t >= jc_s and _source_has_audio(src_p)):
                            wav_p = tmp / f"jcut_{idx_j:04d}.wav"
                            if _extract_jcut_audio(src_p, src_start - jc_s, jc_s, wav_p):
                                jcut_clips.append((wav_p, max(0.0, cursor_t - jc_s), jc_s))
                    cursor_t += float(ent.get("out_duration_s") or durations[idx_j])
            _render_filter_complex(
                clip_paths, durations, render_entries,
                title_pngs=title_pngs,
                title_times=[t for t in resolved_titles if t.get("text")],
                total_duration_s=planned_total,
                target_fps=target_fps,
                keep_audio=keep_audio,
                encoder=encoder,
                out=intermediate,
                jcut_clips=jcut_clips,
                progress_cb=progress_cb,
            )
        else:
            _render_concat(clip_paths, intermediate, keep_audio=keep_audio,
                           progress_cb=progress_cb)

        _final_mux(intermediate, plan, output, audio_mix=audio_mix,
                   keep_audio=keep_audio, target_fps=target_fps,
                   is_preview=is_preview,
                   clean_audio=bool(plan.get("clean_audio", True)),
                   two_pass_loudnorm=bool(plan.get("loudnorm_two_pass", True)),
                   progress_cb=progress_cb)

    log(f"Done → {output}")


def _run_assemble_with_progress(
    cmd: list[str], progress_cb: ProgressCallback | None,
    *, stage: str = "assemble", total_frames: int | None = None,
) -> None:
    """Run an `assemble` / `mux` ffmpeg command and surface progress.

    We don't always know `total_frames` for these single-pass commands (the
    concat-copy path emits very few `frame=` ticks; final-mux copies video
    and re-encodes audio), so when `total_frames` is None we use the
    `out_time_ms` ratio against the planned duration the caller passes via
    `total_frames` instead. Either way the callback sees `fraction_in_stage`
    monotonically advancing from 0 → 1.
    """
    if progress_cb is None:
        run(cmd, check=True)
        return

    def _on_block(block: dict) -> None:
        frac = 0.0
        if total_frames and (block.get("frame") or 0) > 0:
            frac = min(1.0, max(0.0, block["frame"] / total_frames))
        if block.get("progress") == "end":
            frac = 1.0
        progress_cb(ProgressEvent(
            stage=stage, stage_index=1, stage_total=1,
            fraction_in_stage=frac, current_pid=block.get("_pid"),
        ))

    def _on_pid(pid: int) -> None:
        progress_cb(ProgressEvent(
            stage=stage, stage_index=1, stage_total=1,
            fraction_in_stage=0.0, current_pid=pid,
        ))

    run_with_progress(cmd, _on_block, check=True,
                      total_frames=total_frames, on_pid=_on_pid)


def _render_concat(clip_paths: list[Path], out: Path, *, keep_audio: bool,
                   progress_cb: ProgressCallback | None = None) -> None:
    if len(clip_paths) == 1:
        shutil.copyfile(clip_paths[0], out)
        if progress_cb is not None:
            progress_cb(ProgressEvent(
                stage="assemble", stage_index=1, stage_total=1,
                fraction_in_stage=1.0, current_pid=None,
            ))
        return
    concat_file = out.parent / "concat.txt"

    def _quote_concat(p: Path) -> str:
        # ffmpeg concat demuxer escapes single quotes inside '...' as '\''
        return p.as_posix().replace("'", r"'\''")

    concat_file.write_text("\n".join(f"file '{_quote_concat(p)}'" for p in clip_paths))
    cmd = [
        "ffmpeg", "-y", "-v", "error",
        "-f", "concat", "-safe", "0", "-i", str(concat_file),
        "-c", "copy", str(out),
    ]
    # concat-copy is so fast we rarely see more than one `-progress` block,
    # but plumbing the callback through keeps the assemble stage's % bar
    # ticking instead of stalling at 0 until the subprocess exits.
    _run_assemble_with_progress(cmd, progress_cb)


def _extract_jcut_audio(src: Path, start_s: float, duration_s: float, out_wav: Path) -> bool:
    """Extract a short stereo 48kHz audio pre-roll clip for a J-cut (audio leads picture)."""
    cmd = [
        "ffmpeg", "-y", "-v", "error",
        "-ss", f"{max(0.0, start_s):.3f}",
        "-t", f"{duration_s:.3f}",
        "-i", str(src),
        "-vn", "-ar", "48000", "-ac", "2",
        str(out_wav),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, check=False, timeout=15)
        return proc.returncode == 0 and out_wav.is_file() and out_wav.stat().st_size > 100
    except (OSError, subprocess.SubprocessError):
        return False


def _render_filter_complex(clip_paths: list[Path], durations: list[float],
                           entries: list[dict],
                           *, title_pngs: list[Path], title_times: list[dict],
                           total_duration_s: float,
                           target_fps: int, keep_audio: bool,
                           encoder: EncoderProfile,
                           out: Path,
                           jcut_clips: list[tuple[Path, float, float]] | None = None,
                           progress_cb: ProgressCallback | None = None) -> None:
    """Build a single ffmpeg call with xfade transitions, PNG titles, and J-cut audio."""
    inputs: list[str] = []
    # Prerendered clips are already in the encoder's pixfmt, so we don't add
    # `-hwaccel videotoolbox` here — the HW-decode win lives in _prerender_clip
    # where the inputs are the heavy original sources (HEVC GoPro etc.).
    for p in clip_paths:
        inputs += ["-i", str(p)]
    for p in title_pngs:
        inputs += ["-loop", "1", "-i", str(p)]
    jcut_list = list(jcut_clips or [])
    jcut_base_idx = len(clip_paths) + len(title_pngs)
    for wav_p, _onset_s, _dur_s in jcut_list:
        inputs += ["-i", str(wav_p)]

    n_clips = len(clip_paths)
    xfade_graph, video_label = build_xfade_graph(
        n_clips, durations, entries, target_fps=target_fps,
    )

    parts: list[str] = []
    if xfade_graph:
        parts.append(xfade_graph)

    final_v = video_label
    if title_pngs:
        title_inputs = [(n_clips + i, t) for i, t in enumerate(title_times)]
        overlay = build_overlay_chain(video_label, title_inputs, out_label="v_out")
        if overlay:
            parts.append(overlay)
            final_v = "v_out"

    if keep_audio:
        # Match audio seams 1:1 with video seams in `build_xfade_graph`:
        # non-cut boundaries with tdur >= 0.05 use `acrossfade=d=tdur`, while
        # hard-cut boundaries use `concat=n=2:v=0:a=1` (0s overlap) so mixed
        # cut/crossfade edits never drift 100ms per hard cut.
        soft_audio = has_non_cut(entries)
        a_base_label = "a_base" if jcut_list else "a_out"
        if soft_audio and n_clips > 1:
            last = "0:a"
            for i in range(1, n_clips):
                t = entries[i].get("transition_in") or {}
                kind = t.get("kind") or "cut"
                tdur = float(t.get("duration_s") or 0.0)
                label = f"axf{i}" if i < n_clips - 1 else a_base_label
                if kind != "cut" and tdur >= 0.05:
                    tdur = max(0.05, min(0.9, tdur))
                    parts.append(
                        f"[{last}][{i}:a]acrossfade=d={tdur:.3f}:c1=tri:c2=tri[{label}]"
                    )
                else:
                    parts.append(
                        f"[{last}][{i}:a]concat=n=2:v=0:a=1[{label}]"
                    )
                last = label
        else:
            a_concat = "".join(f"[{i}:a]" for i in range(n_clips))
            parts.append(f"{a_concat}concat=n={n_clips}:v=0:a=1[{a_base_label}]")

        if jcut_list:
            jcut_inputs = [
                (jcut_base_idx + k, onset_s, dur_s)
                for k, (_p, onset_s, dur_s) in enumerate(jcut_list)
            ]
            jc_graph = build_jcut_preroll_graph(a_base_label, jcut_inputs, out_label="a_out")
            if jc_graph:
                parts.append(jc_graph)

    filter_complex = ";".join(parts) if parts else ""

    cmd = ["ffmpeg", "-y", "-v", "error"] + inputs
    if filter_complex:
        cmd += ["-filter_complex", filter_complex]
    # build_xfade_graph now normalizes the single-input case too, so final_v
    # is always a labeled stream (e.g. "v0"/"seg0"/"x42").
    cmd += ["-map", f"[{final_v}]"]
    if keep_audio:
        cmd += ["-map", "[a_out]", "-c:a", "aac", "-b:a", "192k"]
    else:
        cmd += ["-an"]
    cmd += [
        *encoder.video_args,
        "-pix_fmt", encoder.pix_fmt,
        "-r", str(target_fps),
        "-t", f"{total_duration_s:.3f}",
        str(out),
    ]
    total_frames = max(1, int(total_duration_s * target_fps))
    _run_assemble_with_progress(cmd, progress_cb, stage="assemble",
                                total_frames=total_frames)


def _final_mux(intermediate: Path, plan: dict, output: Path,
               *, audio_mix: str, keep_audio: bool, target_fps: int = DEFAULT_FPS,
               is_preview: bool = False,
               clean_audio: bool = True,
               two_pass_loudnorm: bool = True,
               progress_cb: ProgressCallback | None = None) -> None:
    song = plan["song"]
    music_db = plan.get("music_db", -8)
    clip_db = plan.get("clip_db")
    a_filter_base = audio_filtergraph(
        audio_mix, music_db, clip_db=clip_db, clean_audio=clean_audio,
        spotlight_entries=plan.get("entries"),
    )

    # Probe intermediate duration so we can fade the final audio out at the tail.
    try:
        dur = float(subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "csv=p=0", str(intermediate)],
            check=True, capture_output=True, text=True,
        ).stdout.strip())
    except (FileNotFoundError, OSError, subprocess.CalledProcessError, ValueError):
        dur = 0.0

    # Where in the song do the cuts actually live? The planner places the
    # first cut at song_meta.intro_end_s (or drop/silence-trimmed start), so we
    # seek the music there so output t=0 lines up with the synced song slice.
    song_start_s = float(
        plan.get("song_start_s",
                 plan.get("song_meta", {}).get("intro_end_s", 0.0))
    )

    song_inputs: list[str] = []
    if song_start_s > 0.05:
        song_inputs += ["-ss", f"{song_start_s:.3f}"]
    song_inputs += ["-i", song]

    # 2-pass linear loudnorm (skipped in --preview or when explicitly disabled):
    # measures integrated LUFS/TP/LRA in a fast audio-only pass so the final
    # mix hits -14 LUFS linearly with zero dynamic pumping on quiet passages.
    ln_stats: dict[str, str] | None = None
    if two_pass_loudnorm and not is_preview and intermediate.is_file():
        ln_stats = measure_loudnorm(
            intermediate, song_inputs, a_filter_base, duration_s=dur,
        )
        if ln_stats:
            log(f"  audio mastering: 2-pass linear loudnorm "
                f"({ln_stats['input_i']} LUFS → -14 LUFS, TP {ln_stats['input_tp']} dB)")

    # Loudness-normalize the mix to -14 LUFS BEFORE the tail fade so loudnorm
    # never pumps/fights the fade-out back up to full volume.
    # loudnorm internally upsamples to 192kHz — aresample restores 48k.
    ln_chain = build_loudnorm_filter(ln_stats)
    a_filter = (
        a_filter_base.replace("[a_out]", "[a_norm]")
        + f";[a_norm]{ln_chain}[a_out]"
    )

    # When we sought into the song (drop-hook start or silence-trim), add a
    # subtle 0.25s audio entrance ramp so the music never clicks/slams at t=0.
    if song_start_s > 0.05 and dur > 0.6:
        a_filter = (
            a_filter.replace("[a_out]", "[a_in]")
            + ";[a_in]afade=t=in:st=0:d=0.250:curve=qsin[a_out]"
        )

    # Scale the fade to the output length: 1.5s tail for normal-length edits,
    # shorter when the output is very short. Always at least 200ms.
    fade_out_d = max(0.2, min(1.5, dur * 0.05))
    if dur > fade_out_d + 0.1:
        fade_start = max(0.0, dur - fade_out_d)
        a_filter = (
            a_filter.replace("[a_out]", "[a_pre]")
            + f";[a_pre]afade=t=out:st={fade_start:.3f}:d={fade_out_d:.3f}:curve=qsin[a_out]"
        )

    cmd = [
        "ffmpeg", "-y", "-v", "warning", "-stats",
        "-i", str(intermediate),
        *song_inputs,
        "-filter_complex", a_filter,
        "-map", "0:v",
        "-map", "[a_out]",
        "-shortest",
        "-c:v", "copy",
        "-c:a", "aac", "-b:a", "192k",
        str(output),
    ]
    # `-c:v copy` means video frames stream through verbatim; ffmpeg still
    # emits `frame=N` ticks though, so the mux bar fills smoothly. Use the
    # probed intermediate duration × target_fps as the frame target.
    total_frames = max(1, int(dur * target_fps)) if dur > 0 else None
    _run_assemble_with_progress(cmd, progress_cb, stage="mux",
                                total_frames=total_frames)
