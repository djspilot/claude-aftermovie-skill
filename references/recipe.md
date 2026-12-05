# The Aftermovie Editing Recipe

Read this file when:
- The user asks why a specific clip was or wasn't chosen
- The user wants to understand or tune the scoring weights
- You're diagnosing pacing, duplicate clips, or transition choices
- Adding a new signal to the scorer

The canonical component registry lives in [src/aftermovie/score/components.py](../src/aftermovie/score/components.py) and the scoring/selection logic lives in [src/aftermovie/score/scorer.py](../src/aftermovie/score/scorer.py).

## The 11 scoring components

Every candidate window is scored by summing named components recorded into `plan.json` (`entries[i].components` and `entries[i].reasons`, also visualized in the `aftermovie select` inspector):

### Positive boosts

| Component | Weight / Magnitude | What triggers it |
| --- | --- | --- |
| `hilight_tag` | `+10.0` | A GoPro HiLight tag (`HMMT` atom) falls inside the candidate window. User-pressed tags beat purely algorithmic guesses. |
| `accl_jump` | `+3.0` (high) / `+1.5` (moderate) | Peak GPMF accelerometer magnitude exceeds impact/jump thresholds (above ~15 m/s² or ~12 m/s² vs 9.8 m/s² gravity). |
| `gps_speed` | `+2.0` | Window's GPS speed (GoPro `GPS5`/`GPS9` or sidecar DJI `.SRT` drone telemetry) reaches ≥80% of the clip's max speed (apex of a run, turn, or fast flyby). |
| `user_favorite` | `+2.0` | Source clip is starred (`★`) in the folder's `.aftermovie-preferences.json` sidecar (from `aftermovie select`). |
| `motion` | `mean × 1.5` | Per-second luma frame-difference energy (`signalstats YDIF`) — works on every camera (iPhone, drone, mirrorless, GoPro). |
| `audio_peak` | `+1.5` | Window's audio loudness spikes above the clip's own 85th percentile and an absolute floor (cheers, laughs, impacts — not steady ambient noise). Also receives a `+2.5 dB` render-time audio spotlight when mixed in `ducked` mode. |
| `gyro_spin` | `+1.5` | Peak GPMF gyroscope rotation rate exceeds fast-spin/whip thresholds (tricks, rapid pans, action). |
| `audio` | `mean × 1.0` | Normalized per-second audio RMS energy across the window. |
| `face` | `+0.4` to `+1.4` | MediaPipe face detection inside the window, smoothly scaled by **face prominence** (70% bounding-box area + 30% frame centrality; close-up centered portraits earn `face_closeup`). |

### Quality penalties

| Component | Weight / Magnitude | What triggers it |
| --- | --- | --- |
| `blurry` | `-1.5` | Window's Laplacian sharpness sits in the clip's bottom 30th percentile (motion blur, misfocus, lens cover). |
| `poor_exposure` | `-1.5` | Window's mean exposure is crushed (`<0.25`) or blown out (`>0.85`). |

## Deduplication, variety & burst control

High raw scores alone aren't enough to make a good montage. Before and during beat-slot selection, the scorer enforces four editorial guardrails:

1. **Per-source cap (`moments_per_source`)** — limits how many cuts one source file can contribute (default `1` for rich variety; increase via `--moments-per-source` or the GUI drawer for small folders).
2. **Perceptual & semantic deduplication** — computes dHash/pHash and optional MobileNetV3 embeddings so near-identical takes or bursts of the same shot aren't placed back-to-back (tunable via `--visual-dup-threshold`).
3. **Capture-time burst suppression (`burst_window_s`)** — avoids packing multiple cuts recorded within a few seconds of each other unless they are genuinely distinct.
4. **Human storytelling arc, chapters & visual rhythm** — prefers forward chronological flow (or pure capture order with `--strict-chronological`), opens the body with a calm establishing shot right after the hook, breaks up runs of 3+ static stills with nearby video clips, weaves face/people shots naturally through long scenery stretches, builds the climax *ascending* toward the finale, and finishes on a warm human closing shot (face, favorite, or calm scenic frame) for the fade-to-black. Peak moments (HiLights, cheers/laughs, jump impacts, and close-up faces) are re-centered ~42% into their slot, while `audio_peak` moments prefer longer breathing slots (`>= 1.35s`) with curved 120ms/180ms audio edges, 250ms J-cut audio lead-ins, and up to 2 hero `-5 dB` music spotlight dips. Multi-day trips support `--titles chapters` (`DAY 1`, `DAY 2`, … lower-thirds with `fadeblack` day-breaths), mixed cameras are gently harmonized across luma, contrast (±8%), and saturation (±10%), and `auto` transitions enforce anti-whiplash spacing plus exposure-jump softening.

