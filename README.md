# aftermovie

GoPro Quik-style aftermovie generator, driven by a prompt, a CLI, or a local web GUI. Point Claude, the CLI, or `aftermovie select` at a folder of clips + a song, and get a beat-synced MP4 back.

Runs 100% locally via `ffmpeg` + `librosa` + GPMF telemetry; no cloud upload, no accounts.

## Highlights

- **Human storytelling & pacing** — combines GoPro HiLight tags, GPMF accelerometer/gyro/GPS9+GPS5 telemetry, **DJI `.SRT` drone telemetry** (Haversine 3D speed), **face-prominence close-up scoring**, **universal peak centering** (centers cheers/laughter, jumps, HiLights, and faces ~42% into the cut), **establishing-shot openers & anti-slideshow / people-vs-scenery rhythm**, **ascending climax build + warm human closing shot**, **voice-breathing slot affinity**, **hero spotlight music dips & audio J-cuts** (incoming laughter/cheers softly lead picture cuts), **multi-day trip chapters** (`--titles chapters` with automatic `DAY 1`/`DAY 2` lower-thirds & `fadeblack` breaths), librosa song-section phrasing, and optional `--start-at-drop` hook seeking.
- **Cinematic visual polish & audio craft** — **smooth animated title cards** (alpha fade-in/out + gentle drift-up), **opening breath fade-in**, **face-aware Ken Burns on photos & deadzone 9:16/1:1 reframing**, **mixed-camera color/contrast/exposure harmony**, **anti-whiplash & exposure-jump-aware transitions**, **blurred portrait backdrop** (`--portrait-bg blur|black`), **2-pass `vidstab` stabilization** (`deshake` fallback), **per-theme finishing polish** (vignette & film grain), **drop-hit micro zoom-punch** (auto-enabled on `punchy`), **section-boundary dip-to-black** (`fadeblack`), **optional GoPro/DJI telemetry HUD** (`--telemetry-hud`), **curved voice-audio edges & outdoor wind-rumble cleanup** (`highpass=f=95`), **2-pass linear `-14 LUFS` loudnorm mastering**, **automatic silent-intro trim & downbeat phrase-aligned endings**, **audio-peak spotlight** (+2.5 dB on cheers/laughs), and **multi-aspect export** (`--aspects 16:9,9:16`).
- **Interactive web GUI (`aftermovie select`) — Clean White Studio, GPMF Gyro HyperSmooth & Live WebGL 3D-LUT** — powered automatically by a native Rust (`axum`/`tokio`/`rayon`) editor server (prebuilt macOS ARM64 & Linux x86_64 binaries on GitHub Releases, or local `cargo` build; `--engine auto|rust|python`) with **pure-Rust GoPro GPMF `GYRO` HyperSmooth** (`gpmf_gyro.rs` reads 200 Hz gyro streams straight from MP4 `gpmd` tracks in <2 ms, with multi-core optical patch-tracking fallback and native `aftermovie-editor stabilize` 1080p/4K final render acceleration), **live WebGL 3D-LUT (`.cube`) GPU color preview** (`🎨 Live LUT`), **sub-millisecond Rust in-memory Plan Engine** (`plan_engine.rs` with 50-step Undo/Redo, `✂ Split` (`S`), and atomic disk sync), **8-frame click-to-slip Filmstrip Trim** (`/api/media/filmstrip`), **60 ms Rust Song Waveform** behind the timeline scrubber (`/api/media/waveform`), **sliding-window segment preview & prefetch** (`preview.rs`), and a **clean white light-mode 2-column Studio UI** (Live Dual-Deck Monitor + always-visible Per-Clip Editor with Slip, Trim, Split, Speed, HyperSmooth strength `Off`/`Gentle`/`GoPro Quik`/`Locked`, **🎬 GoPro Quik Smooth** preset, Transitions, Audio Spotlight, Swap, Pin, **🧹 Deduplicate** & **🔁 Dup** badges, Live Titles & Day Chapters, and one-click **16:9 + 9:16** multi-aspect export).
- **MCP server for Claude Code** — supports both `mcp >= 2.0` (`MCPServer`) and `mcp 1.x` (`FastMCP`) with background jobs, plan inspection/tweaking, and full config parity with the CLI.
- **Fast local rendering & HDR tone-mapping** — automatic HDR → SDR Rec.709 tone-mapping (`zscale` + `tonemap=hable`) for iPhone Dolby Vision / GoPro 10-bit HLG footage before LUT grading (`--no-tonemap` to opt out), hardware-accelerated VideoToolbox HEVC on Apple Silicon (plus optional NVENC), parallel per-cut encoding, persistent analyze/song/prerender caches, and a 720p `--preview` mode.
- **Mixed media & devices** — native video (`.mp4`, `.mov`, `.m4v`, `.insv`, `.lrv`), iPhone Live Photos (paired `.HEIC`+`.MOV` and single-file embedded MOVs via `exiftool`), standalone stills with Ken Burns motion, and direct import from GoPro SD cards, Apple Photos, or connected USB devices.

