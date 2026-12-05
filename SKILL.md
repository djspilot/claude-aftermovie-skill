---
name: aftermovie
description: Create GoPro-style beat-synced aftermovies from a folder of mixed footage (GoPro clips, iPhone video, Live Photos, drone, screen recording) plus a song. Triggers whenever the user wants to make a montage, highlight reel, aftermovie, recap, travel video, sports edit, or beat-synced video, and whenever they mention assembling clips automatically. Use this skill even if the user does not say "aftermovie" — "make a video from my trip clips", "edit this folder to music", "GoPro-style edit", "highlight my best moments", or "auto-edit these clips" all count. Runs locally on the user's machine via ffmpeg + librosa + GPMF telemetry, no cloud. Exposes an MCP server (preferred when connected), a local web GUI (`aftermovie select`), and a CLI fallback.
---

# Aftermovie

A skill that turns a folder of video clips/photos and a song into a beat-synced highlight video — the GoPro Quik recipe, running natively.

## When this skill applies

Use this skill whenever the user wants to assemble multiple clips into a single edited video paced to music. Trigger phrases:

- "Make me a video from my trip footage"
- "Edit this folder to `<song>`"
- "Make a GoPro-style edit"
- "Auto-cut these clips to the beat"
- "Highlight reel of `<event>`"

Do NOT use this skill for single-clip operations (trimming one video, applying a filter, format conversion). Use plain `ffmpeg` for those.

## First-run setup

If the user hasn't installed yet, point them at:

```bash
bash scripts/setup.sh
```

The setup script creates a venv at `~/.skills-data/aftermovie/venv`, installs the package with MCP support, registers an entry in `~/.claude/.mcp.json`, and runs `aftermovie doctor`. Idempotent.

After setup the user must restart Claude Code once for the MCP server to spawn.

## Preferred workflow — MCP

When the MCP server is connected, tools prefixed `mcp__aftermovie__*` are available. Use them for the whole flow. Do NOT fall back to Bash if MCP is available.

1. `mcp__aftermovie__list_themes` / `mcp__aftermovie__aftermovie_list_luts` — if the user is vague, show the four themes or available LUTs and let them pick.
2. `mcp__aftermovie__analyze_folder({path})` — returns `{job_id, catalog_id, cached}`. If `job_id` is set, poll `get_job` until `status == "done"`. If `cached` is true, the catalog already exists and you can skip straight to step 3.
3. `mcp__aftermovie__inspect_clip({catalog_id, clip_path})` — optional deep dive into a specific clip's telemetry, quality, faces, and energy curves.
4. `mcp__aftermovie__propose_plan({catalog_id, song_path, theme, target_length_s?, aspect, start_at_drop?, tonemap?, portrait_bg?, polish?, telemetry_hud?, telemetry_unit?, auto_titles?, chapters?, title_text?})` — synchronous, returns `{plan_id, summary: {n_cuts, total_length_s, sources_used, bpm}}`. Respects per-folder favorites/bans/trims saved from `aftermovie select`. Pass `start_at_drop: true` to jump straight to the song's build/drop hook on short Reels, `auto_titles: true` to derive an opening card from folder name + EXIF dates, `chapters: true` for automatic multi-day `DAY 1`/`DAY 2` lower-thirds, or `telemetry_hud: true` for a minimal speed/G-force pill on action peaks. Show the summary to the user.
5. `mcp__aftermovie__get_plan({plan_id})` — fetch full entries (including `reasons` and `components`) if the user wants to inspect them.
6. If the user wants changes, `mcp__aftermovie__tweak_plan({plan_id, ops})` returns a new `plan_id`. Supported ops:
   - `{op: "exclude_source", source}` — drop all cuts from one source file
   - `{op: "remove_entry", beat_index}` — remove a single cut and recompute beat timestamps
   - `{op: "reorder", from_index, to_index}` — move a cut to a new position in the timeline
   - `{op: "set", path, value}` — adjust plan-level render settings (e.g. `path="music_db", value=-12`, `path="aspect", value="9:16"`, `path="lut", value="punchy"`)
   - `{op: "swap", beat_index, with_candidate_rank}` — replace one cut with the next-highest-scoring alternative
   - `{op: "pin", beat_index, source, start_s, end_s}` — lock a specific source segment to a beat