## Song structure & pacing

Librosa analyzes the song (cached on disk under `~/.skills-data/aftermovie/song-cache/`) for tempo, beat grid, downbeats, intro boundary, and structural sections (`intro`, `verse`, `build`, `chorus`, `outro`):

1. **Intro hold, silent-intro trim & drop-hook start** — dead leading silence at the head of a track is automatically trimmed (`--no-trim-silence` to disable); otherwise cuts wait until `intro_end_s` so the opening shot breathes with the music. Pass `--start-at-drop` (or `start_at_drop: true` in MCP / GUI) to jump straight to the song's strongest `build → drop` hook (ideal for 30–45s Reels). When an explicit `--max-length` cuts mid-song, the ending automatically snaps within ±2s to the nearest musical downbeat (`--no-phrase-snap` to disable) so the final fade lands cleanly on the bar.
2. **Section-aware phrasing** — `pace` (`slow`, `medium`, `fast`, `auto`) controls cut density, tightening into faster cuts on `build` and `drop` sections and relaxing on `verse` / `outro`.
3. **Hero moments & drop-hit zoom punch** — highest-scoring candidates are prioritized on musical downbeats and section drops; on `punchy` (or `--drop-punch`), major drop downbeats also receive a subtle `1.07× → 1.0×` ease-out micro zoom-punch (`--no-drop-punch` to disable).

## Speed ramping logic

When speed ramping is enabled (all themes except `chill`, unless `--no-speed-ramp` is passed), a cut can receive a smooth speed ramp (e.g., `0.4× → 1.0×` ease-in on impact, or `0.5×` slow-mo) when:

- The source was recorded at high frame rate (≥ 90 fps) so slow-motion stays smooth
- The cut lands on a downbeat / hero slot
- The candidate was selected for an action signal (`hilight_tag`, `accl_jump`, `motion`, etc.)

The renderer uses the exact analytical time-warping integral for `setpts` so video PTS increases monotonically through ramps, paired with chained `atempo` filters for audio.

## Audio mixing & vertical reframing

Both features are built in:

- **Voice-aware ducking, wind cleanup & 2-pass mastering (`--audio-mix ducked`)** — cleans outdoor wind rumble below 95 Hz (`highpass=f=95:poles=2,lowpass=f=16000`, disable via `--no-clean-audio`), spotlights `audio_peak` reaction moments (+2.5 dB), sidechain-compresses the music under clip voices, and masters the final mix with 2-pass linear `-14 LUFS` / `-1.5 dBTP` `loudnorm` (skipped in `--preview` or via `--no-loudnorm-two-pass`).
- **Blurred vertical backdrop (`--portrait-bg blur`) & face-tracked reframing (`--aspect 9:16`)** — vertical clips in landscape outputs fill the frame with a darkened Gaussian-blurred backdrop (or `--portrait-bg black` for pillarboxes), while 9:16 outputs smoothly interpolate horizontal crop coordinates across detected face bounding boxes (disable with `--no-reframe`).
- **Transitions, polish & titles** — `cut`, `soft` (crossfades + section-boundary `fadeblack` dip-to-black into `outro` or out of `intro`), or `auto` (crossfades + whip wipes on peaks, never whips on static stills); subtle per-theme vignette/grain polish (`--no-polish` to disable, skipped in `--preview`); optional PIL-rendered intro/outro or `--titles auto` trip title cards (folder name + EXIF date range); and optional `--telemetry-hud` speed & G-force overlay on action peaks.

## Tuning weights or debugging a bad edit

To experiment with custom scoring weights, adjust `score_window` in [src/aftermovie/score/scorer.py](../src/aftermovie/score/scorer.py).

When an edit doesn't feel right:

1. **Inspect `plan.json` or open the Plan inspector in `aftermovie select`.** Every cut lists `components` and `reasons`. If GoPro clips show no `accl_jump` / `gps_speed` / `hilight_tag`, check whether the files were re-encoded (which strips GPMF/HMMT).
2. **Check score spread.** If every cut has nearly identical scores, the footage has low variance; star (`★`) your favorite clips in `aftermovie select` or add `--theme punchy`.
3. **Check `beat_time_s` and `song_meta.sections`.** Ambient or beatless tracks can confuse librosa's beat tracker; inspect the energy curve in `aftermovie select` or try a track with clearer percussion.
4. **Too short / ran out of clips?** Raise `--moments-per-source` (e.g. `2` or `3`) or enable stills (default on).
