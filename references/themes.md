# Theme Presets

Themes are preset bundles of look-and-feel knobs (`lut`, `music_db`, `no_speed_ramp`, `transitions`, `audio_mix`, `pace`) defined in [src/aftermovie/themes.py](../src/aftermovie/themes.py) (`THEMES` + `ThemeResolver`).

Pass `--theme <name>` to the CLI, pick one in `aftermovie select`, or set `AFTERMOVIE_THEME=<name>` in `~/.aftermovie/aftermovie.env`. Precedence is always:

`built-in defaults` < `theme preset` < `env file` < `explicit CLI / tool flags`

## Built-in themes

### `cinematic`
- **LUT**: `cinematic.cube` — neutral with slightly cool shadows, gentle S-curve contrast, lifted blacks
- **Finishing polish**: subtle soft vignette (`vignette=PI/6`, disabled with `--no-polish` or in `--preview`)
- **Music**: `-9.0 dB`
- **Pace**: `medium`
- **Transitions**: `soft` (glide-y crossfades + section-boundary `fadeblack` dip-to-black)
- **Audio mix**: `ducked`
- **Speed ramping**: on
- **Use for**: travel, landscapes, drone, movie-trailer recaps

### `punchy`
- **LUT**: `punchy.cube` — heavier contrast, punchier saturation, deeper blacks
- **Finishing polish**: subtle tight vignette (`vignette=PI/7`) + drop-hit micro zoom-punch (`1.07× → 1.0×` ease-out on drop downbeats, `--no-drop-punch` to disable)
- **Music**: `-6.0 dB` (hotter music driving the edit)
- **Pace**: `fast`
- **Transitions**: `auto` (crossfades + whip wipes on peak cuts)
- **Audio mix**: `ducked`
- **Speed ramping**: on
- **Use for**: sports, action, MTB, snowboarding, hype reels

### `chill`
- **LUT**: `chill.cube` — desaturated, warm, soft contrast
- **Finishing polish**: clean (no grain or vignette)
- **Music**: `-10.0 dB`
- **Pace**: `slow`
- **Transitions**: `soft`
- **Audio mix**: `ducked`
- **Speed ramping**: off (clips stay at 1×)
- **Use for**: lifestyle, B-roll, food, hangouts, slow travel

### `nostalgic`
- **LUT**: `nostalgic.cube` — warm highlights, lifted blacks, subtle film fade
- **Finishing polish**: subtle film grain (`noise=alls=4:allf=t+u`) + warm vignette (`vignette=PI/5`)
- **Music**: `-10.0 dB`
- **Pace**: `medium`
- **Transitions**: `soft`
- **Audio mix**: `ducked`
- **Speed ramping**: on
- **Use for**: family videos, throwback edits, retrospectives

## Knobs controlled by themes (and overridable)

- **`lut`**: `.cube` file stem from `assets/luts/` or absolute path. Pass `--lut none` (or `off`) to disable color grading even when a theme is active.
- **`audio_mix`** ∈ `{"music_only", "ducked", "clip_only"}`: all four themes default to `ducked` so voices and ambient reactions stay intelligible under the soundtrack via `sidechaincompress`.
- **`transitions`** ∈ `{"cut", "soft", "auto"}`:
  - `cut` — hard cuts on the beat (uses the fastest concat path).
  - `soft` — smooth crossfades between cuts.
  - `auto` — crossfades plus directional whip wipes on high-energy beats (static stills stay on fades/cuts, never whips).
- **`pace`** ∈ `{"slow", "medium", "fast"}`: controls beat-slot cut density across song sections.
- **`titles`**: optional `{kind, text, duration_s, at_s?}` cards (`intro`, `outro`, or timed overlays), rendered as PIL PNGs so they work even on ffmpeg builds without `libfreetype`.

## Custom LUTs, fonts, and themes

- **Custom LUTs**: Drop any `.cube` file into `assets/luts/` and pass `--lut <stem>` (or pass an absolute path).
- **Custom fonts**: Drop `.ttf`/`.otf` files into `assets/fonts/` (names containing `display` are preferred for big intro titles; `sans` for subtle captions). Falls back to system fonts (Helvetica/Arial/DejaVu) if empty.
- **Custom themes**: Add an entry to `THEMES` in [src/aftermovie/themes.py](../src/aftermovie/themes.py).

## Prompt-to-theme mapping

- "epic" / "hype" / "intense" → `punchy`
- "cinematic" / "movie" / "moody" → `cinematic`
- "vibe" / "chill" / "aesthetic" / "lofi" → `chill`
- "throwback" / "memories" / "old school" → `nostalgic`