7. `mcp__aftermovie__render_plan({plan_id, output_path, preview?})` — returns `{job_id}`. Poll `get_job` until done. Result includes `output_path`, `duration_s`, and `streams`.
8. Or use `mcp__aftermovie__auto(...)` for a single-call end-to-end job using the same `resolve_config` defaults as the CLI.

Use `cancel_job` if the user changes their mind during a long analyze or render.

## Interactive Web GUI & CLI fallback

If the user prefers curating clips visually (favorites, bans, trim ranges, interactive plan timeline, in-browser playback), suggest:

```bash
~/.skills-data/aftermovie/venv/bin/aftermovie select <folder> [--song <track>]
```

If the MCP server is not connected, use the CLI via Bash:

```bash
~/.skills-data/aftermovie/venv/bin/aftermovie auto \
  --clips <folder> --song <track> --output <out.mp4> [--theme <name>] [--preview]
```

Or staged:

```bash
aftermovie analyze --clips <folder> --out catalog.json
aftermovie score   --catalog catalog.json --song <track> --out plan.json
aftermovie render  --plan plan.json --output out.mp4
# Or re-render a preview plan at full quality:
aftermovie render  --from-plan plan.json --output out-final.mp4
```

Other helpful CLI commands: `aftermovie import` (Apple Photos / GoPro SD / USB devices), `aftermovie cache stats|clear`, `aftermovie bench --plan plan.json`, `aftermovie doctor`, `aftermovie init-config`, `aftermovie show-config`.

## Theme-prompt parsing

When the user describes a vibe rather than naming a theme, map it:

- "epic" / "hype" / "intense" → `punchy`
- "cinematic" / "film" / "moody" → `cinematic`
- "vibe" / "chill" / "aesthetic" / "lofi" → `chill`
- "throwback" / "memories" / "old school" → `nostalgic`
- "Instagram" / "TikTok" / "Reels" / "vertical" → `aspect: "9:16"`
- "YouTube" / "widescreen" → `aspect: "16:9"`
- "square" → `aspect: "1:1"`

## When to ask vs. assume

Ask up-front ONLY if missing:

- Clip folder path
- Song path

Everything else has a sensible default. Show the plan summary (`n_cuts`, `total_length_s`, `bpm`, `sources_used`) before rendering so the user can intervene. Don't ask "should I render now?" — propose, summarize, render.

## User-editable defaults (env file)

`aftermovie init-config` writes `~/.aftermovie/aftermovie.env` with every knob the user might want to set as a default: theme, aspect, pace, transitions, audio_mix, music_db, moments_per_source, etc. Both the CLI and MCP `auto` load this file so bare runs use the user's preferences.

CLI / tool flags always win over the env file; the env file wins over theme presets and built-in defaults. Run `aftermovie show-config` to inspect the effective values.

## Output length

By default, an edit runs for the **full song duration** (no arbitrary 90s cap). Pass `target_length_s` (MCP) or `--length` / `--max-length` (CLI) to cap shorter. Typical good lengths:

- 30–45s — Instagram / Reels post
- 60–90s — TikTok / YouTube Short
- 2–4 min (full song) — travel / event highlight reel

If the user gives a platform cue ("Instagram Reel"), cap appropriately (e.g. 45s–60s). If candidates run out before the target length, the plan finishes shorter — tell the user the count (or mention `--moments-per-source` if they want more cuts per source clip).

## Stills + Live Photos

iPhone photo dumps mix video clips, Live Photos, and still HEIC/JPG. The analyzer handles all three:

- **Native video** (`.mp4 .mov .m4v .insv .lrv`) — used directly.
- **Live Photo pairs** — when a `*.HEIC`/`*.JPG` shares the same folder and stem as a `*.MOV`, the still is dropped (the MOV already carries the motion).
- **Single-file Live Photos** — HEIC/JPG files with an embedded MOV payload are extracted automatically when `exiftool` is installed (falls back to a still if `exiftool` is absent).
- **Standalone stills** (`.heic .heif .jpg .jpeg .png`) — auto-materialized to 2.5-second mp4 clips with a subtle Ken Burns zoom (or side-by-side duo collage for same-moment portraits in landscape edits), cached under `~/.skills-data/aftermovie/cache/stills/`.

Pass `include_stills: false` (MCP) or `--no-stills` (CLI) to ignore photos. `--still-duration N` controls the per-still clip length.

## Iterating on the plan

If the user pushes back on a specific cut or source — "drop clip_07.mp4", "remove cut #4", "make music quieter" — apply `tweak_plan`:

```
tweak_plan({plan_id, ops: [{op: "exclude_source", source: "/Users/.../clip_07.mp4"}]})
tweak_plan({plan_id, ops: [{op: "remove_entry", beat_index: 3}]})
tweak_plan({plan_id, ops: [{op: "set", path: "music_db", value: -12}]})
```

If they want a different length, pace, or theme, call `propose_plan` again with the updated `target_length_s` or `theme` — it's fast because both the clip catalog and song analysis are cached on disk.

## Defaults

- **Length**: full song duration (no cap unless specified).
- **Aspect**: `16:9`.
- **Theme**: none unless specified (in MCP prompts, `cinematic` is a great default when no vibe is named).
- **Resolution**: 1080p (`1920x1080`, or 720p in `--preview` mode). `--res 3840x2160` for 4K.
- **FPS**: 30.
- **Audio mix**: `ducked`.

## Pipeline summary

1. **Analyze** — scan video files, Live Photos, and stills in parallel (with per-clip disk caching). Extract GoPro GPMF telemetry (`ACCL`, `GYRO`, `GPS5`/`GPS9`), DJI drone `.SRT` telemetry, streaming HiLight tags (`HMMT`), per-second motion energy (`YDIF`), audio RMS, optional face detections with prominence scoring, sharpness/exposure quality, and perceptual/semantic embeddings. Write `catalog.json`.
2. **Score** — librosa tempo + beats + downbeats + intro boundary + leading silence detection + song sections (cached on disk). Trims dead leading silence, snaps explicit mid-song `--max-length` endings onto musical downbeats, scores every candidate window across 11 components (HiLight, accel jump, GPS speed, gyro spin, motion, audio, audio peak, face prominence, user favorite, blurry/exposure penalties), deduplicates near-identical shots, suppresses rapid bursts, generates optional `--titles auto` trip cards, marks drop-hit zoom punches (`punchy` / `--drop-punch`), and greedy-fills beat slots. Write `plan.json`.
3. **Render** — parallel per-cut ffmpeg passes (trim, blurred vertical backdrop or face-tracked reframe, smooth speed ramp, subtle drop-hit micro zoom-punch, optional 2-pass `vidstab` stabilization with `deshake` fallback, automatic HDR → SDR tone-mapping on HLG/PQ/Dolby Vision clips, LUT, subtle per-theme vignette/grain polish, optional GoPro/DJI telemetry HUD) with prerender caching. Concat or `filter_complex` transitions (`crossfade` / `whip` / section-boundary `fadeblack` dip-to-black) + title cards, outdoor wind-rumble cleanup (`highpass=f=95`), audio-peak spotlight (+2.5 dB on cheers/laughs), voice-aware sidechain music ducking, and 2-pass linear `-14 LUFS` loudness mastering. Supports multi-aspect export (`--aspects 16:9,9:16`). Write the MP4.

See [references/recipe.md](references/recipe.md) for the editorial reasoning, [references/themes.md](references/themes.md) for theme specs, and [references/gpmf.md](references/gpmf.md) for telemetry format.

## Vertical output (TikTok / Reels / Shorts)

When the user mentions Instagram, TikTok, Reels, or vertical, set `aspect: "9:16"` in `propose_plan`. If face detection is available (mediapipe installed + model present — `aftermovie doctor` reports it), the renderer smoothly interpolates the horizontal crop window to keep faces centered as they move. Pass `reframe: false` (`--no-reframe`) to fall back to center-crop.

## Failure modes to watch for

- **No clips found** — analyzer skipped everything. Supported extensions: video (`.mp4 .mov .m4v .insv .lrv`) and stills (`.heic .heif .jpg .jpeg .png` unless `--no-stills`).
- **Song shorter than `target_length_s`** — output is clipped to song length; mention this.
- **MCP server not registered** — run `bash scripts/setup.sh` again, restart Claude Code.
- **Slow first analyze step** — expected on uncached footage (~5–10s per minute of 4K source). Subsequent runs reuse the per-clip analyze cache and `catalog_id`.
- **All clips look the same** — visual/semantic dedup and burst suppression will prune near-duplicates; suggest mixing in B-roll or raising `moments_per_source` if too few clips remain.
- **Mediapipe unavailable** — face detection and 9:16 smart reframing degrade gracefully to centered crop. Run `aftermovie doctor` to inspect optional extras.