## Install

```bash
# macOS (Homebrew)
brew install ffmpeg                            # optional: brew install exiftool
bash scripts/setup.sh                          # creates ~/.skills-data/aftermovie/venv
```

On Linux / manual setups:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[mcp]"                        # or ".[all]" for mediapipe/opencv/heif extras
aftermovie doctor
```

`scripts/setup.sh` is idempotent: it installs into `~/.skills-data/aftermovie/venv`, registers the MCP server in `~/.claude/.mcp.json`, and runs `aftermovie doctor`.

## Use it from the Web GUI (`aftermovie select`)

```bash
aftermovie select ~/Movies/Iceland2026 --song ~/Music/song.mp3
```

Opens a local dark-mode workspace in your browser where you can:

1. Filter, search, favorite (★), ban (✕), or trim source clips and photos.
2. Pick or upload a song and see its detected BPM, sections, and target length cutoff on an interactive energy curve.
3. Click **Generate Plan** to preview the exact beat-synced timeline, reorder/pin/remove cuts, inspect per-cut score components, and tweak transitions.
4. Click **Preview Plan** for a fast 720p draft, then **Render Plan** (or promote a preview) and watch the output right in the modal.

## Use it from Claude Code

The skill lives at [SKILL.md](SKILL.md). Once `~/.claude/skills/aftermovie` points at this repo (and Claude Code is restarted after `scripts/setup.sh`), ask Claude:

> Make me an aftermovie from `~/Movies/Iceland2026` using `~/Music/song.mp3`

Claude will analyze the folder, propose a beat-synced plan, let you tweak cuts, and render the final MP4 via the MCP tools.

## Use it from the CLI

One-shot edit (full song length by default, or pass `--length` / `--max-length`):

```bash
aftermovie auto \
  --clips ~/Movies/Iceland2026 \
  --song ~/Music/song.mp3 \
  --output ~/Movies/iceland.mp4 \
  --theme cinematic
```

Fast 720p draft before a full render:

```bash
aftermovie auto --clips ~/Movies/Iceland2026 --song ~/Music/song.mp3 \
  --output ~/Movies/iceland-preview.mp4 --theme cinematic --preview
```

Multi-aspect export (YouTube 16:9 + Reels/TikTok 9:16 from one scored plan) with auto title card and telemetry HUD:

```bash
aftermovie auto --clips ~/Movies/Iceland2026 --song ~/Music/song.mp3 \
  --output ~/Movies/iceland.mp4 --theme punchy \
  --aspects 16:9,9:16 --titles auto --telemetry-hud
```

Or run the pipeline stage-by-stage (reusing `catalog.json` / `plan.json` for instant iteration):

```bash
aftermovie analyze --clips <folder> --out catalog.json
aftermovie score   --catalog catalog.json --song <track> --out plan.json --theme punchy
# inspect or edit plan.json
aftermovie render  --plan plan.json --output out.mp4
# promote a preview plan to final quality:
aftermovie render  --from-plan plan.json --output out-final.mp4
```

### CLI subcommands

| Command | Purpose |
| --- | --- |
| `aftermovie auto` | Full analyze → score → render pipeline |
| `aftermovie select [folder]` | Launch the interactive local web GUI |
| `aftermovie analyze` | Scan clips/stills + telemetry/motion/audio into `catalog.json` |
| `aftermovie score` | Analyze song + build a beat-synced `plan.json` |
| `aftermovie render` (`render-from-plan`) | Render an MP4 from a `plan.json` (supports `--preview`, `--from-plan`, `--dry-run`) |
| `aftermovie import` | Import footage from Apple Photos, GoPro SD cards, or USB devices |
| `aftermovie bench --plan <plan.json>` | Benchmark available video encoders against a plan |
| `aftermovie cache stats\|clear` | Inspect or clear the prerender clip cache |
| `aftermovie init-config` / `show-config` | Create or inspect `~/.aftermovie/aftermovie.env` defaults |
| `aftermovie doctor` | Check `ffmpeg`, encoders, optional ML extras, fonts, and LUTs |

## Themes

Four built-in presets in [src/aftermovie/themes.py](src/aftermovie/themes.py) (see [references/themes.md](references/themes.md)):

| Theme | LUT | Music | Pace | Transitions | Audio mix | Speed ramps |
| --- | --- | --- | --- | --- | --- | --- |
| `cinematic` | `cinematic.cube` | `-9 dB` | `medium` | `soft` | `ducked` | on |
| `punchy` | `punchy.cube` | `-6 dB` | `fast` | `auto` | `ducked` | on |
| `chill` | `chill.cube` | `-10 dB` | `slow` | `soft` | `ducked` | off |
| `nostalgic` | `nostalgic.cube` | `-10 dB` | `medium` | `soft` | `ducked` | on |

Pass `--theme <name>`. Drop custom `.cube` files into `assets/luts/` and select them with `--lut <name>` (or `--lut none` to disable grading). Explicit CLI flags always override theme values.

## Output & Hardware Acceleration

- **Defaults**: 1080p (`1920x1080`) @ 30fps, 16:9, full song duration (override with `--res 3840x2160`, `--fps 60`, `--aspect 9:16` / `1:1`, `--length 60`).
- **Encoders**: `hevc_videotoolbox` on Apple Silicon (`h264_videotoolbox` available), `libx264` elsewhere, plus opt-in `h264_nvenc` / `hevc_nvenc` via `AFTERMOVIE_VIDEO_CODEC`.
- **Explainability**: Every entry in `plan.json` records `reasons` and per-component `components` (`hilight_tag`, `accl_jump`, `gps_speed`, `motion`, `audio`, `audio_peak`, `gyro_spin`, `face`, `user_favorite`, `blurry`, `poor_exposure`).

## Development

```bash
pip install -e ".[dev,mcp]"
ruff check src tests
pytest
# Optional Playwright browser E2E tests:
pip install -e ".[dev,mcp,e2e]" && playwright install chromium
pytest tests/test_select_e2e_playwright.py
```

Test fixtures are generated by `python tests/fixtures/build.py` and committed under `tests/fixtures/`. See [CONTRIBUTING.md](CONTRIBUTING.md) for architecture notes and contribution guidelines.

## Repository layout

```text
claude-aftermovie-skill/
  SKILL.md                        # Claude Code skill instructions
  CONTEXT.md                      # Architecture & scope boundaries
  CONTRIBUTING.md                 # Development & PR guidelines
  pyproject.toml                  # Package metadata, optional extras, ruff config
  src/aftermovie/
    cli.py                        # Subcommand CLI dispatcher
    effective_config.py           # Layered CLI > env > theme > defaults resolver
    themes.py                     # Canonical theme presets & ThemeResolver
    pipeline_runner.py            # Shared auto + plan-only pipeline engine
    telemetry/                    # Recursive GPMF (ACCL/GYRO/GPS5/GPS9) & streaming HMMT
    analyze/                      # Motion, audio, faces, quality, embeddings, Live Photos, cache
    score/                        # Song analysis + cache, 11-component scorer, dedup
    render/                       # Encoders, speed ramps, transitions, reframing, prerender cache
    select/                       # Local web GUI server + static frontend
    import_sources/               # GoPro SD, Apple Photos, ImageCapture USB importers
    mcp_server/                   # MCP v1/v2 server + background job registry
  assets/luts/                    # Built-in .cube color LUTs
  references/                     # Editing recipe, themes, GPMF format
  tests/                          # Pytest suite + synthetic media fixtures
  scripts/
    aftermovie.py                 # Back-compat shim → aftermovie.cli:main
    setup.sh                      # One-time local installer & MCP setup
```

## License

MIT.
